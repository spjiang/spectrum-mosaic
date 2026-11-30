"""三波段预览：原始 DN 的 RGB GeoTIFF（逐块写，带金字塔），以及给人看的拉伸图。

原始 DN 往往集中在低值、带一条亮尾。只做线性百分位拉伸时，中间调会压得很暗。
显示用图在百分位裁切后再做伽马提亮，让土路接近亮色、植被中间调抬起来。
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from pb_mosaic.geom.grid import OutputGrid
from pb_mosaic.ingest.envi import EnviHeader
from pb_mosaic.mosaic.merge import NODATA

PREVIEW_MAX_PX = 2048
# 按厂商同架次目视结果标定：独立通道百分位 + 伽马 + 通道增益（压红、提绿）
STRETCH_PERCENT = (1.0, 98.0)
STRETCH_GAMMA = 0.8
# R, G, B。植被 RGB 里绿应更突出；增益过平会发灰/发白
DISPLAY_CHANNEL_GAIN = (0.90, 1.15, 1.05)
# 没有默认波段时按波长挑：红、绿、蓝
RGB_TARGET_NM = (640.0, 550.0, 460.0)
OVERVIEW_LEVELS = (2, 4, 8, 16, 32, 64)


def rgb_positions(hdr: EnviHeader, band_idx: np.ndarray | None) -> list[int]:
    """成果立方体里做 RGB 的三个波段位置（0 起始）。"""
    source = np.arange(hdr.bands) if band_idx is None else np.asarray(band_idx)
    n = int(source.size)
    if n < 3:
        return [0] * 3 if n == 1 else [0, n - 1, n - 1]
    pos = {int(b): k for k, b in enumerate(source)}
    wanted = [pos.get(b - 1) for b in hdr.default_bands[:3]]
    if len(wanted) == 3 and all(w is not None for w in wanted):
        return [int(w) for w in wanted]  # type: ignore[arg-type]
    if hdr.wavelengths:
        wl = np.asarray([hdr.wavelengths[int(b)] for b in source])
        return [int(np.argmin(np.abs(wl - t))) for t in RGB_TARGET_NM]
    return [n * 3 // 4, n // 2, n // 4]


class RgbSink:
    """接 write_mosaic 的 on_block：原始 DN 的 RGB 按行窗口写，预览缩略图同时抽样。

    feather 为真时再写一份接缝做过亮度过渡的临时 RGB，给显示图用，用完由调用方删除。
    缩略图取过渡后的亮度，和页面预览一致。
    """

    def __init__(self, tif_path: Path, grid: OutputGrid, *, feather: bool = False) -> None:
        import rasterio
        from rasterio.transform import from_origin

        self.grid = grid
        self.tif_path = tif_path
        self.tmp_path = tif_path.with_name(tif_path.name + ".part")
        self.seam_path = tif_path.with_name(tif_path.stem + "_seam.tif") if feather else None
        self.seam_tmp = self.seam_path.with_name(self.seam_path.name + ".part") if self.seam_path else None
        from pb_mosaic.process_params import proc

        self.step = max(1, math.ceil(max(grid.width, grid.height) / int(proc().preview_max_px)))
        self.thumb = np.zeros(
            (math.ceil(grid.height / self.step), math.ceil(grid.width / self.step), 3), dtype=np.uint16
        )
        big = grid.width * grid.height * 6 > 3_500_000_000
        profile = dict(
            driver="GTiff",
            width=grid.width,
            height=grid.height,
            count=3,
            dtype="uint16",
            crs=f"EPSG:{grid.epsg}",
            transform=from_origin(grid.x0, grid.y0, grid.gsd, grid.gsd),
            nodata=NODATA,
            compress="deflate",
            predictor=2,
            tiled=False,
            blockysize=16,
            photometric="RGB",
            BIGTIFF="YES" if big else "IF_SAFER",
        )
        self.ds = rasterio.open(self.tmp_path, "w", **profile)
        self.seam = rasterio.open(self.seam_tmp, "w", **profile) if self.seam_tmp else None

    def __call__(self, r0: int, r1: int, rgb: np.ndarray, shown: np.ndarray | None = None) -> None:
        from rasterio.windows import Window

        # rgb、shown：(行, 3, 列)。shown 缺省时预览与原始 DN 相同。
        shown = rgb if shown is None else shown
        window = Window(0, r0, self.grid.width, r1 - r0)
        self.ds.write(np.transpose(rgb, (1, 0, 2)), window=window)
        if self.seam is not None:
            self.seam.write(np.transpose(shown, (1, 0, 2)), window=window)
        first = (-r0) % self.step
        rows = np.arange(r0 + first, r1, self.step)
        if rows.size:
            sub = shown[rows - r0][:, :, :: self.step]
            self.thumb[rows // self.step] = np.transpose(sub, (0, 2, 1))

    def finish(self) -> Path | None:
        """关闭文件并替换成正式名。返回接缝过渡临时 RGB 的路径；没有则返回空。"""
        from rasterio.enums import Resampling

        levels = [lv for lv in OVERVIEW_LEVELS if max(self.grid.width, self.grid.height) / lv >= 256]
        if levels:
            self.ds.build_overviews(levels, Resampling.nearest)
            self.ds.update_tags(ns="rio_overview", resampling="nearest")
        self.ds.close()
        self.tmp_path.replace(self.tif_path)
        if self.seam is None or self.seam_tmp is None or self.seam_path is None:
            return None
        self.seam.close()
        self.seam_tmp.replace(self.seam_path)
        return self.seam_path

    def abort(self) -> None:
        try:
            self.ds.close()
            if self.seam is not None:
                self.seam.close()
        finally:
            self.tmp_path.unlink(missing_ok=True)
            if self.seam_tmp is not None:
                self.seam_tmp.unlink(missing_ok=True)
            if self.seam_path is not None:
                self.seam_path.unlink(missing_ok=True)


def stretch_limits(samples: np.ndarray, valid: np.ndarray) -> list[list[float]]:
    """每个通道在有效像元上取百分位上下限。samples 末维是通道。"""
    from pb_mosaic.process_params import proc

    percent = (proc().stretch_lo, proc().stretch_hi)
    ranges: list[list[float]] = []
    for c in range(samples.shape[-1]):
        if valid.any():
            lo, hi = np.percentile(samples[..., c][valid].astype(np.float64), percent)
        else:
            lo, hi = 0.0, 1.0
        hi = max(float(hi), float(lo) + 1.0)
        ranges.append([float(lo), hi])
    return ranges


def apply_stretch(
    channel: np.ndarray,
    lo: float,
    hi: float,
    *,
    gamma: float = STRETCH_GAMMA,
    gain: float = 1.0,
) -> np.ndarray:
    """线性裁切到 0–1 后伽马，再乘通道增益，映射到 uint8。"""
    x = np.clip((channel.astype(np.float32) - lo) / (hi - lo), 0.0, 1.0)
    return np.clip(255.0 * np.power(x, gamma) * gain, 0, 255).astype(np.uint8)


def stretch_rgb(rgb: np.ndarray, valid: np.ndarray, ranges: list[list[float]] | None = None) -> tuple[np.ndarray, list[list[float]]]:
    """HWC uint16/float → HWC uint8。ranges 为 None 时按 valid 重算。"""
    from pb_mosaic.process_params import proc

    limits = proc()
    if ranges is None:
        ranges = stretch_limits(rgb, valid)
    out = np.zeros(rgb.shape[:2] + (3,), dtype=np.uint8)
    gains = (limits.gain_r, limits.gain_g, limits.gain_b)
    for c, (lo, hi) in enumerate(ranges):
        out[:, :, c] = apply_stretch(rgb[:, :, c], lo, hi, gamma=limits.stretch_gamma, gain=gains[c])
    out[~valid] = 0
    return out, ranges


def stretch_to_png(thumb: np.ndarray, png_path: Path) -> dict:
    """缩略图写成 RGBA PNG。返回拉伸参数，供显示用 GeoTIFF 共用。"""
    from PIL import Image

    from pb_mosaic.process_params import proc

    limits = proc()
    valid = np.any(thumb != NODATA, axis=2)
    rgb, ranges = stretch_rgb(thumb, valid)
    out = np.zeros(thumb.shape[:2] + (4,), dtype=np.uint8)
    out[:, :, :3] = rgb
    out[:, :, 3] = np.where(valid, 255, 0)
    tmp = png_path.with_name(png_path.name + ".part")
    Image.fromarray(out).save(tmp, format="PNG", optimize=True)
    tmp.replace(png_path)
    return {
        "stretch_dn": ranges,
        "stretch_percent": [limits.stretch_lo, limits.stretch_hi],
        "stretch_gamma": limits.stretch_gamma,
        "stretch_gain": [limits.gain_r, limits.gain_g, limits.gain_b],
        "width": int(out.shape[1]),
        "height": int(out.shape[0]),
    }


def write_display_rgb(src_tif: Path, dst_tif: Path, ranges: list[list[float]]) -> dict:
    """把原始 DN 的 uint16 RGB 按同一套拉伸写成 uint8 显示用 GeoTIFF。"""
    import rasterio
    from rasterio.enums import Resampling

    tmp = dst_tif.with_name(dst_tif.name + ".part")
    with rasterio.open(src_tif) as src:
        profile = src.profile.copy()
        profile.update(dtype="uint8", nodata=0, compress="deflate", predictor=2, count=3)
        profile.pop("BIGTIFF", None)
        big = src.width * src.height * 3 > 3_500_000_000
        if big:
            profile["BIGTIFF"] = "YES"
        with rasterio.open(tmp, "w", **profile) as dst:
            for _, window in src.block_windows(1):
                block = np.transpose(src.read(window=window), (1, 2, 0))  # HWC
                valid = np.any(block != NODATA, axis=2)
                rgb, _ = stretch_rgb(block, valid, ranges)
                dst.write(np.transpose(rgb, (2, 0, 1)), window=window)
            levels = [lv for lv in OVERVIEW_LEVELS if max(src.width, src.height) / lv >= 256]
            if levels:
                dst.build_overviews(levels, Resampling.average)
                dst.update_tags(ns="rio_overview", resampling="average")
            from pb_mosaic.process_params import proc

            limits = proc()
            dst.update_tags(
                stretch_percent=f"{limits.stretch_lo},{limits.stretch_hi}",
                stretch_gamma=str(limits.stretch_gamma),
                stretch_gain=",".join(str(g) for g in (limits.gain_r, limits.gain_g, limits.gain_b)),
                stretch_dn=";".join(f"{lo:.3f},{hi:.3f}" for lo, hi in ranges),
                purpose="display",
            )
    tmp.replace(dst_tif)
    return {"path": str(dst_tif), "stretch_dn": ranges, "stretch_gamma": proc().stretch_gamma}

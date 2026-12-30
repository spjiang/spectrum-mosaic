"""正射块：真正射 → 图割拼接线 → 曝光补偿 → 多频段融合。

这是交付链路里「出图」的核心一步。块之间独立，可按格网并行；主进程负责
把块粘回整幅并写盘，避免多进程同时写同一 GeoTIFF。
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Sequence
from functools import partial
from pathlib import Path

import numpy as np

from ms_mosaic.blend import (
    OverlapStats,
    accumulate_overlap,
    apply_gains,
    merge_overlap,
    multiband_blend,
    solve_gains,
)
from ms_mosaic.camera import Camera, Pose
from ms_mosaic.dsm import resample_height
from ms_mosaic.gpu import describe as describe_gpu
from ms_mosaic.gpu import select as select_gpu
from ms_mosaic.grid import Grid, erode_coverage, refine_coverage_mask
from ms_mosaic.ortho import (
    MAX_VIEWS_PER_TILE,
    NativeImageCache,
    OrthoConfig,
    orthorectify_tile,
    share_rectification,
)
from ms_mosaic.parallel import (
    CACHE_PER_WORKER,
    map_tiles,
    reserve_memory,
    resolve_workers,
    tile_worker_mb,
)
from ms_mosaic.products import (
    RGB_BAND,
    RasterWriter,
    band_dtype,
    group_name,
    quantize,
    rgb_with_alpha,
)
from ms_mosaic.seamline import SeamConfig, optimal_labels

ORTHO_TILE = 384
# 正射块进程同时建 CUDA 上下文的上限。拼接线是 CPU 图割，占块时间 70%+；
# 32 个上下文把 T4 排队拖慢，利用率仍接近 0。超过此数重采样改走 CPU。
GPU_ORTHO_MAX_PROCS = 8


def _ortho_gpu_fields(choice, workers, per_worker_mb, log, label: str) -> dict:
    """进程少时才把正射重采样绑到 GPU；进程多则 CPU 重采样更快。"""
    if choice.device is None:
        if log is not None:
            log(describe_gpu(label, choice))
        return {}
    procs = resolve_workers(workers, per_worker_mb=per_worker_mb)
    if procs > GPU_ORTHO_MAX_PROCS:
        if log is not None:
            log(
                f"{label}：{procs} 进程超过 GPU 上下文上限 {GPU_ORTHO_MAX_PROCS}，"
                "重采样用 CPU。拼接线是图割，占块时间大头；"
                "32 个 CUDA 上下文会把 T4 排队拖慢而利用率仍接近 0"
            )
        return {}
    if log is not None:
        log(describe_gpu(label, choice))
    return {
        "gpu_device": choice.device,
        "gpu_budget_per_proc": max(1, choice.budget_bytes // max(1, procs)),
    }


# 一块最多 12 个视角，再留 4 张给同一段里的下一块。单张多光谱约 6 MB，
# 少留几张、多读一次盘，比把页换出再换进便宜。
# 7 个波段 × 16 张 × 10 进程大约 6.7 GB。以前每波段 24 张，光缓存就要大约 10 GB，
# 再叠 7 幅正射的脏页，31 GB 的虚拟机就满了。
# 波段仍各留各的缓存：挤进同一份会在换波段时把上一波段的影像挤掉。
MS_CACHE_EXTRA = 4


def ms_cache_per_band(n_bands: int) -> int:
    """单进程每波段缓存张数。8 个及以内是一块的视角再加几张复用；再多就按总张数分摊。"""
    n = max(1, int(n_bands))
    per = MAX_VIEWS_PER_TILE + MS_CACHE_EXTRA
    if n <= 8:
        return per
    return max(4, (per * 8) // n)


def ms_worker_mb(image_bytes: int, n_bands: int) -> int:
    """一个多光谱正射进程的内存估计：各波段缓存张数之和，再加单块工作内存。"""
    n = max(1, int(n_bands))
    return tile_worker_mb(image_bytes, cache=ms_cache_per_band(n) * n)


# 一个波段的累加器：acc + wsum + label_w 各 4 字节，标号 2 字节。
_RASTER_CELL_BYTES = 14


def _pages_can_be_dropped() -> bool:
    import mmap

    return getattr(mmap, "MADV_DONTNEED", None) is not None


def ms_parent_reserve_mb(
    grid: Grid, n_bands: int, *, tile: int | None = None, overlap: int | None = None
) -> int:
    """规划进程时留给主进程累加器的内存。

    页能退回时，同一行的块要等这一行都交齐才退页，按 4 行块的整行宽度留。
    退不回时按整幅计，避免脏页和子进程叠在一起把虚拟机撑满。
    """
    if tile is None:
        tile = ORTHO_TILE
    if overlap is None:
        overlap = ORTHO_OVERLAP
    n = max(1, int(n_bands))
    height, width = int(grid.height), int(grid.width)
    if not _pages_can_be_dropped():
        return max(1, -(-(height * width * _RASTER_CELL_BYTES * n) // 2**20))
    rows = min(height, 4 * (int(tile) + 2 * int(overlap)))
    return max(1, -(-(rows * width * _RASTER_CELL_BYTES * n) // 2**20))


def _drop_memmap_rows(arr, row0: int, row1: int) -> None:
    """把 [row0, row1) 这些整行写回文件，再从常驻退回。只同步这一段，不扫整幅。"""
    import mmap as mmap_mod

    mm = getattr(arr, "_mmap", None)
    if mm is None or not hasattr(mm, "madvise"):
        arr.flush()
        return
    if arr.ndim == 2:
        leads, lead_stride = 1, 0
    elif arr.ndim == 3:
        leads, lead_stride = int(arr.shape[0]), int(arr.strides[0])
    else:
        return
    page = mmap_mod.PAGESIZE or 4096
    base = int(getattr(arr, "offset", 0))
    row_stride = int(arr.strides[-2])
    limit = len(mm)
    advice = mmap_mod.MADV_DONTNEED
    for lead in range(leads):
        start = base + lead * lead_stride + row0 * row_stride
        length = (row1 - row0) * row_stride
        if length <= 0:
            continue
        start_a = start - (start % page)
        end_a = min(limit, (start + length + page - 1) // page * page)
        if end_a <= start_a:
            continue
        try:
            mm.flush(start_a, end_a - start_a)
            mm.madvise(advice, start_a, end_a - start_a)
        except (OSError, ValueError, BufferError, SystemError):
            continue


class TileRowRelease:
    """一行里的块都交齐、并且相邻行不再改这些像元时，才把这些行退回磁盘。

    按块退回会把整行 msync 一次再立刻读回来：同一行有几十块，主进程就堵在
    文件系统日志上，计算进程空等。重叠行要等相邻行也完成，数值与按块退回相同。
    """

    def __init__(self, height: int, width: int, tile: int, overlap: int) -> None:
        self.height = int(height)
        self.width = int(width)
        self.tile = max(1, int(tile))
        self.overlap = max(0, int(overlap))
        self.n_cols = max(1, -(-self.width // self.tile))
        self.n_rows = max(1, -(-self.height // self.tile))
        self.got = [0] * self.n_rows
        self.row_done = bytearray(self.n_rows)
        self.row_released = bytearray(self.height)

    def _span(self, tile_row: int) -> tuple[int, int]:
        core = tile_row * self.tile
        return max(0, core - self.overlap), min(self.height, core + self.tile + self.overlap)

    def _row_safe(self, row: int) -> bool:
        tile, ov = self.tile, self.overlap
        i_min = max(0, (row - tile - ov) // tile + 1)
        i_max = min(self.n_rows - 1, (row + ov) // tile)
        return all(self.row_done[i] for i in range(i_min, i_max + 1))

    def add(self, index: int) -> list[tuple[int, int]]:
        """记下第 index 块已累加。返回这次可以退回的行区间 [start, end)。"""
        if index < 0 or index >= self.n_rows * self.n_cols:
            return []
        tile_row = index // self.n_cols
        self.got[tile_row] += 1
        if self.got[tile_row] < self.n_cols or self.row_done[tile_row]:
            return []
        self.row_done[tile_row] = 1
        if self.overlap >= self.tile:
            lo, hi = 0, self.height
        else:
            lo = self._span(max(0, tile_row - 1))[0]
            hi = self._span(min(self.n_rows - 1, tile_row + 1))[1]
        ranges: list[tuple[int, int]] = []
        run: int | None = None
        for row in range(lo, hi):
            if not self.row_released[row] and self._row_safe(row):
                if run is None:
                    run = row
                continue
            if run is not None:
                ranges.append((run, row))
                self.row_released[run:row] = b"\x01" * (row - run)
                run = None
        if run is not None:
            ranges.append((run, hi))
            self.row_released[run:hi] = b"\x01" * (hi - run)
        return ranges


# 块与块之间必须有足够重叠，并且按权重融合。旧写法 overlap=16 再硬裁内芯，
# 每块独立解增益、独立选拼接线，相邻 384 格亮度可差 70，图上就是左侧那些方块。
ORTHO_OVERLAP = 48


def _ortho_setup(payload: dict):
    ctx = dict(payload)
    path = payload.get("dsm_z_path")
    if path:
        ctx["dsm_z"] = np.load(path, mmap_mode="r")
    ctx["images"] = NativeImageCache(payload["paths"], limit=CACHE_PER_WORKER, warps=payload.get("warps"))
    shot_path = payload.get("shot_labels_path")
    if shot_path:
        ctx["shot_labels"] = np.load(shot_path, mmap_mode="r")
    device = payload.get("gpu_device")
    if device is not None:
        from ms_mosaic.ortho_gpu import limit_device_memory

        limit_device_memory(device, payload["gpu_budget_per_proc"])
    return ctx


def _share_array(arr: np.ndarray) -> Path:
    """子进程 mmap 同一份数组，避免 spawn 把 DSM 复制 12 份。"""
    fd, name = tempfile.mkstemp(prefix="ms_dsm_", suffix=".npy")
    os.close(fd)
    path = Path(name)
    np.save(path, arr)
    return path


def _feather_weight(
    window: tuple[int, int, int, int], overlap: int, grid: Grid
) -> np.ndarray:
    """窗口内的拼接权重：整幅边缘为 1，与邻块重叠处线性过渡到 0。

    相邻两块的窗口共享 2*overlap 列/行。权重在共享带上从 1 降到 0，
    贴回去时做加权平均，块界就不会留下方块。
    """
    row0, col0, rows, cols = window
    wr = np.ones((rows, cols), np.float32)
    if overlap <= 0:
        return wr
    rr = np.arange(rows, dtype=np.float32)[:, None]
    cc = np.arange(cols, dtype=np.float32)[None, :]
    dist = np.full((rows, cols), np.float32(2 * overlap), np.float32)
    if row0 > 0:
        dist = np.minimum(dist, rr)
    if col0 > 0:
        dist = np.minimum(dist, cc)
    if row0 + rows < grid.height:
        dist = np.minimum(dist, rows - rr)
    if col0 + cols < grid.width:
        dist = np.minimum(dist, cols - cc)
    return np.clip(dist / float(2 * overlap), 0.0, 1.0).astype(np.float32)


def _seam_labels(ctx: dict, window: tuple[int, int, int, int], stack, edits, companions=()):
    from dataclasses import replace

    from ms_mosaic.seam_edit import rasterize_window

    cfg = ctx["seam_cfg"]
    if edits:
        burned = rasterize_window(ctx["grid"], window, edits)
        if burned is not None:
            cfg = replace(cfg, constraint=burned)
    return optimal_labels(stack, cfg, companions)


def _stack_for_window(ctx: dict, window: tuple[int, int, int, int]):
    from ms_mosaic.seam_edit import ensure_ids_for

    z = resample_height(ctx["dsm_z"], ctx["dsm_grid"], ctx["grid"], window)
    edits = ctx.get("seam_edits") or []
    ensure = ensure_ids_for(ctx["grid"], window, edits) if edits else ()
    device = ctx.get("gpu_device")
    if device is None:
        return orthorectify_tile(
            ctx["grid"],
            window,
            z,
            ctx["cameras"],
            ctx["poses"],
            ctx["images"],
            ctx["ortho_cfg"],
            ensure_ids=ensure,
        )
    from ms_mosaic.ortho_gpu import orthorectify_tile_on

    return orthorectify_tile_on(
        device,
        ctx["grid"],
        window,
        z,
        ctx["cameras"],
        ctx["poses"],
        ctx["images"],
        ctx["ortho_cfg"],
        ensure_ids=ensure,
    )


def _overlap_fn(ctx: dict, window: tuple[int, int, int, int]):
    """第一遍：只统计重叠亮度，不融合。增益必须等全图汇总后再解。"""
    stack = _stack_for_window(ctx, window)
    if stack.pixels.shape[0] == 0:
        return OverlapStats()
    acc = OverlapStats()
    accumulate_overlap(stack, acc, channel=None)
    return acc


def _ortho_fn(ctx: dict, window: tuple[int, int, int, int]):
    stack = _stack_for_window(ctx, window)
    gains = ctx.get("gains") or {}
    if gains:
        stack = apply_gains(stack, gains)
    edits = ctx.get("seam_edits") or []
    labels = None
    shot_labels = ctx.get("shot_labels")
    shot_of = ctx.get("shot_of") or {}
    if shot_labels is not None and shot_of:
        row0, col0, rows, cols = window
        labels = labels_from_shot_map(shot_labels[row0 : row0 + rows, col0 : col0 + cols], stack, shot_of)
    if labels is None:
        labels = _seam_labels(ctx, window, stack, edits)
    mosaic = multiband_blend(stack, labels)
    return mosaic, labels, list(stack.views)


def render_band(
    grid: Grid,
    dsm_z: np.ndarray,
    dsm_grid: Grid,
    cameras: dict[int, Camera],
    poses: dict[int, Pose],
    paths: dict[int, Path],
    *,
    band: str,
    tile: int = ORTHO_TILE,
    overlap: int = ORTHO_OVERLAP,
    workers: int | None = None,
    gain: bool | None = None,
    log=None,
    scratch_root: Path | str | None = None,
    seam_cfg: SeamConfig | None = None,
    seam_edits: list | None = None,
    bands_order: Sequence[str] | None = None,
    per_worker_mb: int | None = None,
    warps: dict | None = None,
    shot_of: dict | None = None,
    shot_labels: np.ndarray | None = None,
) -> BandRaster:
    """整幅正射（浮点，落盘累加）+ 拼接线标号。标号是块内视角下标，views 是全局影像 id。

    RGB 默认先全图统计重叠再解 Brown & Lowe 全局增益（禁止按块），然后融合。
    多光谱不加增益，与「颜色校正：禁用」一致。调用方用完须 close()。
    """
    use_gain = (band == RGB_BAND) if gain is None else bool(gain)
    windows = list(grid.tiles(tile, overlap=overlap))
    any_cam = next(iter(cameras.values()))
    # 影像缓存保持原始位深：RGB 3×uint8，多光谱 1×uint16；配准过的多光谱是 1×float32
    image_bytes = any_cam.width * any_cam.height * (3 if band == RGB_BAND else 4 if warps else 2)
    shared = _share_array(np.asarray(dsm_z))
    payload = {
        "grid": grid,
        "dsm_z_path": str(shared),
        "dsm_grid": dsm_grid,
        "cameras": cameras,
        "poses": poses,
        "paths": paths,
        "ortho_cfg": OrthoConfig(),
        "seam_cfg": seam_cfg or SeamConfig(),
        "seam_edits": seam_edits or [],
        "gains": {},
        "bands_order": tuple(bands_order) if bands_order is not None else None,
        "warps": warps or {},
        "shot_of": shot_of or {},
    }
    shot_labels_path = None
    if shot_labels is not None:
        shot_labels_path = _share_array(np.asarray(shot_labels))
        payload["shot_labels_path"] = str(shot_labels_path)
    if per_worker_mb is None:
        per_worker_mb = tile_worker_mb(image_bytes)
    else:
        per_worker_mb = max(1, int(per_worker_mb))
    choice = select_gpu("S5_ortho")
    payload.update(_ortho_gpu_fields(choice, workers, per_worker_mb, log, f"正射 {group_name(band, bands_order)} ({band})"))
    try:
        return _render_band_with_payload(
            grid,
            payload,
            windows,
            band=band,
            overlap=overlap,
            workers=workers,
            use_gain=use_gain,
            log=log,
            per_worker_mb=per_worker_mb,
            scratch_root=scratch_root,
        )
    finally:
        try:
            shared.unlink()
        except OSError:
            pass
        if shot_labels_path is not None:
            try:
                shot_labels_path.unlink()
            except OSError:
                pass


def _render_band_with_payload(
    grid: Grid,
    payload: dict,
    windows: list,
    *,
    band: str,
    overlap: int,
    workers: int | None,
    use_gain: bool,
    log,
    per_worker_mb: int | None = None,
    scratch_root: Path | str | None = None,
) -> BandRaster:
    out_name = group_name(band, payload.get("bands_order"))
    if use_gain:
        acc = OverlapStats()
        for _, _window, tile_acc in map_tiles(
            windows,
            partial(_ortho_setup, payload),
            _overlap_fn,
            workers=workers,
            log=log,
            label=f"曝光统计 {out_name} ({band})",
            per_worker_mb=per_worker_mb,
        ):
            if tile_acc:
                merge_overlap(acc, tile_acc)
        payload["gains"] = solve_gains(acc)
        if log is not None:
            vals = list(payload["gains"].values())
            if vals:
                p = np.percentile(vals, [10, 50, 90])
                log(
                    f"全局增益 {out_name} ({band}) {len(vals)} 张，"
                    f"p10/p50/p90={p[0]:.3f}/{p[1]:.3f}/{p[2]:.3f}"
                )
            else:
                log(f"全局增益 {out_name} ({band})：重叠不足，保持 1.0")
    sample_bands = 3 if band == RGB_BAND else 1
    raster = BandRaster(grid, sample_bands, scratch_root=scratch_root)
    try:
        for _, window, (tile_m, tile_l, views) in map_tiles(
            windows,
            partial(_ortho_setup, payload),
            _ortho_fn,
            workers=workers,
            log=log,
            label=f"正射 {out_name} ({band})",
            per_worker_mb=per_worker_mb,
        ):
            if tile_m.size == 0:
                continue
            raster.add_tile(window, tile_m, tile_l, views, _feather_weight(window, overlap, grid))
    except BaseException:
        raster.close()
        raise
    raster.flush()
    return raster


def _ms_setup(payload: dict):
    ctx = dict(payload)
    path = payload.get("dsm_z_path")
    if path:
        ctx["dsm_z"] = np.load(path, mmap_mode="r")
    limit = int(payload["cache_per_band"])
    ctx["images"] = {
        band: NativeImageCache(spec["paths"], limit=limit, warps=spec.get("warps"))
        for band, spec in payload["bands"].items()
    }
    return ctx


def _shot_vector(views: list[int], shot_of: dict) -> np.ndarray | None:
    """影像号 → 曝光号。缺映射时不能搬拼接线，调用方改回本波段图割。"""
    if not shot_of:
        return None
    shots = []
    for view in views:
        shot = shot_of.get(int(view))
        if shot is None:
            return None
        shots.append(int(shot))
    return np.asarray(shots, dtype=np.int64)


def raster_shot_map(raster, shot_of: dict) -> np.ndarray:
    """把正射标号换成曝光号。无来源处为 -1。"""
    labels = np.asarray(raster.labels)
    out = np.full(labels.shape, -1, np.int32)
    if not raster.views:
        return out
    lut = np.array([int(shot_of.get(int(v), -1)) for v in raster.views], np.int32)
    valid = labels >= 0
    if valid.any():
        idx = labels[valid].astype(np.int64)
        ok = (idx >= 0) & (idx < lut.shape[0])
        mapped = np.full(idx.shape, -1, np.int32)
        mapped[ok] = lut[idx[ok]]
        out[valid] = mapped
    return out


def _stack_valid(stack) -> np.ndarray:
    scores = np.asarray(stack.scores)
    pixels = np.asarray(stack.pixels)
    if scores.size == 0:
        return np.zeros((0,) + scores.shape[-2:], bool)
    return np.isfinite(scores) & np.isfinite(pixels).all(axis=1)


def _best_valid_labels(stack) -> np.ndarray:
    valid = _stack_valid(stack)
    scores = np.asarray(stack.scores)
    safe = np.where(valid, scores, -np.inf)
    best = np.argmax(safe, axis=0).astype(np.int16)
    best[~valid.any(axis=0)] = -1
    return best


def _keep_valid_or_best(labels: np.ndarray, stack) -> np.ndarray:
    """映射到的视角若在本像元无效，改用本波段得分最高的有效视角。"""
    valid = _stack_valid(stack)
    out = np.asarray(labels, np.int16).copy()
    if valid.shape[0] == 0:
        out[:] = -1
        return out
    chosen = out >= 0
    if chosen.any():
        rows, cols = np.nonzero(chosen)
        idx = out[rows, cols].astype(np.int64)
        ok = (idx >= 0) & (idx < valid.shape[0])
        good = np.zeros(idx.shape, bool)
        good[ok] = valid[idx[ok], rows[ok], cols[ok]]
        bad = np.zeros(out.shape, bool)
        bad[rows, cols] = ~good
        out[bad] = -1
    missing = out < 0
    if missing.any():
        fill = _best_valid_labels(stack)
        take = missing & (fill >= 0)
        out[take] = fill[take]
    return out


def labels_from_shot_map(shot_map: np.ndarray, dst_stack, dst_shot_of: dict) -> np.ndarray | None:
    """按曝光号把整幅来源图搬到当前块的视角标号。

    本波段没有该曝光、或该曝光在此像元无效时，用得分最高的有效视角补上。
    曝光号对不上时返回 None，调用方改回本波段图割。
    """
    dst_shots = _shot_vector(list(dst_stack.views), dst_shot_of)
    if dst_shots is None or dst_shots.size == 0:
        return None
    order = np.argsort(dst_shots, kind="mergesort")
    sorted_shots = dst_shots[order]
    uniq_shots, first = np.unique(sorted_shots, return_index=True)
    uniq_index = order[first].astype(np.int16)
    out = np.full(shot_map.shape, -1, np.int16)
    valid = np.asarray(shot_map) >= 0
    if valid.any():
        chosen = np.asarray(shot_map)[valid].astype(np.int64)
        pos = np.searchsorted(uniq_shots, chosen)
        pos = np.clip(pos, 0, max(len(uniq_shots) - 1, 0))
        hit = uniq_shots[pos] == chosen
        mapped = np.full(chosen.shape, -1, np.int16)
        mapped[hit] = uniq_index[pos[hit]]
        out[valid] = mapped
    return _keep_valid_or_best(out, dst_stack)


def transfer_seam_labels(
    ref_labels: np.ndarray,
    ref_views: list[int],
    ref_shot_of: dict,
    dst_stack,
    dst_shot_of: dict,
) -> np.ndarray | None:
    """把参考波段的拼接线按曝光号搬到本波段。

    返回 None 表示曝光号对不上，调用方应对本波段单独图割。
    本波段没有该曝光、或该曝光在此像元无效时，用得分最高的有效视角补上，避免出洞。
    """
    ref_shots = _shot_vector(ref_views, ref_shot_of)
    dst_shots = _shot_vector(list(dst_stack.views), dst_shot_of)
    if ref_shots is None or dst_shots is None or dst_shots.size == 0:
        return None
    order = np.argsort(dst_shots, kind="mergesort")
    sorted_shots = dst_shots[order]
    # 同一曝光出现多次时保留视角号较小的那个，避免排序不稳定换源。
    uniq_shots, first = np.unique(sorted_shots, return_index=True)
    uniq_index = order[first].astype(np.int16)
    out = np.full(ref_labels.shape, -1, np.int16)
    valid = ref_labels >= 0
    if valid.any():
        chosen = ref_shots[ref_labels[valid].astype(np.int64)]
        pos = np.searchsorted(uniq_shots, chosen)
        pos = np.clip(pos, 0, max(len(uniq_shots) - 1, 0))
        hit = uniq_shots[pos] == chosen
        mapped = np.full(chosen.shape, -1, np.int16)
        mapped[hit] = uniq_index[pos[hit]]
        out[valid] = mapped
    return _keep_valid_or_best(out, dst_stack)


SATURATED_DN = 65534.0


def _stack_saturated(stack) -> np.ndarray:
    pixels = np.asarray(stack.pixels)
    scores = np.asarray(stack.scores)
    if pixels.size == 0 or scores.size == 0:
        return np.zeros(scores.shape, bool)
    return np.any(np.isfinite(pixels) & (pixels >= SATURATED_DN), axis=1)


def _avoid_masks(geom: dict, boxes_by_shot: dict | None, shape: tuple[int, int]) -> dict[int, np.ndarray]:
    """把源片上的不一致范围换到当前块：曝光号 → 该避让的格网。geom 是共用几何的缓存。"""
    out: dict[int, np.ndarray] = {}
    for key, warp in geom.items():
        boxes = (boxes_by_shot or {}).get(int(key[0]))
        if not boxes or warp is None:
            continue
        u, v, sel, _score = warp
        hit = np.zeros(sel.shape, bool)
        for x0, y0, x1, y1 in boxes:
            hit |= (u[sel] >= x0) & (u[sel] < x1) & (v[sel] >= y0) & (v[sel] < y1)
        if hit.any():
            mask = np.zeros(int(np.prod(shape)), bool)
            mask[sel[hit]] = True
            out[int(key[0])] = mask.reshape(shape)
    return out


def mask_shared_saturation(prepared: list[tuple], avoid: dict[int, np.ndarray] | None = None) -> list[tuple]:
    """任一波段饱和或无效的曝光，整组都不再选用。avoid 给出各曝光另外要避让的格网。

    参考波段未饱和时，图割仍可能选中该曝光，跟随波段就会铺上饱和值。
    跟随波段在该像元无效时，沿用参考曝光会改从另一张曝光取跟随波段，
    通道比较就会看到来源分裂。所有曝光都不可用时保持原来的有效分数，避免正射出现空洞。
    """
    from ms_mosaic.ortho import WarpedStack

    shot_maps = []
    blocked = {}
    usable = {}
    shape = None
    for _band, spec, _edits, stack in prepared:
        shot_of = (spec or {}).get("shot_of") or {}
        shots = _shot_vector(list(stack.views), shot_of)
        shot_maps.append(shots)
        if shots is None or stack.pixels.shape[0] == 0:
            continue
        valid = _stack_valid(stack)
        sat = _stack_saturated(stack)
        shape = valid.shape[-2:]
        for k, shot in enumerate(shots):
            shot = int(shot)
            blocked.setdefault(shot, np.zeros(shape, bool))
            usable.setdefault(shot, np.ones(shape, bool))
            blocked[shot] |= (~valid[k]) | sat[k]
            usable[shot] &= valid[k] & ~sat[k]
    if shape is None or not blocked:
        return prepared
    for shot, mask in (avoid or {}).items():
        if shot in blocked:
            blocked[shot] |= mask
    # 某波段在本块没有这次曝光，等同于该曝光在该波段整块无效。
    for shots in shot_maps:
        if shots is None or shots.size == 0:
            continue
        for shot in blocked.keys() - {int(v) for v in shots}:
            blocked[shot][:] = True
            usable[shot][:] = False

    unsaturated_cover = np.zeros(shape, bool)
    for shot, mask in usable.items():
        unsaturated_cover |= mask & ~blocked[shot]
    apply = unsaturated_cover
    if not apply.any():
        return prepared

    out = []
    for item, shots in zip(prepared, shot_maps):
        band, spec, edits, stack = item
        if shots is None or stack.pixels.shape[0] == 0:
            out.append(item)
            continue
        scores = np.array(stack.scores, copy=True)
        for k, shot in enumerate(shots):
            hide = apply & blocked.get(int(shot), False)
            scores[k] = np.where(hide, np.nan, scores[k])
        out.append((band, spec, edits, WarpedStack(stack.window, list(stack.views), stack.pixels, scores)))
    return out


def _seam_reference_index(prepared: list[tuple]) -> int | None:
    """按当前测区实际波段动态选择拼接线参考。人工圈定作用在这张参考拼接线。"""
    from ms_mosaic.band_graph import pick_reference

    usable = []
    for i, (_band, _spec, _edits, stack) in enumerate(prepared):
        if stack.pixels.shape[0] == 0:
            continue
        usable.append(i)
    if not usable:
        return None
    names = [str(prepared[i][0]) for i in usable]
    try:
        ref = pick_reference(names)
    except ValueError:
        return usable[len(usable) // 2]
    for i in usable:
        if str(prepared[i][0]) == ref:
            return i
    return usable[len(usable) // 2]


def _shared_seam_companions(prepared: list[tuple], ref_i: int) -> list[np.ndarray]:
    """沿用参考拼接线的其他波段灰度，按曝光号排成参考波段的视角顺序。缺的曝光为 NaN。"""
    _band, spec, _edits, ref = prepared[ref_i]
    ref_shots = _shot_vector(list(ref.views), (spec or {}).get("shot_of") or {})
    if ref_shots is None:
        return []
    out = []
    for i, (_band, spec, _edits, stack) in enumerate(prepared):
        if i == ref_i or stack.pixels.shape[0] == 0:
            continue
        shots = _shot_vector(list(stack.views), (spec or {}).get("shot_of") or {})
        if shots is None:
            continue
        at = {}
        for k, shot in enumerate(shots):
            at.setdefault(int(shot), k)
        layer = np.full((len(ref_shots),) + stack.pixels.shape[-2:], np.nan, np.float32)
        for k, shot in enumerate(ref_shots):
            j = at.get(int(shot))
            if j is not None:
                layer[k] = stack.pixels[j, 0]
        out.append(layer)
    return out


def _ms_fn(ctx: dict, window: tuple[int, int, int, int]):
    """一块上先算几何，再逐波段取样。拼接线只图割一次，刀口由全部波段共同决定，其余波段按同一曝光沿用。

    人工圈定先作用在参考波段，再按曝光号搬到其余波段。曝光号对不上时也退回本波段图割。
    几何只在真正用到的那一次曝光上计算并复用。
    """
    z = resample_height(ctx["dsm_z"], ctx["dsm_grid"], ctx["grid"], window)
    geom: dict = {}
    edited = False
    prepared = []
    for band in ctx["band_order"]:
        spec = ctx["bands"][band]
        edits = (ctx.get("seam_edits_by_band") or {}).get(band) or []
        ensure = ()
        if edits:
            from ms_mosaic.seam_edit import ensure_ids_for

            ensure = ensure_ids_for(ctx["grid"], window, edits)
            edited = edited or bool(ensure)
        stack = orthorectify_tile(
            ctx["grid"],
            window,
            z,
            spec["cameras"],
            spec["poses"],
            ctx["images"][band],
            ctx["ortho_cfg"],
            geom_cache=geom,
            shot_of=spec["shot_of"],
            ensure_ids=ensure,
        )
        prepared.append((band, spec, edits, stack))

    # 人工圈定过来源的块以人工选择为准，不再自动避让。
    avoid = {} if edited else _avoid_masks(geom, ctx.get("unstable"), (window[2], window[3]))
    prepared = mask_shared_saturation(prepared, avoid)
    ref_i = _seam_reference_index(prepared)
    ref_labels = None
    ref_views: list[int] = []
    ref_shot: dict = {}
    if ref_i is not None:
        _band, spec, edits, stack = prepared[ref_i]
        ref_labels = _seam_labels(ctx, window, stack, edits, _shared_seam_companions(prepared, ref_i))
        ref_views = list(stack.views)
        ref_shot = spec["shot_of"]

    out = []
    for i, (band, spec, edits, stack) in enumerate(prepared):
        if stack.pixels.shape[0] == 0:
            out.append((band, np.zeros((0,), np.float32), np.zeros((0,), np.int16), []))
            continue
        labels = None
        if i == ref_i:
            labels = ref_labels
        elif ref_labels is not None:
            labels = transfer_seam_labels(ref_labels, ref_views, ref_shot, stack, spec["shot_of"])
        if labels is None:
            labels = _seam_labels(ctx, window, stack, edits)
        mosaic = multiband_blend(stack, labels)
        out.append((band, mosaic, labels, list(stack.views)))
    return out


def render_ms_bands(
    grid: Grid,
    dsm_z: np.ndarray,
    dsm_grid: Grid,
    bands: list[tuple[str, dict, dict, dict, dict]],
    *,
    tile: int = ORTHO_TILE,
    overlap: int = ORTHO_OVERLAP,
    workers: int | None = None,
    log=None,
    scratch_root: Path | str | None = None,
    seam_cfg: SeamConfig | None = None,
    seam_edits_by_band: dict | None = None,
    warps_by_band: dict | None = None,
    unstable: dict[int, list] | None = None,
) -> dict[str, BandRaster]:
    """多光谱一次正射。同一曝光的投影和遮挡只算一次。

    拼接线在当前测区动态选定的参考波段上图割一次，其余波段按同一曝光号沿用，像元仍取本波段。
    圈定过来源的波段单独图割。视角上限和立面层数与分波段正射相同。
    bands 的每项是 (波段名, cameras, poses, paths, shot_of)。
    warps_by_band 给出各波段影像到 Color 像方的单应，见 band_align。
    unstable 给出各曝光源片上波段不一致的范围，有别的曝光可用时避让。
    """
    names = [name for name, *_ in bands]
    if any(name == RGB_BAND for name in names):
        raise ValueError("Color 的焦距与多光谱不同，不能并入共用几何")
    if not share_rectification([(c, p, s) for _, c, p, _, s in bands]):
        raise ValueError("多光谱波段的内参或外方位不一致，不能共用几何")
    windows = list(grid.tiles(tile, overlap=overlap))
    any_cam = next(iter(bands[0][1].values()))
    warps_by_band = warps_by_band or {}
    image_bytes = any_cam.width * any_cam.height * (4 if warps_by_band else 2)
    # 拼接线在参考波段上求一次，其余波段按曝光号沿用。
    cache_per_band = ms_cache_per_band(len(bands))
    shared = _share_array(np.asarray(dsm_z))
    payload = {
        "grid": grid,
        "dsm_z_path": str(shared),
        "dsm_grid": dsm_grid,
        "band_order": names,
        "bands": {
            name: {
                "cameras": cams,
                "poses": poses,
                "paths": paths,
                "shot_of": shot_of,
                "warps": warps_by_band.get(name) or {},
            }
            for name, cams, poses, paths, shot_of in bands
        },
        "ortho_cfg": OrthoConfig(),
        "seam_cfg": seam_cfg or SeamConfig(),
        "seam_edits_by_band": seam_edits_by_band or {},
        "cache_per_band": cache_per_band,
        "unstable": unstable or {},
    }
    rasters = {name: BandRaster(grid, 1, scratch_root=scratch_root) for name in names}
    # 一行的块交齐后再退页。按块退回会把同一整行反复刷盘。
    parent_mb = ms_parent_reserve_mb(grid, len(names), tile=tile, overlap=overlap)
    releaser = TileRowRelease(grid.height, grid.width, tile, overlap)
    try:
        with reserve_memory(parent_mb):
            if log is not None:
                log(f"多光谱累加器按行退回常驻，主进程留 {parent_mb} MB")
            for index, window, tiles in map_tiles(
                windows,
                partial(_ms_setup, payload),
                _ms_fn,
                workers=workers,
                log=log,
                label=f"正射多光谱（几何共用 {'/'.join(names)}）",
                per_worker_mb=ms_worker_mb(image_bytes, len(bands)),
            ):
                weight = _feather_weight(window, overlap, grid)
                for band, mosaic, labels, views in tiles:
                    if mosaic.size == 0 or not views:
                        continue
                    rasters[band].add_tile(window, mosaic, labels, views, weight)
                for row0, row1 in releaser.add(index):
                    for raster in rasters.values():
                        raster.release_rows(row0, row1)
            for raster in rasters.values():
                raster.evict()
        return rasters
    except BaseException:
        for raster in rasters.values():
            raster.close()
        raise
    finally:
        try:
            shared.unlink()
        except OSError:
            pass


class BandRaster:
    """整幅正射的加权累加器，落在本地磁盘的 memmap 上。

    2.1 亿像元的 Color 正射，浮点累加 + 权重 + 标号常驻内存约 4.7 GB，最后归一化
    再叠 3 份整幅副本，峰值 13 GB，在 24 GB 引擎里被系统杀掉。这里块结果直接
    累加进磁盘页（内核可随时回写换出），出图按条带取，主进程不驻留整幅数组。
    """

    def __init__(self, grid: Grid, n_bands: int, *, scratch_root: Path | str | None = None) -> None:
        from numpy.lib.format import open_memmap

        root = Path(scratch_root) if scratch_root is not None else scratch_dir()
        root.mkdir(parents=True, exist_ok=True)
        _sweep_stale_scratch(root)
        self.dir = Path(tempfile.mkdtemp(prefix=f"{os.getpid()}_", dir=root))
        self.grid = grid
        h, w = grid.height, grid.width
        # w+ 新建文件为稀疏零页，不用显式清零
        self.acc = open_memmap(self.dir / "acc.npy", mode="w+", dtype=np.float32, shape=(n_bands, h, w))
        self.wsum = open_memmap(self.dir / "wsum.npy", mode="w+", dtype=np.float32, shape=(h, w))
        # 标号存 +1（0 表示无），免去整幅写 -1
        self._labels1 = open_memmap(self.dir / "labels.npy", mode="w+", dtype=np.int16, shape=(h, w))
        self.label_w = open_memmap(self.dir / "label_w.npy", mode="w+", dtype=np.float32, shape=(h, w))
        self.views: list[int] = []
        self._view_pos: dict[int, int] = {}

    @property
    def n_bands(self) -> int:
        return int(self.acc.shape[0])

    @property
    def shape(self) -> tuple[int, int, int]:
        return tuple(self.acc.shape)

    def add_tile(self, window, tile_m: np.ndarray, tile_l: np.ndarray, views, wr: np.ndarray) -> None:
        if tile_m.shape[0] != self.n_bands:
            if tile_m.shape[0] == 1 and self.n_bands == 3:
                tile_m = np.repeat(tile_m, 3, axis=0)
            else:
                return
        row0, col0, rows, cols = window
        finite = np.isfinite(tile_m).all(axis=0)
        w = np.where(finite, wr, 0.0).astype(np.float32)
        sl = (slice(row0, row0 + rows), slice(col0, col0 + cols))
        self.acc[(slice(None),) + sl] += np.nan_to_num(tile_m, nan=0.0) * w
        self.wsum[sl] += w
        lw = np.asarray(self.label_w[sl])
        better = w > lw
        # tile_l 是这块自己的视角序号。拼接线导出用整幅 views 的下标，
        # 两块的「第 0 张」往往不是同一张影像，不能直接存局部序号。
        local = np.asarray(tile_l)
        stored = np.zeros(local.shape, np.int16)
        valid = local >= 0
        lut = np.full(max(len(views), int(local.max()) + 1 if local.size else 1), -1, np.int16)
        for i, v in enumerate(views):
            vid = int(v)
            pos = self._view_pos.get(vid)
            if pos is None:
                pos = len(self.views)
                self._view_pos[vid] = pos
                self.views.append(vid)
            if i < lut.shape[0]:
                lut[i] = pos
        if np.any(valid):
            idx = local[valid].astype(np.intp)
            ok = (idx >= 0) & (idx < lut.shape[0]) & (lut[np.clip(idx, 0, lut.shape[0] - 1)] >= 0)
            mapped = np.zeros(idx.shape, np.int16)
            mapped[ok] = lut[idx[ok]] + 1
            stored[valid] = mapped
        self._labels1[sl] = np.where(better, stored, self._labels1[sl])
        self.label_w[sl] = np.where(better, w, lw)

    def strip(self, r0: int, r1: int) -> np.ndarray:
        """第 r0:r1 行的浮点融合结果，无贡献处为 nan。"""
        acc = np.asarray(self.acc[:, r0:r1], np.float32)
        wsum = np.asarray(self.wsum[r0:r1], np.float32)
        good = wsum > 1e-6
        return np.where(good, acc / np.maximum(wsum, 1e-6), np.float32(np.nan)).astype(np.float32, copy=False)

    def labels_strip(self, r0: int, r1: int) -> np.ndarray:
        return np.asarray(self._labels1[r0:r1], np.int16) - 1

    @property
    def labels(self) -> np.ndarray:
        """整幅拼接线标号（self.views 的下标，-1 为无）。仅拼接线导出用，会整幅读入。"""
        return np.asarray(self._labels1, np.int16) - 1

    def to_array(self) -> np.ndarray:
        """整幅浮点结果。只给验收套色等调试路径用，主路径不要调。"""
        return self.strip(0, self.grid.height)

    def flush(self) -> None:
        for arr in (self.acc, self.wsum, self._labels1, self.label_w):
            arr.flush()

    def release_rows(self, row0: int, row1: int) -> None:
        """[row0, row1) 已经不会再改。先写回磁盘，再从常驻退回。"""
        row0 = max(0, int(row0))
        row1 = min(int(self.grid.height), int(row1))
        if row1 <= row0:
            return
        if not _pages_can_be_dropped():
            self.flush()
            return
        for arr in (self.acc, self.wsum, self._labels1, self.label_w):
            _drop_memmap_rows(arr, row0, row1)

    def release_window(self, window: tuple[int, int, int, int]) -> None:
        """这块覆盖的行先写回再退回。多光谱主路径用 TileRowRelease，避免同一行反复刷盘。"""
        row0, _col0, rows, _cols = (int(v) for v in window)
        if rows <= 0:
            return
        self.release_rows(row0, row0 + rows)

    def evict(self) -> None:
        """成果已写出后，把累加器页从常驻内存退回。下次读拼接线时再从磁盘调入。"""
        import mmap as mmap_mod

        self.flush()
        advice = getattr(mmap_mod, "MADV_DONTNEED", None)
        if advice is None:
            return
        for arr in (self.acc, self.wsum, self._labels1, self.label_w):
            mm = getattr(arr, "_mmap", None)
            if mm is None or not hasattr(mm, "madvise"):
                continue
            try:
                mm.madvise(advice)
            except (OSError, ValueError, BufferError):
                pass

    def close(self) -> None:
        import shutil

        for name in ("acc", "wsum", "_labels1", "label_w"):
            arr = getattr(self, name, None)
            mm = getattr(arr, "_mmap", None)
            if mm is not None:
                try:
                    mm.close()
                except (BufferError, ValueError):
                    pass
            setattr(self, name, None)
        shutil.rmtree(self.dir, ignore_errors=True)


def _free_bytes(path: Path) -> int:
    import shutil

    target = path if path.exists() else path.parent
    try:
        return int(shutil.disk_usage(target).free)
    except OSError:
        return 0


def choose_scratch_base(tmp: Path, home: Path, *, tmp_free: int, home_free: int, home_ok: bool) -> Path:
    """临时目录剩余不足 64 GB、且 /home 至少多出 32 GB 时，累加器改到 /home。"""
    if home_ok and tmp_free < 64 * 2**30 and home_free > tmp_free + 32 * 2**30:
        return home / "ms-scratch"
    return tmp


def scratch_dir() -> Path:
    """正射累加器的落盘目录。

    指定 MS_SCRATCH_DIR 时用它。否则用本机临时目录。临时目录所在分区快满、
    而 /home 明显更空时改到 /home/ms-scratch。容器里两者多半是同一块盘，
    剩余一样，仍用临时目录。不要把累加器 mmap 到快满的根分区上。
    """
    env = os.environ.get("MS_SCRATCH_DIR")
    if env:
        base = Path(env)
    else:
        tmp = Path(tempfile.gettempdir())
        home = Path("/home")
        base = choose_scratch_base(
            tmp,
            home,
            tmp_free=_free_bytes(tmp),
            home_free=_free_bytes(home) if home.is_dir() else 0,
            home_ok=home.is_dir(),
        )
    return base / "ms_ortho"


def _sweep_stale_scratch(root: Path) -> None:
    """清掉已退出进程留下的累加器目录（任务被杀时来不及删）。"""
    import shutil

    for entry in root.iterdir():
        pid_s = entry.name.split("_", 1)[0]
        if not pid_s.isdigit():
            continue
        pid = int(pid_s)
        if pid == os.getpid():
            continue
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            shutil.rmtree(entry, ignore_errors=True)
        except PermissionError:
            pass


class _ArraySource:
    """把内存里的整幅数组包成按条带读取的接口。"""

    def __init__(self, mosaic: np.ndarray) -> None:
        self._m = np.asarray(mosaic)
        self.shape = self._m.shape

    def strip(self, r0: int, r1: int) -> np.ndarray:
        return self._m[:, r0:r1]


STRIP_ROWS = 512
INPAINT_MARGIN_ROWS = 64


def _known_from_source(src, band: str, coverage: np.ndarray | None, step: int) -> np.ndarray:
    h, w = src.shape[-2:]
    known = np.zeros((h, w), bool)
    for r0 in range(0, h, step):
        r1 = min(h, r0 + step)
        q, valid = quantize(src.strip(r0, r1), band)
        if coverage is not None:
            valid = valid & np.asarray(coverage[r0:r1], bool)
        if q.shape[0] >= 3:
            valid = valid & (q[:3] > 0).any(axis=0)
        known[r0:r1] = valid
    return known


def shared_fill_masks(bands: dict, grid: Grid, *, coverage: np.ndarray | None = None, strip_rows: int = STRIP_ROWS):
    """多波段共用同一已知掩膜和补洞范围，补洞来源坐标也相同。"""
    from scipy.ndimage import binary_fill_holes

    step = max(1, int(strip_rows))
    common = None
    for band, mosaic in bands.items():
        src = mosaic if hasattr(mosaic, "strip") else _ArraySource(mosaic)
        known = _known_from_source(src, band, coverage, step)
        common = known if common is None else (common & known)
    if common is None:
        raise ValueError("没有可写出的波段")
    take = refine_coverage_mask(common, max_hole_cells=256, merge_gap_cells=8)
    take = binary_fill_holes(take)
    return common, take


def write_band_product(
    mosaic,
    grid: Grid,
    band: str,
    path: Path,
    *,
    coverage: np.ndarray | None = None,
    trim_m: float = 0.0,
    strip_rows: int = STRIP_ROWS,
    known_mask: np.ndarray | None = None,
    take_mask: np.ndarray | None = None,
) -> Path:
    """量化、覆盖掩膜与补洞后按条带写出 GeoTIFF。

    规则与 apply_coverage_mask 相同：先由「有效且（RGB）非全 0」得到已知掩膜，
    去游离斑、填内部孔、按需收边得到 take；take 内未知像元取最近已知像元。
    全图只常驻两张 1 B/像元的布尔掩膜，量化与补洞都在条带里做。
    多光谱可传入共用的 known_mask 和 take_mask，保证各波段补洞来源一致。
    """
    from scipy.ndimage import binary_fill_holes

    src = mosaic if hasattr(mosaic, "strip") else _ArraySource(mosaic)
    h, w = src.shape[-2:]
    step = max(1, int(strip_rows))

    def quant(r0: int, r1: int) -> tuple[np.ndarray, np.ndarray]:
        q, valid = quantize(src.strip(r0, r1), band)
        if coverage is not None:
            valid = valid & np.asarray(coverage[r0:r1], bool)
        if q.shape[0] >= 3:
            valid = valid & (q[:3] > 0).any(axis=0)
        return q, valid

    if known_mask is None:
        known = _known_from_source(src, band, coverage, step)
    else:
        known = np.asarray(known_mask, bool)
    if take_mask is None:
        take = refine_coverage_mask(known, max_hole_cells=256, merge_gap_cells=8)
        take = binary_fill_holes(take)
    else:
        take = np.asarray(take_mask, bool)
    if trim_m and float(trim_m) > 0:
        take = erode_coverage(take, grid.gsd, float(trim_m))

    rgb = band == RGB_BAND
    count, dtype = (4, "uint8") if rgb else (1, band_dtype(band))
    with RasterWriter(path, grid, count=count, dtype=dtype, alpha=rgb) as wr:
        for r0 in range(0, h, step):
            r1 = min(h, r0 + step)
            out = _inpaint_strip(quant, known, take, r0, r1)
            out[:, ~take[r0:r1]] = 0
            data = rgb_with_alpha(out, take[r0:r1]) if rgb else out[:1]
            wr.write((r0, 0, r1 - r0, w), data)
    return Path(path)


def _inpaint_strip(quant, known: np.ndarray, take: np.ndarray, r0: int, r1: int) -> np.ndarray:
    """条带内 take 且未知的像元取最近已知像元（与整幅 inpaint_nearest 同规则）。

    在条带上下各扩 margin 行的窗口里做距离变换。窗口外的已知像元离第 r 行至少
    min(r−w0+1, w1−r)，找到的距离不超过它就一定是全局最近；否则加倍 margin 重算。
    """
    from scipy.ndimage import distance_transform_edt

    h = known.shape[0]
    need = take[r0:r1] & ~known[r0:r1]
    if not need.any():
        return quant(r0, r1)[0].copy()
    rows = np.arange(r0, r1)
    margin = INPAINT_MARGIN_ROWS
    while True:
        w0, w1 = max(0, r0 - margin), min(h, r1 + margin)
        full = w0 == 0 and w1 == h
        kw = known[w0:w1]
        if not kw.any():
            if full:
                return quant(r0, r1)[0].copy()
            margin *= 2
            continue
        dist, idx = distance_transform_edt(~kw, return_indices=True)
        d = dist[r0 - w0 : r1 - w0]
        top = (rows - w0 + 1).astype(np.float64) if w0 > 0 else np.full(rows.size, np.inf)
        bottom = (w1 - rows).astype(np.float64) if w1 < h else np.full(rows.size, np.inf)
        bound = np.broadcast_to(np.minimum(top, bottom)[:, None], d.shape)
        if full or bool(np.all(d[need] <= bound[need])):
            break
        margin *= 2
    qw, _ = quant(w0, w1)
    out = qw[:, r0 - w0 : r1 - w0].copy()
    rr = idx[0][r0 - w0 : r1 - w0][need]
    cc = idx[1][r0 - w0 : r1 - w0][need]
    out[:, need] = qw[:, rr, cc]
    return out

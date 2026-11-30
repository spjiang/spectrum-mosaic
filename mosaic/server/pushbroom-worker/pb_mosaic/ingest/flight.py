"""一个架次的完整核对。

光谱是同名的 .hdr + .spe，文件名不必是 figspec。
定位优先同名 .gps，否则用 *_positionFused.csv。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from pb_mosaic.ingest.envi import EnviError, EnviHeader, open_bil, read_header
from pb_mosaic.ingest.gps import GpsError, GpsTable, read_gps

HDR_NAME = "figspec.hdr"
SPE_NAME = "figspec.spe"
GPS_NAME = "figspec.gps"

# 相邻两条定位隔得太久，中间的行只能靠外推，几何不可信
MAX_GPS_GAP_S = 5.0


class FlightError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        super().__init__("；".join(errors))
        self.errors = errors


@dataclass
class Flight:
    root: Path
    hdr: EnviHeader
    gps: GpsTable
    line_rate_hz: float
    spe_path: Path
    warnings: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.root.name

    def open_cube(self) -> np.memmap:
        return open_bil(self.spe_path, self.hdr)

    def summary(self) -> dict:
        return {
            "name": self.name,
            "samples": self.hdr.samples,
            "lines": self.hdr.lines,
            "bands": self.hdr.bands,
            "wavelength_min": min(self.hdr.wavelengths) if self.hdr.wavelengths else None,
            "wavelength_max": max(self.hdr.wavelengths) if self.hdr.wavelengths else None,
            "gps_records": len(self.gps),
            "gps_first_line": int(self.gps.lines[0]),
            "gps_last_line": int(self.gps.lines[-1]),
            "duration_s": round(float(self.gps.time_s[-1] - self.gps.time_s[0]), 3),
            "line_rate_hz": round(self.line_rate_hz, 3),
            "sensor": {k: self.hdr.fields.get(k) for k in SENSOR_FIELDS if k in self.hdr.fields},
        }


# 原样带到成果头文件里的传感器字段
SENSOR_FIELDS = (
    "fx model",
    "sn",
    "lens adjust mode",
    "grab method",
    "flight height",
    "pixel size",
    "space binning",
    "spectrum binning",
    "focal length",
    "exposure time",
    "gain",
    "deducting dark current",
)


def _check_gps(gps: GpsTable, hdr: EnviHeader, errors: list[str], warnings: list[str]) -> float:
    dl = np.diff(gps.lines)
    dt = np.diff(gps.time_s)
    if np.any(dl <= 0):
        bad = int(np.argmax(dl <= 0)) + 2
        errors.append(f"定位第 {bad} 条的行号没有递增")
    if np.any(dt <= 0):
        bad = int(np.argmax(dt <= 0)) + 2
        errors.append(f"定位第 {bad} 条的时间没有递增")
    if gps.lines[0] < 0 or gps.lines[-1] >= hdr.lines:
        errors.append(f"定位行号 {gps.lines[0]}–{gps.lines[-1]} 超出立方体 0–{hdr.lines - 1}")
    if np.any(np.abs(gps.lat) > 90) or np.any(np.abs(gps.lon) > 180):
        errors.append("定位经纬度超出范围")
    elif np.any((gps.lat == 0) & (gps.lon == 0)):
        errors.append("定位里有 0,0 的无效坐标")
    if errors:
        return 0.0
    from pb_mosaic.process_params import proc

    gap_s = proc().max_gps_gap_s
    gaps = dt > gap_s
    if np.any(gaps):
        warnings.append(f"定位有 {int(gaps.sum())} 处间隔超过 {gap_s:g} 秒，这些时段的行不参与拼图")
    rate = float(np.median(dl / dt))
    if not np.isfinite(rate) or rate <= 0:
        errors.append("无法从定位算出扫描行频")
        return 0.0
    head = int(gps.lines[0])
    tail = hdr.lines - 1 - int(gps.lines[-1])
    if head or tail:
        warnings.append(f"首尾共 {head + tail} 行没有定位覆盖，不参与拼图")
    return rate


def _listed(root: Path) -> list[Path]:
    try:
        return sorted(
            (p for p in root.iterdir() if p.is_file() and not p.name.startswith(".")),
            key=lambda p: p.name,
        )
    except OSError:
        return []


def locate_flight_files(root: Path) -> tuple[Path | None, Path | None, Path | None, list[str]]:
    """找出头文件、光谱和定位。返回 (hdr, spe, gps, errors)。"""
    errors: list[str] = []
    files = _listed(root)
    hdrs = [p for p in files if p.suffix.lower() == ".hdr"]
    classic = root / HDR_NAME
    hdr: Path | None
    if classic.is_file():
        hdr = classic
    elif len(hdrs) == 1:
        hdr = hdrs[0]
    elif not hdrs:
        hdr = None
        errors.append("缺少头文件（*.hdr）")
    else:
        hdr = None
        errors.append("找到多个头文件：" + "、".join(p.name for p in hdrs))
    spe: Path | None = None
    if hdr is not None:
        candidate = hdr.with_suffix(".spe")
        if candidate.is_file():
            spe = candidate
        else:
            errors.append(f"缺少与 {hdr.name} 配套的 {candidate.name}")
    gps = _locate_position(root, hdr, files, errors)
    return hdr, spe, gps, errors


def _locate_position(root: Path, hdr: Path | None, files: list[Path], errors: list[str]) -> Path | None:
    if hdr is not None:
        same = hdr.with_suffix(".gps")
        if same.is_file():
            return same
    classic = root / GPS_NAME
    if classic.is_file():
        return classic
    gps_files = [p for p in files if p.suffix.lower() == ".gps"]
    if len(gps_files) > 1:
        errors.append("找到多个定位文件：" + "、".join(p.name for p in gps_files))
        return None
    if len(gps_files) == 1:
        return gps_files[0]
    fused = [p for p in files if p.name.lower().endswith("positionfused.csv")]
    if len(fused) == 1:
        return fused[0]
    if len(fused) > 1:
        errors.append("找到多个定位文件：" + "、".join(p.name for p in fused))
        return None
    errors.append("缺少定位文件（*.gps 或 *_positionFused.csv）")
    return None


def check_flight(root: Path) -> Flight:
    root = Path(root)
    errors: list[str] = []
    warnings: list[str] = []
    if not root.is_dir():
        raise FlightError(["架次目录不存在"])
    hdr_path, spe_path, gps_path, missing = locate_flight_files(root)
    if missing:
        raise FlightError(missing)
    assert hdr_path is not None and spe_path is not None and gps_path is not None
    hdr: EnviHeader | None = None
    gps: GpsTable | None = None
    try:
        hdr = read_header(hdr_path)
    except (EnviError, OSError) as exc:
        errors.append(f"{hdr_path.name} 无效：{exc}")
    try:
        gps = read_gps(gps_path)
    except (GpsError, OSError) as exc:
        errors.append(f"{gps_path.name} 无效：{exc}")
    if hdr is not None:
        actual = spe_path.stat().st_size
        if actual != hdr.expected_bytes:
            errors.append(f"{spe_path.name} 大小 {actual} 字节，按头文件应为 {hdr.expected_bytes} 字节")
        if not hdr.wavelengths:
            warnings.append("头文件没有 wavelength，成果里不带波长")
    if gps is not None and gps.dropped_lines:
        warnings.append(f"定位有 {gps.dropped_lines} 条行号重复，已保留每个行号的第一条")
    if gps is not None and gps.lat_was_radians:
        warnings.append("定位经纬度是弧度，已换算成度")
    if errors or hdr is None or gps is None:
        raise FlightError(errors)
    rate = _check_gps(gps, hdr, errors, warnings)
    if errors:
        raise FlightError(errors)
    return Flight(root=root, hdr=hdr, gps=gps, line_rate_hz=rate, spe_path=spe_path, warnings=warnings)

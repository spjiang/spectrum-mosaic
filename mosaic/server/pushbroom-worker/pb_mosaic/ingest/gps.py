"""架次定位：Lines 列对应立方体行号。

旧导出是 figspec.gps，时间列 UnixTime、Microseconds，经纬度是度。
新导出是 *_positionFused.csv，时间列 SysUnixTime、SysMicroseconds，经纬度是弧度。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

# 旧格式必填列。新格式用 SysUnixTime / SysMicroseconds，经纬度列名相同。
REQUIRED = ("Lines", "UnixTime", "Microseconds", "Latitude", "Longitude", "Altitude")
SPATIAL = ("Lines", "Latitude", "Longitude", "Altitude")
# 有 UnixTime 时优先用它。旧 gps 里 SysUnixTime 是另一套时钟，不能拿来替代。
TIME_PAIRS = (("UnixTime", "Microseconds"), ("SysUnixTime", "SysMicroseconds"))
GPS_MAX_BYTES = 64 << 20


class GpsError(ValueError):
    pass


@dataclass
class GpsTable:
    lines: np.ndarray  # int64，立方体行号
    time_s: np.ndarray  # float64，Unix 秒 + 微秒
    lat: np.ndarray  # 度
    lon: np.ndarray  # 度
    alt: np.ndarray
    dropped_lines: int = 0  # 同一行号的重复定位，保留第一条
    lat_was_radians: bool = False

    def __len__(self) -> int:
        return int(self.lines.size)


def _time_pair(header: list[str]) -> tuple[str, str] | None:
    for pair in TIME_PAIRS:
        if all(name in header for name in pair):
            return pair
    return None


def parse_gps_text(text: str) -> GpsTable:
    rows = [r for r in text.splitlines() if r.strip()]
    if not rows:
        raise GpsError("定位文件是空的")
    header = [c.strip() for c in rows[0].split(",")]
    pair = _time_pair(header)
    missing = [c for c in SPATIAL if c not in header]
    if pair is None:
        missing.append("UnixTime+Microseconds 或 SysUnixTime+SysMicroseconds")
    if missing:
        raise GpsError(f"第一行不是定位表头（缺 {', '.join(missing)}），实际内容：{rows[0][:80]}")
    assert pair is not None
    columns = ("Lines", pair[0], pair[1], "Latitude", "Longitude", "Altitude")
    idx = [header.index(c) for c in columns]
    width = len(header)
    values = np.empty((len(rows) - 1, len(columns)), dtype=np.float64)
    for n, raw in enumerate(rows[1:], start=2):
        cells = raw.split(",")
        if len(cells) < width:
            raise GpsError(f"第 {n} 行只有 {len(cells)} 列，表头是 {width} 列")
        try:
            values[n - 2] = [float(cells[i]) for i in idx]
        except ValueError as exc:
            raise GpsError(f"第 {n} 行含有非数字：{raw[:80]}") from exc
    if values.shape[0] < 2:
        raise GpsError(f"只有 {values.shape[0]} 条定位，至少需要 2 条")
    if not np.all(np.isfinite(values)):
        raise GpsError("定位里有 NaN 或无穷大")
    lines = values[:, 0]
    if np.any(lines != np.round(lines)):
        raise GpsError("Lines 列不是整数")
    time_s = values[:, 1] + values[:, 2] * 1e-6
    lat = values[:, 3]
    lon = values[:, 4]
    alt = values[:, 5]
    dropped = 0
    # 行号倒退留给架次核对报错。只是同一行记了多次时，留第一条。
    if lines.size >= 2 and not np.any(np.diff(lines) < 0):
        keep = np.ones(lines.size, dtype=bool)
        keep[1:] = np.diff(lines) > 0
        dropped = int((~keep).sum())
        if dropped:
            lines, time_s, lat, lon, alt = lines[keep], time_s[keep], lat[keep], lon[keep], alt[keep]
    if lines.size < 2:
        raise GpsError(f"只有 {lines.size} 条定位，至少需要 2 条")
    # 没有 UnixTime 的新表，数值落在弧度范围内就换算成度。度坐标的纬度通常大于 90° 对应的弧度。
    lat_was_radians = False
    if pair[0] != "UnixTime" and lat.size:
        if float(np.max(np.abs(lat))) <= np.pi / 2 + 1e-6 and float(np.max(np.abs(lon))) <= np.pi + 1e-6:
            lat = np.degrees(lat)
            lon = np.degrees(lon)
            lat_was_radians = True
    return GpsTable(
        lines=lines.astype(np.int64),
        time_s=time_s,
        lat=lat,
        lon=lon,
        alt=alt,
        dropped_lines=dropped,
        lat_was_radians=lat_was_radians,
    )


def read_gps(path: Path) -> GpsTable:
    size = path.stat().st_size
    if size > GPS_MAX_BYTES:
        raise GpsError(f"定位文件过大（{size} 字节）")
    data = path.read_bytes()
    if b"\x00" in data[:4096]:
        raise GpsError("定位文件不是文本")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise GpsError("定位文件不是 UTF-8 文本") from exc
    return parse_gps_text(text)

"""通用波段描述与成果编号映射。

空三波段、几何主波段、配准参考波段和成果输出波段分开管理。
group 编号只表示当前测区的输出顺序，不能单独当成固定波长。
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from ms_mosaic.scene import ordered_bands

COLOR_BAND = "Color"
_WAVELENGTH = re.compile(r"^(\d+)nm$")
_GROUP = re.compile(r"group\s*(\d+)", re.IGNORECASE)
LEGACY_S810_MS = ("450nm", "550nm", "650nm", "720nm", "750nm", "800nm", "850nm")


@dataclass
class BandDescriptor:
    """单个波段的真实描述。缺失字段保持未知，不编造。"""

    band_id: str
    name: str
    center_wavelength_nm: float | None = None
    bandwidth_nm: float | None = None
    role: str = "unknown"
    camera_id: str | None = None
    width: int | None = None
    height: int | None = None
    dtype: str | None = None
    nodata: float | None = None
    scale: float | None = None
    offset: float | None = None
    group_index: int | None = None
    capture_time: str | None = None
    metadata_source: str = "unknown"


def wavelength_nm(band: str) -> float | None:
    matched = _WAVELENGTH.match(str(band).strip())
    if matched:
        return float(matched.group(1))
    return None


def role_of(band: str, wavelength: float | None = None) -> str:
    if str(band) == COLOR_BAND:
        return "rgb"
    wl = wavelength if wavelength is not None else wavelength_nm(band)
    if wl is None:
        return "unknown"
    if wl < 700:
        return "visible"
    if wl < 780:
        return "red_edge"
    if wl < 1000:
        return "nir"
    return "other"


def describe_band(
    name: str,
    *,
    group_index: int | None = None,
    metadata_source: str = "name",
    **extra: Any,
) -> BandDescriptor:
    wl = extra.pop("center_wavelength_nm", None)
    if wl is None:
        wl = wavelength_nm(name)
    return BandDescriptor(
        band_id=str(name),
        name=str(name),
        center_wavelength_nm=None if wl is None else float(wl),
        role=role_of(name, wl),
        group_index=group_index,
        metadata_source=metadata_source,
        **extra,
    )


def resolve_geometry_primary(bands: Iterable[str]) -> str:
    """几何主波段：有 Color 时用 Color，否则用波长顺序中的第一个多光谱波段。"""
    order = ordered_bands(bands)
    if not order:
        raise ValueError("没有可用的几何主波段")
    return order[0]


def group_index_of(band: str, order: Sequence[str]) -> int:
    names = tuple(order)
    if band not in names:
        raise ValueError(f"未知波段 {band}")
    return names.index(band)


def build_manifest(bands: Sequence[str], *, extras: dict[str, dict] | None = None) -> dict:
    order = ordered_bands(bands)
    extras = extras or {}
    items = []
    for index, name in enumerate(order):
        item = describe_band(name, group_index=index, metadata_source="survey")
        payload = asdict(item)
        payload.update(extras.get(name) or {})
        items.append(payload)
    return {
        "version": 1,
        "geometry_primary": resolve_geometry_primary(order),
        "bands": items,
        "order": list(order),
    }


def write_manifest(path: Path, bands: Sequence[str], *, extras: dict[str, dict] | None = None) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(build_manifest(bands, extras=extras), ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def load_manifest(path: Path | None) -> dict | None:
    if path is None:
        return None
    target = Path(path)
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def find_manifest(start: Path) -> dict | None:
    """在成果目录或其附件目录查找波段清单。"""
    root = Path(start)
    candidates = [
        root / "band_manifest.json",
        root / "附件" / "band_manifest.json",
        root.parent / "附件" / "band_manifest.json",
        root.parent / "band_manifest.json",
    ]
    for path in candidates:
        loaded = load_manifest(path)
        if loaded:
            return loaded
    return None


def legacy_s810_label(group_index: int) -> str | None:
    if group_index == 0:
        return COLOR_BAND
    if 1 <= group_index <= len(LEGACY_S810_MS):
        return LEGACY_S810_MS[group_index - 1]
    return None


def resolve_product_label(
    filename: str,
    *,
    manifest: dict | None = None,
    legacy_s810: bool = False,
) -> dict[str, Any]:
    """解析成果文件对应的真实波段。

    优先使用清单；没有清单时保留 group 编号。只有明确的历史 S810 兼容路径
    才回退到旧的固定波长表。
    """
    stem = Path(filename).name
    wl = re.search(r"(?:^|[_\-.])(\d{3,4})\s*nm(?:$|[_\-.])", stem, re.IGNORECASE)
    if wl:
        name = f"{int(wl.group(1))}nm"
        return {
            "band": name,
            "center_wavelength_nm": int(wl.group(1)),
            "source": "filename",
        }
    if re.search(r"(?:^|[_\-.])color(?:$|[_\-.])", stem, re.IGNORECASE):
        return {"band": COLOR_BAND, "center_wavelength_nm": None, "source": "filename"}

    group = _GROUP.search(stem)
    if group and manifest:
        index = int(group.group(1))
        for item in manifest.get("bands") or []:
            if int(item.get("group_index", -1)) == index:
                return {
                    "band": item.get("name") or item.get("band_id"),
                    "center_wavelength_nm": item.get("center_wavelength_nm"),
                    "source": "manifest",
                }
        order = manifest.get("order") or []
        if 0 <= index < len(order):
            name = order[index]
            return {
                "band": name,
                "center_wavelength_nm": wavelength_nm(name),
                "source": "manifest",
            }
    if group:
        index = int(group.group(1))
        if legacy_s810:
            label = legacy_s810_label(index)
            if label:
                return {
                    "band": label,
                    "center_wavelength_nm": wavelength_nm(label),
                    "source": "legacy_s810",
                }
        return {"band": f"group{index}", "center_wavelength_nm": None, "source": "group"}
    return {"band": Path(stem).stem, "center_wavelength_nm": None, "source": "filename"}

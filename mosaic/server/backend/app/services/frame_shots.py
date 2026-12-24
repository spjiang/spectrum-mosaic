"""框幅测区曝光扫描、航线切分和人工排除名单。

扫描范围与 Worker 编目相同：只读该目录这一层。排除只记编号，不改文件。
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import FrameShotExclusion, JobRun
from app.services.camera_sources import (
    AUTO,
    MAX_MS,
    SEQ_NAME_RE,
    parse_ms_filename,
    SOURCE_LABELS,
    WAYHO_RGB,
    detect_source,
    normalize_source,
    tiff_head,
)
from app.services.paths import trial_dirs

BUSY = ("queued", "running", "paused", "awaiting_continue")
_BROWSE_LIMIT = 400
_FILE_LIMIT = 800
HEADING_SPLIT_DEG = 25.0
GAP_SPLIT_RATIO = 3.0
_READ = 1024 * 1024
_LAT_RE = re.compile(r"<Camera:PositionLatitudeFused>([^<]+)</Camera:PositionLatitudeFused>")
_LON_RE = re.compile(r"<Camera:PositionLongitudeFused>([^<]+)</Camera:PositionLongitudeFused>")
_ALT_RE = re.compile(r"<Camera:PositionAltitudeFused>([^<]+)</Camera:PositionAltitudeFused>")
_YAW_RE = re.compile(r"<Camera:Yaw>([^<]+)</Camera:Yaw>")
_AGL_RE = re.compile(r"<Camera:AboveGroundAltitude>([^<]+)</Camera:AboveGroundAltitude>")
_BAND_ORDER_COLOR = "Color"
_GROUP_CACHE: dict[str, tuple[float, str, bool, dict[int, dict[str, Any]]]] = {}


def _under_browse_root(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def frame_browse_root(
    username: str,
    *,
    admin: bool,
    input_root: Path | None = None,
    output_root: Path | None = None,
    kind: str = "input",
) -> Path:
    """管理员从测区输入根或成果根浏览。其它账号只能看自己的目录。"""
    if kind == "output":
        root = (output_root or Path("/data/output/runs")).expanduser()
        if admin:
            if root.is_dir():
                return root
            return Path("/data/output")
        _, owned = trial_dirs(username)
        if output_root is not None:
            return root / username
        return Path(owned)
    root = (input_root or Path("/data/input")).expanduser()
    if admin:
        if root.is_dir():
            return root
        return Path("/data")
    owned, _ = trial_dirs(username)
    owned_path = Path(owned)
    if input_root is not None:
        return root / username
    return owned_path


def nearest_existing_browse_dir(path: Path, root: Path) -> Path:
    """目标还不存在时，回到仍在权限根下的最近一层已有目录。"""
    base = root.expanduser()
    current = Path(path)
    if ".." in current.parts:
        raise HTTPException(400, "目录路径无效")
    base_text = str(base).rstrip("/")
    current_text = str(current).rstrip("/")
    if current_text != base_text and not current_text.startswith(base_text + "/"):
        raise HTTPException(400, "只能浏览允许的测区目录")
    while True:
        if current.is_dir():
            resolved = current.resolve()
            root_resolved = base.resolve() if base.exists() else base
            if resolved == root_resolved or root_resolved in resolved.parents:
                return resolved
            raise HTTPException(400, "只能浏览允许的测区目录")
        if str(current).rstrip("/") == base_text or current.parent == current:
            break
        current = current.parent
    if base.is_dir():
        return base.resolve()
    raise HTTPException(400, "目录不存在")


def hidden_private_dir_names(username: str, *, admin: bool, usernames: list[str] | tuple[str, ...] | set[str]) -> set[str]:
    """管理员浏览输入根时，不列出其它账号的私有目录。"""
    if not admin:
        return set()
    return {name for name in usernames if name and name != username}


def empty_browse_listing(root: Path) -> dict[str, Any]:
    path = str(root)
    return {
        "path": path,
        "parent": None,
        "root": path,
        "dirs": [],
        "files": [],
        "n_files": 0,
        "truncated": False,
        "files_truncated": False,
    }


def _has_child_dir(path: Path) -> bool:
    try:
        for child in path.iterdir():
            if child.name.startswith("."):
                continue
            try:
                if child.is_dir():
                    return True
            except OSError:
                continue
    except OSError:
        return False
    return False


def list_browse_dirs(
    path: Path,
    *,
    browse_root: Path,
    limit: int = _BROWSE_LIMIT,
    file_limit: int = _FILE_LIMIT,
    hide_dir_names: set[str] | None = None,
) -> dict[str, Any]:
    """列出测区浏览根下某一层的子目录和文件。只返回名称，不读文件内容，也不走出允许的根。"""
    root = browse_root.expanduser().resolve()
    if not root.is_dir():
        raise HTTPException(400, "可浏览的测区根目录不存在")
    raw = Path(path)
    if ".." in raw.parts:
        raise HTTPException(400, "目录路径无效")
    current = raw.expanduser().resolve()
    if not _under_browse_root(current, root):
        raise HTTPException(400, "只能浏览允许的测区目录")
    if not current.is_dir():
        raise HTTPException(400, "目录不存在")
    dirs: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    n_files = 0
    truncated = False
    files_truncated = False
    try:
        children = sorted(current.iterdir(), key=lambda item: item.name.lower())
    except OSError as exc:
        raise HTTPException(400, "无法读取该目录") from exc
    for child in children:
        if child.name.startswith("."):
            continue
        try:
            resolved = child.resolve()
        except OSError:
            continue
        if not _under_browse_root(resolved, root):
            continue
        if resolved.is_dir():
            if hide_dir_names and current == root and child.name in hide_dir_names:
                continue
            if len(dirs) >= limit:
                truncated = True
                continue
            dirs.append(
                {
                    "name": child.name,
                    "path": str(resolved),
                    "has_children": _has_child_dir(resolved),
                }
            )
            continue
        if not resolved.is_file():
            continue
        n_files += 1
        if len(files) >= file_limit:
            files_truncated = True
            continue
        files.append({"name": child.name, "path": str(resolved)})
    parent = None if current == root else str(current.parent)
    return {
        "path": str(current),
        "parent": parent,
        "root": str(root),
        "dirs": dirs,
        "files": files,
        "n_files": n_files,
        "truncated": truncated,
        "files_truncated": files_truncated,
    }


def normalize_shot_indexes(raw: Any) -> list[int]:
    """排除编号去重、升序。无法解析的项丢掉。"""
    if raw is None or raw == "":
        return []
    if isinstance(raw, (str, bytes)):
        return []
    try:
        items = list(raw)
    except TypeError:
        return []
    found: set[int] = set()
    for item in items:
        if isinstance(item, bool):
            continue
        try:
            value = int(item)
        except (TypeError, ValueError):
            continue
        if isinstance(item, float) and not float(item).is_integer():
            continue
        if value >= 0:
            found.add(value)
    return sorted(found)


def _float_tag(pattern: re.Pattern[str], text: str) -> float | None:
    found = pattern.search(text)
    if found is None:
        return None
    try:
        value = float(found.group(1))
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _file_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".tif", ".tiff"}:
        try:
            _w, _h, xmp, _make = tiff_head(path)
            return xmp
        except Exception:  # noqa: BLE001
            return ""
    try:
        return path.read_bytes()[:_READ].decode("latin1", errors="ignore")
    except OSError:
        return ""


def _exif_lonlat(path: Path) -> tuple[float, float, float] | None:
    if path.suffix.lower() not in {".jpg", ".jpeg"}:
        return None
    try:
        from PIL import Image
        from PIL.ExifTags import GPSTAGS

        with Image.open(path) as im:
            raw = im.getexif().get_ifd(0x8825)
        if not raw:
            return None
        gps = {GPSTAGS.get(key, key): value for key, value in raw.items()}
        if "GPSLatitude" not in gps or "GPSLongitude" not in gps:
            return None

        def _dms(values, ref: str) -> float:
            seq = list(values)
            if len(seq) == 3:
                deg = float(seq[0]) + float(seq[1]) / 60.0 + float(seq[2]) / 3600.0
            else:
                return 0.0
            if str(ref).upper().startswith(("S", "W")):
                deg = -deg
            return deg

        lat = _dms(gps["GPSLatitude"], str(gps.get("GPSLatitudeRef", "N")))
        lon = _dms(gps["GPSLongitude"], str(gps.get("GPSLongitudeRef", "E")))
        alt_raw = gps.get("GPSAltitude", 0)
        alt = float(alt_raw) if not isinstance(alt_raw, tuple) else float(alt_raw[0]) / float(alt_raw[1] or 1)
        return lat, lon, alt
    except Exception:  # noqa: BLE001
        return None


def _pose_from_file(path: Path) -> dict[str, float | None]:
    text = _file_text(path)
    lat = _float_tag(_LAT_RE, text)
    lon = _float_tag(_LON_RE, text)
    alt = _float_tag(_ALT_RE, text)
    if lat is None or lon is None:
        fallback = _exif_lonlat(path)
        if fallback is not None:
            lat, lon, alt = fallback
    return {
        "lat": lat,
        "lon": lon,
        "alt_m": alt,
        "agl_m": _float_tag(_AGL_RE, text),
        "yaw_deg": _float_tag(_YAW_RE, text),
    }


def _heading_delta(a: float, b: float) -> float:
    delta = abs(b - a) % 360.0
    return min(delta, 360.0 - delta)


def _ground_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    mid = math.radians((lat1 + lat2) / 2.0)
    north = (lat2 - lat1) * 111_320.0
    east = (lon2 - lon1) * 111_320.0 * math.cos(mid)
    return math.hypot(east, north)


def assign_flight_lines(shots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按曝光编号连航迹。航向突变或间距过大时切开。无定位的曝光不进航线。"""
    ordered = sorted(shots, key=lambda item: int(item["index"]))
    located = [item for item in ordered if item.get("has_pos")]
    gaps: list[float] = []
    for prev, cur in zip(located, located[1:]):
        gaps.append(_ground_m(float(prev["lat"]), float(prev["lon"]), float(cur["lat"]), float(cur["lon"])))
    median = 0.0
    if gaps:
        ranked = sorted(gaps)
        median = ranked[len(ranked) // 2]
    line_id = 0
    prev: dict[str, Any] | None = None
    by_index: dict[int, int | None] = {}
    for item in ordered:
        idx = int(item["index"])
        if not item.get("has_pos"):
            by_index[idx] = None
            continue
        if prev is None:
            line_id = 1
        else:
            yaw_prev = prev.get("yaw_deg")
            yaw_cur = item.get("yaw_deg")
            heading_break = (
                yaw_prev is not None
                and yaw_cur is not None
                and _heading_delta(float(yaw_prev), float(yaw_cur)) > HEADING_SPLIT_DEG
            )
            gap = _ground_m(float(prev["lat"]), float(prev["lon"]), float(item["lat"]), float(item["lon"]))
            gap_break = median > 0 and gap > median * GAP_SPLIT_RATIO
            if heading_break or gap_break:
                line_id += 1
        by_index[idx] = line_id
        prev = item
    out = []
    for item in ordered:
        row = dict(item)
        row["line_id"] = by_index[int(item["index"])]
        out.append(row)
    return out


def _band_sort(name: str) -> tuple[int, int | str]:
    if name == _BAND_ORDER_COLOR:
        return (0, 0)
    if name.endswith("nm"):
        try:
            return (1, int(name[:-2]))
        except ValueError:
            return (2, name)
    return (2, name)


def _group_shot_files(root: Path, camera_source: str | None = AUTO) -> tuple[str, bool, dict[int, dict[str, Any]]]:
    if not root.is_dir():
        raise HTTPException(400, "输入目录不存在")
    resolved = root.resolve()
    stamp = resolved.stat().st_mtime
    cache_key = f"{resolved}|{camera_source or AUTO}"
    cached = _GROUP_CACHE.get(cache_key)
    if cached is not None and cached[0] == stamp:
        return cached[1], cached[2], cached[3]
    files = [path for path in resolved.iterdir() if path.is_file()]
    try:
        source = normalize_source(camera_source)
        detected = source == AUTO
        if detected:
            source = detect_source(files)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    grouped: dict[int, dict[str, Any]] = {}
    if source == MAX_MS:
        for path in files:
            parsed = parse_ms_filename(path.name)
            if parsed is None:
                continue
            index, band, role = parsed
            shot = grouped.setdefault(
                index,
                {
                    "index": index,
                    "bands": [],
                    "files": {},
                    "pose_path": None,
                    "role": role,
                },
            )
            if band not in shot["bands"]:
                shot["bands"].append(band)
            shot["files"][band] = path
            if band == "Color" or shot["pose_path"] is None:
                shot["pose_path"] = path
    elif source == WAYHO_RGB:
        for path in files:
            matched = SEQ_NAME_RE.match(path.name)
            if matched is None:
                continue
            index = int(matched.group(1))
            grouped[index] = {
                "index": index,
                "bands": ["Color"],
                "files": {"Color": path},
                "pose_path": path,
                "role": "D",
            }
    else:
        raise HTTPException(400, "无法识别相机类型")
    if len(_GROUP_CACHE) > 8:
        _GROUP_CACHE.clear()
    _GROUP_CACHE[cache_key] = (stamp, source, detected, grouped)
    return source, detected, grouped


def scan_frame_shots(input_dir: Path, camera_source: str | None = AUTO) -> dict[str, Any]:
    """读目录里的曝光。一次曝光一条，通道列在 bands 里。"""
    root = Path(input_dir)
    source, detected, grouped = _group_shot_files(root, camera_source)

    if not grouped:
        raise HTTPException(400, f"按「{SOURCE_LABELS[source]}」在该目录里没有读到航片")

    shots: list[dict[str, Any]] = []
    for index in sorted(grouped):
        item = grouped[index]
        pose = _pose_from_file(item["pose_path"]) if item["pose_path"] is not None else {}
        lat = pose.get("lat")
        lon = pose.get("lon")
        shots.append(
            {
                "index": index,
                "bands": sorted(item["bands"], key=_band_sort),
                "lat": lat,
                "lon": lon,
                "alt_m": pose.get("alt_m"),
                "agl_m": pose.get("agl_m"),
                "yaw_deg": pose.get("yaw_deg"),
                "has_pos": lat is not None and lon is not None,
            }
        )
    shots = assign_flight_lines(shots)
    n_with_pos = sum(1 for shot in shots if shot["has_pos"])
    return {
        "camera_source": source,
        "camera_label": SOURCE_LABELS[source],
        "camera_detected": detected,
        "n_shots": len(shots),
        "n_with_pos": n_with_pos,
        "shots": shots,
    }


def _safe_band_name(band: str) -> str:
    text = (band or "").strip()
    if not text or "/" in text or "\\" in text or ".." in text:
        raise HTTPException(400, "波段名不合法")
    if text == "Color":
        return "Color"
    if text.endswith("nm"):
        try:
            return f"{int(text[:-2])}nm"
        except ValueError as exc:
            raise HTTPException(400, "波段名不合法") from exc
    raise HTTPException(400, "波段名不合法")


def resolve_shot_image(input_dir: Path, shot_index: int, band: str) -> Path:
    """按曝光编号和波段找到测区目录里的原文件。不接受客户端路径。"""
    root = Path(input_dir).resolve()
    wanted = _safe_band_name(band)
    _source, _detected, grouped = _group_shot_files(root)
    shot = grouped.get(int(shot_index))
    if shot is None:
        raise HTTPException(404, "这个目录里没有这次曝光")
    path = shot.get("files", {}).get(wanted)
    if path is None:
        raise HTTPException(404, "这次曝光没有这个波段")
    resolved = Path(path).resolve()
    if resolved.parent != root or not resolved.is_file():
        raise HTTPException(404, "航片文件不在该测区目录里")
    return resolved


def preview_shot_image(
    input_dir: Path,
    shot_index: int,
    band: str,
    max_side: int = 160,
) -> tuple[bytes, str]:
    """生成预览。Color 出 JPEG，多光谱 TIFF 出拉伸后的 PNG。"""
    from io import BytesIO

    from PIL import Image

    path = resolve_shot_image(input_dir, shot_index, band)
    limit = max(32, min(int(max_side or 160), 1600))
    suffix = path.suffix.lower()
    if suffix in {".jpg", ".jpeg"}:
        with Image.open(path) as im:
            rgb = im.convert("RGB")
            rgb.thumbnail((limit, limit))
            buf = BytesIO()
            rgb.save(buf, format="JPEG", quality=82, optimize=True)
            return buf.getvalue(), "image/jpeg"

    from app.services.inspect_media import _load_array, _preview_png

    array = _load_array(path)
    png, _w, _h, _scale = _preview_png(array, None, max_side=limit)
    return png, "image/png"


def resolved_dir(path: str) -> str:
    return str(Path(path).expanduser().resolve())


def load_excluded_indexes(db: Session, input_dir: str) -> list[int]:
    key = resolved_dir(input_dir)
    row = db.get(FrameShotExclusion, key)
    if row is None:
        return []
    return normalize_shot_indexes(row.shot_indexes)


def busy_job_for_dir(db: Session, input_dir: str) -> JobRun | None:
    key = resolved_dir(input_dir)
    rows = db.scalars(select(JobRun).where(JobRun.status.in_(BUSY))).all()
    for job in rows:
        try:
            if resolved_dir(job.input_dir) == key:
                return job
        except OSError:
            if job.input_dir == input_dir or job.input_dir == key:
                return job
    return None


def save_excluded_indexes(
    db: Session,
    *,
    input_dir: str,
    shot_indexes: list[int],
    user_id: int | None,
    known_indexes: set[int],
) -> list[int]:
    busy = busy_job_for_dir(db, input_dir)
    if busy is not None:
        raise HTTPException(409, f"任务 {busy.seq} 还在进行，现在只能查看，不能改排除名单")
    cleaned = normalize_shot_indexes(shot_indexes)
    unknown = [idx for idx in cleaned if idx not in known_indexes]
    if unknown:
        raise HTTPException(400, "排除名单里有这个目录中不存在的曝光编号")
    key = resolved_dir(input_dir)
    row = db.get(FrameShotExclusion, key)
    now = datetime.now(timezone.utc)
    if row is None:
        row = FrameShotExclusion(input_dir=key, shot_indexes=cleaned, updated_by=user_id, updated_at=now)
        db.add(row)
    else:
        row.shot_indexes = cleaned
        row.updated_by = user_id
        row.updated_at = now
    db.commit()
    return cleaned

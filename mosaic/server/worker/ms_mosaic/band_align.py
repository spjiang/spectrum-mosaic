"""多光谱波段配准到同一曝光的 Color 像方。

MAX 相机 7 个多光谱镜头之间有视轴差，同一曝光里各波段相对 550nm 偏 5–20 像素，
大多数曝光不变，但个别曝光某些波段会整体再跳十几到二十多像素；Color 与多光谱不是
同一时刻曝光，550nm 到 Color 的偏移随曝光在 20–60 像素之间变化，转弯处还带几度旋转。
不配准而直接借用 Color 的外方位，正射后各波段就差出同样多的像元，叠成彩色就是伪彩边。

每次曝光：
- 各波段 → 参考波段（550nm）一个单应。
- 与全测区中位关系相差超过复核距离时，不直接丢弃，改用留出点、空间分布、
  前后向一致性和影像梯度相关复核；复核通过才保留该曝光自己的单应。
- 直接匹配不可靠时，按需用同一次曝光的相邻波段桥接，且桥接链上的每一段和锚点都必须可靠。
- 仍不可靠时才用全测区中位关系，并记为低置信，保持原有覆盖。
- 参考波段 → Color 一个单应。匹配失败的借最近一次成功曝光。
二者相乘得到每张多光谱影像到同一曝光 Color 的单应。读图时先变换到 Color 像方，
正射就能直接用 Color 的内参和外方位，各波段与组 0 共用同一套几何。
"""

from __future__ import annotations

import hashlib
import json
import multiprocessing
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

REF_BAND = "550nm"
MIN_BAND_INLIERS = 60
MIN_COLOR_INLIERS = 40
RANSAC_PX = 2.0
RATIO = 0.8
# 单应的合理范围，超出说明匹配错了。
# 转弯处 Color 与多光谱的曝光时差会带出 4–6° 的旋转，旋转上限不能卡太紧。
MAX_SCALE_DEV = 0.05
MAX_ROT_DEG = 15.0
MAX_SHIFT_FRAC = 0.15
MAX_PERSPECTIVE = 1e-4
# 与全测区中位关系相差超过这个距离时进入复核，不再直接改用中位关系。
MAX_BAND_JUMP_PX = 15.0
CACHE_VERSION = 5

# 复核时要求匹配点铺开，避免局部聚集或重复纹理支撑一个外推失真的单应。
MIN_REVIEW_CELLS = 8
MIN_REVIEW_HULL = 0.45
MIN_REVIEW_RATIO = 0.5
MAX_HOLDOUT_P90 = 2.5
MAX_FORWARD_BACKWARD_PX = 2.0
MIN_UNIQUE_DST = 0.8
# 桥接每一段的最低要求。相邻波段光谱接近，匹配通常比直接对 550nm 稳定。
MIN_LINK_CELLS = 8
MIN_LINK_HULL = 0.35
MIN_LINK_RATIO = 0.25
MAX_LINK_P90 = 2.0
MAX_PATH_AGREE_PX = 2.0
# 影像梯度相关：响应过低的窗口不参与判断。
MIN_IMAGE_WINDOWS = 4
MIN_PHASE_RESPONSE = 0.08
MAX_IMAGE_SHIFT_PX = 1.0
MAX_IMAGE_P90_PX = 2.0
PROGRESS_EVERY = 10


def _log_pool_progress(log, label: str, done: int, total: int) -> None:
    """多进程任务按完成数报进度，避免整段计算结束前日志停住。"""
    if total <= 0:
        return
    if done == 1 or done == total or done % PROGRESS_EVERY == 0:
        log(f"{label} {done}/{total}")


@dataclass
class BandAlignment:
    """每张多光谱影像到同一曝光 Color 像方的单应，以及 Color 像幅尺寸。"""

    size: tuple[int, int]
    homographies: dict[int, np.ndarray] = field(default_factory=dict)
    ref_band: str = REF_BAND
    rig: dict[str, np.ndarray] = field(default_factory=dict)
    borrowed: dict[int, int] = field(default_factory=dict)
    band_fallback: int = 0
    decisions: dict[str, dict] = field(default_factory=dict)
    low_confidence: int = 0
    residuals: dict[int, dict] = field(default_factory=dict)
    # 曝光号 → 残差后仍确认不一致的源片范围（Color 像方），正射时优先避让。
    unstable: dict[int, list] = field(default_factory=dict)

    def for_band(self, indices) -> dict[int, tuple]:
        out = {}
        for i in indices:
            idx = int(i)
            if idx not in self.homographies:
                continue
            out[idx] = (self.homographies[idx], self.size, self.residuals.get(idx))
        return out


def _init_worker() -> None:
    import cv2

    cv2.setNumThreads(1)


def _features(path: str, cache_dir: str | None = None, max_features: int | None = None):
    """空三已提过的直接读缓存（CPU、显卡提的都行），没提过的现提，不写回空三缓存。"""
    import zipfile

    from ms_mosaic.features import MAX_FEATURES, _cache_path, extract

    if cache_dir:
        cached = _cache_path(Path(path), Path(cache_dir))
        if cached.is_file():
            try:
                with np.load(cached) as data:
                    return np.float32(data["keypoints"][:, :2]), np.float32(data["descriptors"])
            except (OSError, ValueError, KeyError, zipfile.BadZipFile):
                pass
    from ms_mosaic.rawio import read_gray8

    feats = extract(read_gray8(Path(path)), max_features=int(max_features or MAX_FEATURES))
    return np.float32(feats.keypoints[:, :2]), np.float32(feats.descriptors)


def _match(a, b) -> tuple[np.ndarray, np.ndarray]:
    """a → b 的比值检验匹配点。"""
    import cv2

    pa, da = a
    pb, db = b
    if da is None or db is None or len(pa) < 8 or len(pb) < 8:
        return np.zeros((0, 2), np.float32), np.zeros((0, 2), np.float32)
    pairs = cv2.BFMatcher(cv2.NORM_L2).knnMatch(da, db, k=2)
    good = [m for m, n in (p for p in pairs if len(p) == 2) if m.distance < RATIO * n.distance]
    src = np.float32([pa[m.queryIdx] for m in good]).reshape(-1, 2)
    dst = np.float32([pb[m.trainIdx] for m in good]).reshape(-1, 2)
    return src, dst


def _fit(src: np.ndarray, dst: np.ndarray) -> tuple[np.ndarray | None, int]:
    import cv2

    if len(src) < 8:
        return None, 0
    H, mask = cv2.findHomography(src, dst, cv2.USAC_MAGSAC, RANSAC_PX, maxIters=5000, confidence=0.999)
    if H is None or mask is None:
        return None, 0
    return H / H[2, 2], int(mask.sum())


def _wavelength(band: str) -> int | None:
    name = band[:-2] if band.endswith("nm") else band
    return int(name) if name.isdigit() else None


def _pair_key(a: str, b: str) -> str:
    return f"{a}>{b}"


def _candidate_pairs(bands: list[str], ref: str) -> list[tuple[str, str]]:
    """直接到参考波段的配对，以及波长相邻或隔一个波段的配对，供桥接使用。"""
    from ms_mosaic.band_graph import candidate_pairs

    return candidate_pairs(bands, ref)


def _pair_quality(src: np.ndarray, dst: np.ndarray, H: np.ndarray | None, size: tuple[int, int]) -> dict:
    """记录内点、留出点、空间覆盖和前后向一致性，供后续选择使用。"""
    import cv2

    quality = {
        "matches": int(len(src)),
        "inliers": 0,
        "ratio": 0.0,
        "cells": 0,
        "hull": 0.0,
        "p90": None,
        "holdout_n": 0,
        "holdout_med": None,
        "holdout_p90": None,
        "unique_dst": 0.0,
        "forward_backward": None,
    }
    if H is None or len(src) < 8:
        return quality
    proj = cv2.perspectiveTransform(src.reshape(-1, 1, 2), H).reshape(-1, 2)
    err = np.linalg.norm(proj - dst, axis=1)
    inl = err <= RANSAC_PX
    n_inl = int(inl.sum())
    quality["inliers"] = n_inl
    quality["ratio"] = float(inl.mean()) if len(src) else 0.0
    if n_inl:
        pts = src[inl]
        dpts = dst[inl]
        w, h = size
        cx = np.clip((pts[:, 0] / max(w, 1) * 4).astype(int), 0, 3)
        cy = np.clip((pts[:, 1] / max(h, 1) * 3).astype(int), 0, 2)
        quality["cells"] = int(len(set(zip(cx.tolist(), cy.tolist()))))
        if n_inl >= 3:
            quality["hull"] = float(cv2.contourArea(cv2.convexHull(pts.astype(np.float32))) / max(w * h, 1))
        quality["p90"] = float(np.percentile(err[inl], 90))
        uniq_src = len(np.unique(np.round(pts, 1), axis=0))
        uniq_dst = len(np.unique(np.round(dpts, 1), axis=0))
        quality["unique_dst"] = float(uniq_dst / max(uniq_src, 1))
    # 留出四分之一匹配点，用其余点拟合，检查未参与拟合的点是否仍然一致。
    idx = np.arange(len(src))
    hold = idx % 4 == 0
    if int((~hold).sum()) >= 8 and int(hold.sum()) >= 4:
        held_h, _ = _fit(src[~hold], dst[~hold])
        if held_h is not None:
            held = cv2.perspectiveTransform(src[hold].reshape(-1, 1, 2), held_h).reshape(-1, 2)
            held_err = np.linalg.norm(held - dst[hold], axis=1)
            ok = held_err <= 3.0
            quality["holdout_n"] = int(ok.sum())
            if ok.any():
                quality["holdout_med"] = float(np.median(held_err[ok]))
                quality["holdout_p90"] = float(np.percentile(held_err[ok], 90))
    # 正向再逆变换应回到原点。多点映到同一目标点的退化单应会在这里暴露。
    try:
        inv = np.linalg.inv(H)
        w, h = size
        grid = np.array(
            [(x, y) for x in np.linspace(w * 0.1, w * 0.9, 5) for y in np.linspace(h * 0.1, h * 0.9, 5)],
            np.float32,
        )
        fwd = cv2.perspectiveTransform(grid.reshape(-1, 1, 2), H)
        back = cv2.perspectiveTransform(fwd, inv).reshape(-1, 2)
        delta = np.linalg.norm(back - grid, axis=1)
        if np.isfinite(delta).all():
            quality["forward_backward"] = float(np.percentile(delta, 90))
        else:
            quality["forward_backward"] = float("inf")
    except np.linalg.LinAlgError:
        quality["forward_backward"] = float("inf")
    return quality


def _estimate_pair(src_feat, dst_feat, size: tuple[int, int]):
    src, dst = _match(src_feat, dst_feat)
    H, n = _fit(src, dst)
    quality = _pair_quality(src, dst, H, size)
    # 与旧缓存一致，内点数使用 RANSAC 掩膜计数。
    quality["inliers"] = int(n)
    # 保存少量内点，便于之后比较中位关系在同一批对应点上的残差。
    sample = []
    if H is not None and len(src):
        import cv2

        proj = cv2.perspectiveTransform(src.reshape(-1, 1, 2), H).reshape(-1, 2)
        inl = np.flatnonzero(np.linalg.norm(proj - dst, axis=1) <= RANSAC_PX)
        if len(inl) > 240:
            inl = inl[np.linspace(0, len(inl) - 1, 240).astype(int)]
        sample = np.column_stack([src[inl], dst[inl]]).round(2).tolist() if len(inl) else []
    return [None if H is None else H.tolist(), int(n)], quality, sample


def _shot_worker(job):
    """一次曝光：直接匹配、相邻波段匹配，以及参考波段 → 几何主波段。返回可 JSON 化的结果。"""
    shot, ref, paths, cache_dir, max_features, size, primary = job
    feats = {band: _features(path, cache_dir, max_features) for band, path in paths.items()}
    ms = [band for band in paths if band != primary]
    bands = {}
    quality = {}
    samples = {}
    pairs = {}
    for src_band, dst_band in _candidate_pairs(ms, ref):
        if src_band not in feats or dst_band not in feats:
            continue
        entry, q, sample = _estimate_pair(feats[src_band], feats[dst_band], size)
        # 独立反向匹配，避免只用同一矩阵求逆来证明一致性。
        _rev_entry, rev_q, _rev_sample = _estimate_pair(feats[dst_band], feats[src_band], size)
        q = dict(q)
        q["reverse_inliers"] = rev_q.get("inliers")
        q["reverse_holdout_p90"] = rev_q.get("holdout_p90")
        key = _pair_key(src_band, dst_band)
        if dst_band == ref:
            bands[src_band] = entry
            quality[src_band] = q
            samples[src_band] = sample
        else:
            pairs[key] = {"H": entry[0], "n": entry[1], "quality": q}
    if ref == primary or primary not in feats or ref not in feats:
        H, n = np.eye(3), 10**6
        quality[primary] = {
            "cells": 12,
            "hull": 1.0,
            "ratio": 1.0,
            "p90": 0.0,
            "holdout_n": 8,
            "holdout_p90": 0.0,
            "unique_dst": 1.0,
            "forward_backward": 0.0,
        }
    else:
        entry, q, sample = _estimate_pair(feats[ref], feats[primary], size)
        H = None if entry[0] is None else np.asarray(entry[0], float)
        n = int(entry[1])
        quality[primary] = q
        samples[primary] = sample
    return (
        int(shot),
        bands,
        [None if H is None else np.asarray(H, float).tolist(), n],
        quality,
        samples,
        pairs,
    )


def plausible(H: np.ndarray, size: tuple[int, int]) -> bool:
    """近似平移加小旋转、小缩放的单应才算对。"""
    w, h = size
    if not np.isfinite(H).all() or abs(float(np.linalg.det(H))) < 1e-8:
        return False
    a = H[:2, :2]
    scale = float(np.sqrt(abs(np.linalg.det(a))))
    rot = float(np.degrees(np.arctan2(a[1, 0] - a[0, 1], a[0, 0] + a[1, 1])))
    shift = np.abs(_apply(H, (w / 2.0, h / 2.0)) - np.array([w / 2.0, h / 2.0]))
    return (
        abs(scale - 1.0) <= MAX_SCALE_DEV
        and abs(rot) <= MAX_ROT_DEG
        and shift[0] <= MAX_SHIFT_FRAC * w
        and shift[1] <= MAX_SHIFT_FRAC * h
        and float(np.abs(H[2, :2]).max()) <= MAX_PERSPECTIVE
    )


def _apply(H: np.ndarray, pt) -> np.ndarray:
    p = H @ np.array([pt[0], pt[1], 1.0])
    if abs(p[2]) < 1e-12:
        return np.array([np.inf, np.inf])
    return p[:2] / p[2]


def _corner_gap(A: np.ndarray, B: np.ndarray, size: tuple[int, int]) -> float:
    """两个单应在像幅四角和中心的最大位置差（像素）。"""
    w, h = size
    pts = [(0, 0), (w, 0), (0, h), (w, h), (w / 2.0, h / 2.0)]
    gaps = [float(np.linalg.norm(_apply(A, p) - _apply(B, p))) for p in pts]
    return max(gaps) if all(np.isfinite(gaps)) else float("inf")


def _pick_ref(bands) -> str:
    from ms_mosaic.band_graph import pick_reference

    return pick_reference(list(bands))


def _median_h(mats: list[np.ndarray]) -> np.ndarray:
    H = np.median(np.stack(mats), axis=0)
    return H / H[2, 2]


def _file_fingerprint(path: str) -> list:
    try:
        st = Path(path).stat()
        return [int(st.st_size), int(st.st_mtime_ns)]
    except OSError:
        return [None, None]


def _cache_key(paths: dict[int, dict[str, str]], ref: str, max_features: int | None = None) -> str:
    blob = json.dumps(
        {
            "v": CACHE_VERSION,
            "ref": ref,
            "max_features": max_features,
            "paths": {str(k): v for k, v in sorted(paths.items())},
            "files": {
                str(k): {band: _file_fingerprint(path) for band, path in sorted(v.items())}
                for k, v in sorted(paths.items())
            },
        },
        sort_keys=True,
    ).encode()
    return hashlib.sha1(blob).hexdigest()[:16]


def _load_cache(path: Path | None, key: str):
    if path is None or not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data.get("shots") if data.get("key") == key else None


def _save_cache(path: Path | None, key: str, shots: dict) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"key": key, "shots": shots}), encoding="utf-8")
    except OSError:
        pass


def _num(value, default=None):
    if value is None:
        return default
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    return value if np.isfinite(value) else default


def _geometry_ok(H: np.ndarray | None, quality: dict | None, size: tuple[int, int]) -> bool:
    if H is None or not plausible(H, size):
        return False
    quality = quality or {}
    if _num(quality.get("unique_dst"), 1.0) < MIN_UNIQUE_DST:
        return False
    fb = quality.get("forward_backward")
    if fb is not None and (not np.isfinite(float(fb)) or float(fb) > MAX_FORWARD_BACKWARD_PX):
        return False
    return True


def _spread_ok(quality: dict | None, *, cells: int, hull: float, ratio: float, p90: float) -> bool:
    quality = quality or {}
    if int(quality.get("cells") or 0) < cells:
        return False
    if float(quality.get("hull") or 0.0) < hull:
        return False
    if float(quality.get("ratio") or 0.0) < ratio:
        return False
    residual = quality.get("p90")
    if residual is None or float(residual) > p90:
        return False
    hold_p90 = quality.get("holdout_p90")
    if int(quality.get("holdout_n") or 0) < 8:
        return False
    if hold_p90 is None or float(hold_p90) > MAX_HOLDOUT_P90:
        return False
    return True


def _direct_review_ok(quality: dict | None) -> bool:
    return _spread_ok(
        quality,
        cells=MIN_REVIEW_CELLS,
        hull=MIN_REVIEW_HULL,
        ratio=MIN_REVIEW_RATIO,
        p90=2.0,
    )


def _direct_accept_ok(H: np.ndarray | None, n: int, quality: dict | None, size: tuple[int, int]) -> bool:
    """直接匹配无论是否接近中位关系，都要过内点、几何和空间分布检查。"""
    return n >= MIN_BAND_INLIERS and _geometry_ok(H, quality, size) and _direct_review_ok(quality)


def _color_accept_ok(H: np.ndarray | None, n: int, quality: dict | None, size: tuple[int, int]) -> bool:
    """参考波段到 Color 的单应影响全部多光谱，检查不能只看内点数。"""
    if n < MIN_COLOR_INLIERS or not _geometry_ok(H, quality, size):
        return False
    quality = quality or {}
    if int(quality.get("cells") or 0) < 6:
        return False
    if float(quality.get("hull") or 0.0) < 0.25:
        return False
    hold_n = int(quality.get("holdout_n") or 0)
    hold_p90 = quality.get("holdout_p90")
    # Color 与多光谱纹理不同，留出误差略宽于多光谱之间的 2.5 px。超过 3 px 才拒绝本曝光自己的单应。
    if hold_n >= 8 and (hold_p90 is None or float(hold_p90) > 3.0):
        return False
    return True


def _link_ok(H: np.ndarray | None, n: int, quality: dict | None, size: tuple[int, int]) -> bool:
    if n < MIN_BAND_INLIERS or not _geometry_ok(H, quality, size):
        return False
    return _spread_ok(
        quality,
        cells=MIN_LINK_CELLS,
        hull=MIN_LINK_HULL,
        ratio=MIN_LINK_RATIO,
        p90=MAX_LINK_P90,
    )


def _gradient(image: np.ndarray) -> np.ndarray:
    import cv2

    image = image.astype(np.float32)
    gx = cv2.Sobel(image, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(image, cv2.CV_32F, 0, 1, ksize=3)
    return cv2.magnitude(gx, gy)


def image_alignment(src: np.ndarray, dst: np.ndarray, H: np.ndarray) -> dict:
    """把源影像按单应变换到目标影像，用分块梯度相位相关估计剩余偏移。"""
    import cv2

    warped = cv2.warpPerspective(
        src.astype(np.float32),
        H,
        (dst.shape[1], dst.shape[0]),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=float("nan"),
    )
    valid = np.isfinite(warped)
    warped = np.where(valid, warped, 0.0)
    gs = _gradient(warped)
    gd = _gradient(dst)
    shifts = []
    responses = []
    win = 384
    height, width = dst.shape[:2]
    for y in range(128, height - 128 - win + 1, win):
        for x in range(128, width - 128 - win + 1, win):
            if valid[y : y + win, x : x + win].mean() < 0.98:
                continue
            a = gs[y : y + win, x : x + win]
            b = gd[y : y + win, x : x + win]
            if float(a.std()) < 1e-3 or float(b.std()) < 1e-3:
                continue
            a = a - a.mean()
            b = b - b.mean()
            (dx, dy), response = cv2.phaseCorrelate(a, b, cv2.createHanningWindow((win, win), cv2.CV_32F))
            shifts.append(float(np.hypot(dx, dy)))
            responses.append(float(response))
    shifts_arr = np.asarray(shifts, float)
    resp_arr = np.asarray(responses, float)
    good = resp_arr >= MIN_PHASE_RESPONSE if len(resp_arr) else np.zeros(0, bool)
    return {
        "windows": int(len(shifts_arr)),
        "good": int(good.sum()) if len(good) else 0,
        "median": float(np.median(shifts_arr[good])) if good.any() else None,
        "p90": float(np.percentile(shifts_arr[good], 90)) if good.any() else None,
        "response": float(np.median(resp_arr)) if len(resp_arr) else None,
    }


def _review_worker(job):
    """对偏离中位关系的候选，比较它和中位关系在原片上的梯度对齐程度。"""
    import cv2

    from ms_mosaic.rawio import read_gray8

    cv2.setNumThreads(1)
    key, src_path, dst_path, candidate, median = job
    try:
        src = read_gray8(Path(src_path))
        dst = read_gray8(Path(dst_path))
        cand = image_alignment(src, dst, np.asarray(candidate, float))
        prior = image_alignment(src, dst, np.asarray(median, float))
    except Exception as exc:  # 读图失败时不采纳待复核候选
        return key, {"error": str(exc)}
    return key, {"candidate": cand, "median": prior}


def _image_supports_candidate(result: dict | None) -> bool | None:
    """True 支持候选，False 支持中位关系，None 表示影像相关不足以判断。"""
    if not result or "candidate" not in result:
        return None
    cand = result["candidate"]
    prior = result["median"]
    if int(cand.get("good") or 0) < MIN_IMAGE_WINDOWS or cand.get("median") is None:
        return None
    candidate_good = cand["median"] <= MAX_IMAGE_SHIFT_PX and (cand.get("p90") or 99) <= MAX_IMAGE_P90_PX
    if not candidate_good:
        if int(prior.get("good") or 0) >= MIN_IMAGE_WINDOWS and prior.get("median") is not None:
            if prior["median"] + 1.0 < cand["median"]:
                return False
        return None
    if int(prior.get("good") or 0) >= MIN_IMAGE_WINDOWS and prior.get("median") is not None:
        if prior["median"] <= cand["median"] + 0.5:
            return False
    return True


def _sample_residual(sample, H: np.ndarray) -> float | None:
    import cv2

    if not sample:
        return None
    pts = np.asarray(sample, np.float32)
    if pts.ndim != 2 or pts.shape[1] != 4 or len(pts) < 8:
        return None
    proj = cv2.perspectiveTransform(pts[:, :2].reshape(-1, 1, 2), H).reshape(-1, 2)
    err = np.linalg.norm(proj - pts[:, 2:], axis=1)
    if not np.isfinite(err).all():
        return None
    return float(np.median(err))


def _lookup_pair(entry: dict, src: str, dst: str):
    """返回 src → dst 的单应、内点数和质量。反向存储时取逆。"""
    if dst == entry.get("ref"):
        item = (entry.get("bands") or {}).get(src)
        if item is None:
            return None, 0, {}
        H = None if item[0] is None else np.asarray(item[0], float)
        return H, int(item[1]), (entry.get("quality") or {}).get(src) or {}
    pairs = entry.get("pairs") or {}
    forward = pairs.get(_pair_key(src, dst))
    if forward is not None:
        H = None if forward.get("H") is None else np.asarray(forward["H"], float)
        return H, int(forward.get("n") or 0), forward.get("quality") or {}
    backward = pairs.get(_pair_key(dst, src))
    if backward is None or backward.get("H") is None:
        return None, 0, {}
    try:
        H = np.linalg.inv(np.asarray(backward["H"], float))
        H = H / H[2, 2]
    except np.linalg.LinAlgError:
        return None, 0, {}
    return H, int(backward.get("n") or 0), backward.get("quality") or {}


def _link_support(n: int, quality: dict) -> float:
    """桥接段的支持度：内点越多、分布越广，权重越高。"""
    hull = float(quality.get("hull") or 0.0)
    cells = int(quality.get("cells") or 0)
    return float(n) * max(hull, 0.05) * max(cells, 1) / 12.0


def _bridge_candidates(band: str, entry: dict, chosen: dict, ref: str, size: tuple[int, int]):
    """用同一曝光里已经可靠配准的波段作锚点，只经过一段可靠的波段间关系。"""
    candidates = []
    band_wl = _wavelength(band)
    for anchor, (anchor_h, anchor_choice, state) in chosen.items():
        if anchor == band or not state.get("reliable"):
            continue
        anchor_wl = _wavelength(anchor)
        # 波长距离只影响候选排序，不单独否决一条匹配质量足够的桥接关系。
        link_h, link_n, link_q = _lookup_pair(entry, band, anchor)
        if not _link_ok(link_h, link_n, link_q, size):
            continue
        H = anchor_h @ link_h
        if abs(H[2, 2]) < 1e-12:
            continue
        H = H / H[2, 2]
        if not plausible(H, size):
            continue
        distance = 0 if anchor_wl is None or band_wl is None else abs(anchor_wl - band_wl)
        candidates.append(
            {
                "H": H,
                "anchor": anchor,
                "anchor_choice": anchor_choice,
                "support": _link_support(link_n, link_q),
                "distance": distance,
                "link": {
                    "from": band,
                    "to": anchor,
                    "inliers": link_n,
                    "cells": link_q.get("cells"),
                    "hull": link_q.get("hull"),
                    "holdout_p90": link_q.get("holdout_p90"),
                },
            }
        )
    return candidates


def _choose_bridge(candidates: list[dict], size: tuple[int, int]):
    """按候选之间的一致性分组，选择支持度最高且彼此一致的一组。"""
    if not candidates:
        return None
    groups = []
    for cand in candidates:
        members = [other for other in candidates if _corner_gap(other["H"], cand["H"], size) <= MAX_PATH_AGREE_PX]
        groups.append(members)
    def group_score(members):
        return (sum(item["support"] for item in members), len(members))
    best = max(groups, key=group_score)
    best_score = group_score(best)
    others = [
        group
        for group in groups
        if group and _corner_gap(group[0]["H"], best[0]["H"], size) > MAX_PATH_AGREE_PX
    ]
    if others:
        rival = max(others, key=group_score)
        # 另一组支持度接近时，说明候选互相矛盾，不勉强选择。
        if group_score(rival)[0] >= 0.8 * best_score[0] and len(best) < 2:
            return None
    pick = max(best, key=lambda item: (item["support"], -item["distance"]))
    return pick["H"], pick["anchor"], pick["link"], len(best), len(candidates)


def _adjacent_anchor(band: str, bands, ref: str) -> str | None:
    from ms_mosaic.band_graph import adjacent_anchor

    return adjacent_anchor(band, list(bands), ref)
_IMAGE_CACHE: dict[str, np.ndarray] = {}


def _read_cached_gray(path: str) -> np.ndarray:
    from ms_mosaic.rawio import read_gray8

    if path not in _IMAGE_CACHE:
        if len(_IMAGE_CACHE) > 12:
            _IMAGE_CACHE.clear()
        _IMAGE_CACHE[path] = read_gray8(Path(path))
    return _IMAGE_CACHE[path]


def _prefer_adjacent_bridge(shot, band, direct, quality, entry, chosen, usable, size, ref):
    """近红外当前选择若与可靠的相邻波段不一致，用影像相关决定是否改用桥接。

    800nm、850nm 与相邻近红外波段的匹配通常有上千个分布均匀的内点。
    直接对 550nm 的匹配即使中位残差不超过 1 像素，局部或边角仍可能偏出数像素，
    所以同时比较中位残差和 P90，只在桥接不差且至少一项明显更好时替换。
    """
    anchor = _adjacent_anchor(band, list(chosen), ref)
    if anchor is None or anchor not in chosen or not chosen[anchor][2].get("reliable"):
        return None
    if band not in usable.get(shot, {}) or anchor not in usable.get(shot, {}):
        return None
    link_h, link_n, link_q = _lookup_pair(entry, band, anchor)
    if not _link_ok(link_h, link_n, link_q, size):
        return None
    anchor_h = chosen[anchor][0]
    bridge = anchor_h @ link_h
    bridge = bridge / bridge[2, 2]
    if not plausible(bridge, size):
        return None
    if _corner_gap(direct, bridge, size) <= 0.7:
        return None
    try:
        relative_direct = np.linalg.inv(anchor_h) @ direct
        relative_direct = relative_direct / relative_direct[2, 2]
        src = _read_cached_gray(usable[shot][band])
        dst = _read_cached_gray(usable[shot][anchor])
        direct_check = image_alignment(src, dst, relative_direct)
        bridge_check = image_alignment(src, dst, link_h)
    except Exception:
        return None
    if int(direct_check.get("good") or 0) < MIN_IMAGE_WINDOWS or int(bridge_check.get("good") or 0) < MIN_IMAGE_WINDOWS:
        return None
    if direct_check.get("median") is None or bridge_check.get("median") is None:
        return None
    if bridge_check["median"] > MAX_IMAGE_SHIFT_PX:
        return None
    band_wl = _wavelength(band)
    anchor_wl = _wavelength(anchor)
    nir_like = band_wl is not None and band_wl >= 780 and anchor_wl is not None and abs(band_wl - anchor_wl) <= 60
    if nir_like:
        current_p90 = direct_check.get("p90")
        bridge_p90 = bridge_check.get("p90")
        if current_p90 is None or bridge_p90 is None:
            return None
        if bridge_p90 > MAX_IMAGE_P90_PX:
            return None
        # 桥接在中位和 P90 上都不能更差。
        if bridge_check["median"] > direct_check["median"] + 0.1 or bridge_p90 > current_p90 + 0.2:
            return None
        median_better = bridge_check["median"] + 0.15 <= direct_check["median"]
        tail_better = bridge_p90 + 0.4 <= current_p90
        if not (median_better or tail_better):
            return None
    else:
        # 光谱差异较大的相邻波段，沿用只看中位残差的严格条件。
        if direct_check["median"] <= 1.0:
            return None
        if bridge_check["median"] + 0.5 >= direct_check["median"]:
            return None
    check = {"direct": direct_check, "bridge": bridge_check, "difference_px": _corner_gap(direct, bridge, size)}
    link_info = {
        "from": band,
        "to": anchor,
        "inliers": link_n,
        "cells": link_q.get("cells"),
        "hull": link_q.get("hull"),
        "holdout_p90": link_q.get("holdout_p90"),
    }
    return bridge, anchor, link_info, check


def _jsonable(value):
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, (np.floating, np.integer)):
        return value.item()
    if isinstance(value, float) and not np.isfinite(value):
        return None
    return value


def _write_quality(cache_path: Path | None, payload: dict) -> None:
    if cache_path is None:
        return
    path = cache_path.with_name("band_align_quality.json")
    try:
        path.write_text(json.dumps(_jsonable(payload), ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def estimate_alignment(
    shots: dict[int, dict[str, str]],
    image_index: dict[tuple[int, str], int],
    color_size: tuple[int, int],
    *,
    workers: int = 4,
    cache_path: Path | None = None,
    feature_cache_dir: Path | None = None,
    max_features: int | None = None,
    log: Callable[[str], None] = lambda *_: None,
    primary_band: str = "Color",
) -> BandAlignment | None:
    """shots: 曝光号 → {波段: 路径}；image_index: (曝光号, 波段) → 影像号。

    参考波段与几何主波段一次都对不上时返回 None，调用方退回按主波段外方位直接迁移。
    """
    primary = primary_band or "Color"
    ms_bands = sorted({b for paths in shots.values() for b in paths if b != primary})
    if not ms_bands:
        return None
    ref = _pick_ref(ms_bands if primary == "Color" or primary not in ms_bands else [primary, *ms_bands])
    if primary != "Color" and primary in {b for paths in shots.values() for b in paths}:
        # 没有 Color 时，几何主波段同时作为配准参考，避免再绕一层未知镜头。
        ref = primary
        ms_bands = sorted({b for paths in shots.values() for b in paths if b != primary})
    usable = {s: p for s, p in shots.items() if primary in p and ref in p}
    if not usable:
        return None
    key = _cache_key(usable, ref, max_features)

    raw = _load_cache(cache_path, key)
    if raw is not None:
        log(f"波段配准沿用缓存（参考 {ref}，{len(raw)} 次曝光）")
    else:
        log(
            f"波段配准：{len(usable)} 次曝光，各波段先对 {ref}，并计算相邻波段关系，"
            f"{ref} 再对 {primary}，{workers} 进程"
        )
        ctx = multiprocessing.get_context("spawn")
        fdir = str(feature_cache_dir) if feature_cache_dir is not None else None
        jobs = [(s, ref, usable[s], fdir, max_features, tuple(color_size), primary) for s in sorted(usable)]
        raw = {}
        with ProcessPoolExecutor(max_workers=max(1, int(workers)), mp_context=ctx, initializer=_init_worker) as pool:
            done = 0
            futures = [pool.submit(_shot_worker, job) for job in jobs]
            for fut in as_completed(futures):
                shot, bands, color, quality, samples, pairs = fut.result()
                raw[str(shot)] = {
                    "bands": bands,
                    "color": color,
                    "quality": quality,
                    "samples": samples,
                    "pairs": pairs,
                    "ref": ref,
                }
                done += 1
                _log_pool_progress(log, "波段配准：逐曝光匹配", done, len(jobs))
        _save_cache(cache_path, key, raw)

    def _ok(entry, min_n):
        H, n = entry
        if H is None or n < min_n:
            return None
        H = np.asarray(H, float)
        return H if plausible(H, color_size) else None

    per_band: dict[str, dict[int, np.ndarray]] = {b: {} for b in ms_bands if b != ref}
    color_h: dict[int, np.ndarray] = {}
    for s, entry in raw.items():
        shot = int(s)
        entry.setdefault("ref", ref)
        for band, e in entry["bands"].items():
            H = _ok(e, MIN_BAND_INLIERS)
            if H is not None and band in per_band:
                per_band[band][shot] = H
        H = _ok(entry["color"], MIN_COLOR_INLIERS)
        color_quality = (entry.get("quality") or {}).get(primary) or {}
        if H is not None and _color_accept_ok(H, int(entry["color"][1]), color_quality, color_size):
            color_h[shot] = H
    if not color_h:
        log(f"波段配准：{ref} 与 {primary} 没有一次曝光能对上，退回按主波段外方位直接迁移")
        return None

    rig = {ref: np.eye(3)}
    for band, got in per_band.items():
        if got:
            rig[band] = _median_h(list(got.values()))
            c = _apply(rig[band], (color_size[0] / 2.0, color_size[1] / 2.0))
            log(
                f"波段配准：{band} → {ref} {len(got)}/{len(usable)} 次曝光直接对上，"
                f"中位偏移 ({c[0] - color_size[0] / 2.0:+.1f}, {c[1] - color_size[1] / 2.0:+.1f}) px"
            )
        else:
            log(f"波段配准：{band} → {ref} 一次都没对上，该波段不配准")

    # 偏离中位关系的候选先做影像复核。
    review_jobs = []
    for s, entry in raw.items():
        shot = int(s)
        for band in per_band:
            if band not in rig or band not in usable.get(shot, {}) or ref not in usable.get(shot, {}):
                continue
            H = per_band[band].get(shot)
            if H is None:
                continue
            if _corner_gap(H, rig[band], color_size) <= MAX_BAND_JUMP_PX:
                continue
            quality = (entry.get("quality") or {}).get(band) or {}
            if not _geometry_ok(H, quality, color_size) or not _direct_review_ok(quality):
                continue
            review_jobs.append(
                (
                    f"{shot}|{band}",
                    usable[shot][band],
                    usable[shot][ref],
                    H.tolist(),
                    rig[band].tolist(),
                )
            )
    reviews = {}
    if review_jobs:
        log(f"波段配准：{len(review_jobs)} 张偏离中位关系的候选进入影像复核")
        ctx = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(
            max_workers=max(1, min(int(workers), len(review_jobs))),
            mp_context=ctx,
            initializer=_init_worker,
        ) as pool:
            done = 0
            futures = [pool.submit(_review_worker, job) for job in review_jobs]
            for fut in as_completed(futures):
                item_key, result = fut.result()
                reviews[item_key] = result
                done += 1
                _log_pool_progress(log, "波段配准：影像复核", done, len(review_jobs))

    align = BandAlignment(size=color_size, ref_band=ref, rig=rig)
    residual_used = 0
    residual_skipped = 0
    residual_skips: dict[str, str] = {}
    residual_reports: dict[str, dict] = {}
    source_small_windows: dict[str, dict] = {}
    cluster_used = 0
    cycle_checked = 0
    cycle_over_2px = 0
    cycle_max = 0.0
    cycle_interior_over_2px = 0
    cycle_interior_max = 0.0
    residual_jobs = []
    ordered = np.array(sorted(color_h))
    choice_counts: Counter = Counter()
    spectral_order = sorted(
        (b for b in ms_bands if b != ref),
        key=lambda b: abs((_wavelength(b) or 550) - (_wavelength(ref) or 550)),
    )

    for shot in sorted(usable):
        entry = raw[str(shot)]
        G = color_h.get(shot)
        if G is None:
            own = _ok(entry["color"], MIN_COLOR_INLIERS)
            if own is not None and _geometry_ok(own, (entry.get("quality") or {}).get(primary) or {}, color_size):
                # 本曝光已有可用单应时，不用邻近曝光替换。邻近曝光的 Color 偏移可差几十像素。
                G = own
                align.low_confidence += 1
            else:
                near = int(ordered[np.argmin(np.abs(ordered - shot))])
                G = color_h[near]
                align.borrowed[shot] = near
                align.low_confidence += 1
        chosen: dict[str, tuple[np.ndarray, str, dict]] = {ref: (np.eye(3), "reference", {"reliable": True})}

        for band in spectral_order:
            if band not in rig:
                continue
            item = (entry.get("bands") or {}).get(band)
            quality = (entry.get("quality") or {}).get(band) or {}
            direct = None
            direct_n = 0
            old_reason = "缺少直接匹配"
            if item is not None:
                direct_n = int(item[1])
                if item[0] is not None:
                    direct = np.asarray(item[0], float)
                if direct is None:
                    old_reason = "直接匹配未得到单应"
                elif direct_n < MIN_BAND_INLIERS:
                    old_reason = f"直接匹配内点 {direct_n} 少于 {MIN_BAND_INLIERS}"
                elif not plausible(direct, color_size):
                    old_reason = "直接匹配的几何不合理"
                elif not _geometry_ok(direct, quality, color_size):
                    old_reason = "直接匹配退化或前后向不一致"

            gap = None if direct is None else _corner_gap(direct, rig[band], color_size)
            info = {
                "inliers": direct_n,
                "gap_to_median_px": None if gap is None or not np.isfinite(gap) else round(float(gap), 3),
                "quality": quality,
            }
            accepted_direct = _direct_accept_ok(direct, direct_n, quality, color_size)
            decision = None
            B = None

            if accepted_direct and gap is not None and gap <= MAX_BAND_JUMP_PX:
                B = direct
                decision = "direct"
                info["reason"] = "直接匹配通过原有内点和几何检查，且接近全测区中位关系"
            elif accepted_direct and gap is not None and gap > MAX_BAND_JUMP_PX:
                if _direct_review_ok(quality):
                    image_result = reviews.get(f"{shot}|{band}")
                    support = _image_supports_candidate(image_result)
                    median_residual = _sample_residual((entry.get("samples") or {}).get(band), rig[band])
                    info["image_check"] = image_result
                    info["median_residual_on_matches_px"] = median_residual
                    feature_prefers = median_residual is not None and median_residual > 3.0
                    if support is True or (support is None and feature_prefers):
                        B = direct
                        decision = "direct_reviewed"
                        info["reason"] = "偏离中位关系，但留出点、空间分布和独立复核支持该曝光自己的单应"
                    else:
                        old_reason = "偏离中位关系，复核未支持该候选"
                else:
                    old_reason = "偏离中位关系，匹配点分布或留出检验不足以支持该候选"

            if B is None:
                bridges = _bridge_candidates(band, entry, chosen, ref, color_size)
                picked = _choose_bridge(bridges, color_size)
                if picked is not None:
                    B, anchor, link_info, agreeing, total = picked
                    decision = "bridge"
                    info["reason"] = "直接匹配不可靠，采用同一次曝光中已确认可靠的相邻波段作为锚点"
                    info["path"] = [band, anchor, ref] if anchor != ref else [band, ref]
                    info["anchor"] = anchor
                    info["links"] = [link_info]
                    info["agreeing_paths"] = agreeing
                    info["candidate_paths"] = total
                    info["anchor_choice"] = chosen[anchor][1]
                elif bridges:
                    old_reason += "；桥接候选之间不一致"
                else:
                    old_reason += "；没有可靠的相邻波段桥接"

            # 对已经选出的近红外关系，再与已确定的相邻波段核对。
            # 锚点若在前面被改成桥接，后续波段必须相对这个最终锚点保持一致。
            anchor_now = _adjacent_anchor(band, list(chosen), ref)
            band_wl = _wavelength(band)
            anchor_wl = _wavelength(anchor_now) if anchor_now else None
            ref_wl = _wavelength(ref)
            closer_neighbor = (
                anchor_now is not None
                and (
                    band_wl is None
                    or anchor_wl is None
                    or ref_wl is None
                    or abs(band_wl - anchor_wl) < abs(band_wl - ref_wl)
                )
            )
            if B is not None and decision != "median" and closer_neighbor:
                replacement = _prefer_adjacent_bridge(
                    shot, band, B, quality, entry, chosen, usable, color_size, ref
                )
                if replacement is not None:
                    previous = decision
                    B, anchor, link_info, check = replacement
                    decision = "bridge"
                    info["reason"] = "当前配准与相邻波段关系不一致，相邻波段影像复核支持桥接结果"
                    info["previous_choice"] = previous
                    info["path"] = [band, anchor, ref]
                    info["anchor"] = anchor
                    info["links"] = [link_info]
                    info["anchor_choice"] = chosen[anchor][1]
                    info["adjacent_check"] = check

            reliable = B is not None
            if B is None:
                B = rig[band]
                decision = "median"
                align.band_fallback += 1
                align.low_confidence += 1
                info["reason"] = old_reason + "；暂用全测区中位关系以保持覆盖，记为低置信"
            H = G @ B
            idx = image_index.get((shot, band))
            if idx is not None:
                align.homographies[idx] = H / H[2, 2]
            chosen[band] = (B, decision, {"reliable": reliable})
            info["choice"] = decision
            info["reliable"] = reliable
            align.decisions[f"{shot}|{band}"] = info
            choice_counts[decision] += 1

        if ref in rig:
            idx = image_index.get((shot, ref))
            if idx is not None:
                H = G @ chosen[ref][0]
                align.homographies[idx] = H / H[2, 2]
        residual_jobs.append((shot, usable[shot], chosen, np.asarray(G, float)))
        cycle_checked, cycle_over_2px, cycle_max, cycle_interior_over_2px, cycle_interior_max = _accumulate_cycle(
            entry,
            chosen,
            ref,
            color_size,
            cycle_checked,
            cycle_over_2px,
            cycle_max,
            cycle_interior_over_2px,
            cycle_interior_max,
        )

    if residual_jobs:
        log(f"波段配准：开始逐曝光局部残差，{len(residual_jobs)} 次曝光，{max(1, int(workers))} 进程")
        ctx = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(
            max_workers=max(1, min(int(workers), len(residual_jobs))),
            mp_context=ctx,
            initializer=_init_worker,
        ) as pool:
            packed = [
                (shot, paths, chosen, G, ref, primary, color_size)
                for shot, paths, chosen, G in residual_jobs
            ]
            residual_results = {}
            done = 0
            futures = [pool.submit(_shot_residual_worker, job) for job in packed]
            for fut in as_completed(futures):
                shot, residual, cluster, skip_reason, source = fut.result()
                residual_results[shot] = (residual, cluster, skip_reason, source)
                done += 1
                _log_pool_progress(log, "波段配准：局部残差", done, len(packed))
        for shot, paths, chosen, G in residual_jobs:
            residual, cluster, skip_reason, source = residual_results[shot]
            source_small_windows[str(shot)] = source or {}
            boxes = unstable_boxes(source, align.size)
            if boxes:
                align.unstable[int(shot)] = boxes
            max_remain = 0.0
            for stats in (source or {}).values():
                if isinstance(stats, dict):
                    max_remain = max(max_remain, float(stats.get("max_confirmed_px") or 0.0))
            residual_reports[str(shot)] = {
                "used": residual is not None,
                "skip_reason": None if residual is not None else (skip_reason or residual_skip_reason(None, None, False)),
                "max_source_confirmed_px": round(max_remain, 3),
            }
            if residual is not None:
                residual_used += 1
                for band in paths:
                    if band == primary:
                        continue
                    band_idx = image_index.get((shot, band))
                    if band_idx is not None:
                        align.residuals[band_idx] = residual
            else:
                residual_skipped += 1
                residual_skips[str(shot)] = skip_reason or residual_skip_reason(None, None, False)
            if cluster:
                cluster_used += 1
                for band, steps in cluster.items():
                    band_idx = image_index.get((shot, band))
                    if band_idx is None:
                        continue
                    chain = []
                    existing = align.residuals.get(band_idx)
                    if isinstance(existing, list):
                        chain.extend(existing)
                    elif existing is not None:
                        chain.append(existing)
                    if isinstance(steps, list):
                        chain.extend(steps)
                    elif steps is not None:
                        chain.append(steps)
                    align.residuals[band_idx] = chain

    summary = {
        "version": CACHE_VERSION,
        "reference": ref,
        "shots": len(usable),
        "choices": dict(choice_counts),
        "median_fallback": align.band_fallback,
        "low_confidence": align.low_confidence,
        "color_borrowed": len(align.borrowed),
        "residual_used": residual_used,
        "residual_skipped": residual_skipped,
        "residual_skips": residual_skips,
        "residual_reports": residual_reports,
        "source_small_windows": source_small_windows,
        "cluster_residual_used": cluster_used,
        "cycle_checked": cycle_checked,
        "cycle_over_2px": cycle_over_2px,
        "cycle_max_px": None if cycle_checked == 0 else round(float(cycle_max), 3),
        "cycle_interior_over_2px": cycle_interior_over_2px,
        "cycle_interior_max_px": None if cycle_checked == 0 else round(float(cycle_interior_max), 3),
        "decisions": align.decisions,
    }
    _write_quality(cache_path, summary)
    log(
        f"波段配准：{len(color_h)}/{len(usable)} 次曝光 {ref} → {primary} 直接对上，"
        f"{len(align.borrowed)} 次借最近曝光；"
        f"直接采用 {choice_counts['direct']} 张，复核后保留 {choice_counts['direct_reviewed']} 张，"
        f"相邻波段桥接 {choice_counts['bridge']} 张，"
        f"{align.band_fallback} 张多光谱用中位关系（低置信）；"
        f"{len(rig)}/{len(ms_bands)} 个波段参与；"
        f"局部残差采用 {residual_used} 次曝光，跳过 {residual_skipped} 次，"
        f"簇残差采用 {cluster_used} 次曝光"
    )
    return align


def align_block(
    block,
    *,
    workers: int = 4,
    cache_path: Path | None = None,
    feature_cache_dir: Path | None = None,
    max_features: int | None = None,
    log=lambda *_: None,
):
    """按测区影像目录组织输入并估计。"""
    primary = block.primary_band() if hasattr(block, "primary_band") else "Color"
    cam = block.cameras.get(primary)
    if cam is None:
        return None
    shots: dict[int, dict[str, str]] = {}
    image_index: dict[tuple[int, str], int] = {}
    for im in block.images:
        shots.setdefault(im.shot_index, {})[im.band] = str(im.path)
        image_index[(im.shot_index, im.band)] = im.index
    return estimate_alignment(
        shots,
        image_index,
        (int(cam.width), int(cam.height)),
        workers=workers,
        cache_path=cache_path,
        feature_cache_dir=feature_cache_dir,
        max_features=max_features,
        log=log,
        primary_band=primary,
    )


def _accumulate_cycle(entry, chosen, ref, size, checked, over, max_gap, interior_over, interior_max):
    """记录 A→B→参考 与 A→参考 的闭环差，不在证据不足时改写已选单应。"""
    from ms_mosaic.band_graph import cycle_gap, cycle_gap_interior

    names = [band for band in chosen if band != ref]
    for i, src in enumerate(names):
        for dst in names[i + 1 :]:
            Hab, n_ab, quality = _lookup_pair(entry, src, dst)
            if Hab is None or n_ab < MIN_BAND_INLIERS or not _geometry_ok(Hab, quality, size):
                continue
            H_src = chosen[src][0]
            H_dst = chosen[dst][0]
            gap = cycle_gap(Hab, H_dst, H_src, size)
            interior = cycle_gap_interior(Hab, H_dst, H_src, size)
            if not np.isfinite(gap):
                continue
            checked += 1
            max_gap = max(max_gap, float(gap))
            if gap > 2.0:
                over += 1
            if np.isfinite(interior):
                interior_max = max(interior_max, float(interior))
                if interior > 2.0:
                    interior_over += 1
    return checked, over, max_gap, interior_over, interior_max


def residual_skip_reason(grid, error: str | None, used: bool) -> str | None:
    if used and grid is not None:
        return None
    if error:
        return f"残差估计失败：{error}"
    return "纹理不足或留出验收未通过，跳过局部残差"


def _window_list(stats: dict) -> list[tuple[int, int]]:
    return sorted({(int(x), int(y)) for x, y, _shift in stats.get("confirmed_centers") or []})


def unstable_boxes(report: dict | None, size: tuple[int, int]) -> list[tuple[int, int, int, int]]:
    """残差之后各波段仍确认不一致的源片范围 (x0, y0, x1, y1)，供正射改用别的曝光。

    行驶车辆在各镜头里的位置本来就不同，任何平滑纠正都对不齐。四周多留一个检查步长，
    盖住车辆在另一个波段里的位置。
    """
    from ms_mosaic.band_refinement import LOCAL_WINDOW_PX, LOCAL_WINDOW_STEP

    w, h = size
    corners = {(x, y) for stats in (report or {}).values() for x, y in stats.get("confirmed_windows") or []}
    pad = LOCAL_WINDOW_STEP
    return [
        (max(x - pad, 0), max(y - pad, 0), min(x + LOCAL_WINDOW_PX + pad, w), min(y + LOCAL_WINDOW_PX + pad, h))
        for x, y in sorted(corners)
    ]


def inspect_source_alignment(images: dict, ref: str, primary: str) -> dict:
    """源片在单应和残差之后的 128 窗口检查。"""
    from ms_mosaic.band_refinement import _gray_image, _pair_window_report

    report = {}
    if ref not in images:
        return report
    ref_img = _gray_image(images[ref])
    size = (ref_img.shape[1], ref_img.shape[0])
    for band, image in images.items():
        if band == ref:
            continue
        target = ref_img
        warped = _gray_image(image)
        if warped.shape != target.shape:
            continue
        stats = _pair_window_report(target, warped, size)
        report[band] = {
            "confirmed_over_2px": int(stats.get("confirmed_over_2px") or 0),
            "unsupported_over_2px": int(stats.get("unsupported_over_2px") or 0),
            "max_confirmed_px": float(stats.get("max_confirmed_px") or 0.0),
            "count": int(stats.get("count") or 0),
            "p95": stats.get("p95"),
            "confirmed_windows": _window_list(stats),
        }
    if primary in images and primary != ref:
        color = _gray_image(images[primary])
        if color.shape == ref_img.shape:
            stats = _pair_window_report(color, ref_img, size)
            report[f"{ref}->{primary}"] = {
                "confirmed_over_2px": int(stats.get("confirmed_over_2px") or 0),
                "unsupported_over_2px": int(stats.get("unsupported_over_2px") or 0),
                "max_confirmed_px": float(stats.get("max_confirmed_px") or 0.0),
                "count": int(stats.get("count") or 0),
                "p95": stats.get("p95"),
                "confirmed_windows": _window_list(stats),
            }
            report[primary] = dict(report[f"{ref}->{primary}"])
    from ms_mosaic.band_registry import wavelength_nm

    spectral = sorted(
        (band for band in images if wavelength_nm(band) is not None),
        key=lambda band: wavelength_nm(band) or 0,
    )
    for left, right in zip(spectral, spectral[1:]):
        if left == ref or right == ref:
            continue
        left_img = _gray_image(images[left])
        right_img = _gray_image(images[right])
        if left_img.shape != right_img.shape:
            continue
        stats = _pair_window_report(left_img, right_img, (left_img.shape[1], left_img.shape[0]))
        report[f"{right}->{left}"] = {
            "confirmed_over_2px": int(stats.get("confirmed_over_2px") or 0),
            "unsupported_over_2px": int(stats.get("unsupported_over_2px") or 0),
            "max_confirmed_px": float(stats.get("max_confirmed_px") or 0.0),
            "count": int(stats.get("count") or 0),
            "p95": stats.get("p95"),
            "confirmed_windows": _window_list(stats),
        }
    return report


def _shot_residual_worker(job):
    shot, paths, chosen, G, ref, primary, size = job
    G = np.asarray(G, float)
    chosen_np = {
        band: (np.asarray(item[0], float), item[1], item[2])
        for band, item in chosen.items()
    }
    from ms_mosaic.band_refinement import keep_residual_without_reopening, stabilize_residual
    from ms_mosaic.rawio import read_native

    residual, skip_reason = _shot_residual(paths, ref, primary, G, size)
    # 后续估计、源片报告和正式重采样必须使用同一张位移场。应变约束若拉开已收回窗口，则保留纠正链。
    if residual is not None and ref in paths and primary in paths:
        color = np.asarray(read_native(Path(paths[primary])))
        if color.ndim == 3:
            color = color[..., 0] * 0.299 + color[..., 1] * 0.587 + color[..., 2] * 0.114
        ref_img = np.asarray(read_native(Path(paths[ref])))
        if ref_img.ndim == 2:
            ref_img = ref_img[None, :, :]
        else:
            ref_img = np.moveaxis(ref_img, -1, 0)
        raw = warp_to_color(ref_img.astype(np.float32), G, size, None)[0]
        residual = keep_residual_without_reopening(color, raw, residual, size, either_direction=True)
    else:
        residual = stabilize_residual(residual, size)
    cluster = _shot_cluster_residual(paths, chosen_np, ref, primary, G, residual, size)
    if cluster:
        kept = {}
        warped = {}
        if ref in paths:
            from ms_mosaic.band_refinement import apply_residual_chain

            def _gray(path: str) -> np.ndarray:
                arr = np.asarray(read_native(Path(path)))
                if arr.ndim == 3:
                    arr = arr[..., 0] * 0.299 + arr[..., 1] * 0.587 + arr[..., 2] * 0.114
                return arr.astype(np.float32)

            try:
                for band, path in paths.items():
                    if band == primary:
                        if band == ref:
                            warped[band] = _gray(path)
                        continue
                    if band not in chosen_np:
                        continue
                    H = G @ chosen_np[band][0]
                    image = warp_to_color(_gray(path)[None, :, :], H / H[2, 2], size, None)[0]
                    if residual is not None:
                        image = apply_residual_chain(image, residual)
                    warped[band] = image
            except (OSError, ValueError, TypeError, KeyError):
                warped = {}
        for band, steps in cluster.items():
            if ref in warped and band in warped:
                kept[band] = keep_residual_without_reopening(
                    warped[ref], warped[band], steps, size, either_direction=True
                )
            else:
                kept[band] = stabilize_residual(steps, size)
        cluster = {band: grid for band, grid in kept.items() if grid is not None} or None
    source = _shot_source_report(paths, chosen_np, ref, primary, G, residual, cluster, size)
    return shot, residual, cluster, skip_reason, source


def _shot_residual(paths: dict, ref: str, primary: str, H: np.ndarray, size: tuple[int, int]):
    """估计参考波段到几何主波段的局部残差。纹理不足时返回 None。"""
    if ref not in paths or primary not in paths or ref == primary:
        return None, residual_skip_reason(None, "缺少参考波段或 Color", False)
    from ms_mosaic.band_refinement import (
        apply_residual,
        apply_residual_chain,
        fit_residual_grid,
        keep_residual_without_reopening,
        refine_color_local_residual,
        refine_residual_grid,
        refine_subpixel_residual,
    )
    from ms_mosaic.rawio import read_native

    grid = None
    src, dst = _match(_features(paths[ref]), _features(paths[primary]))
    if len(src) >= 24:
        # 只用与全局单应一致的匹配估计残差，避免野点把局部纠正拉偏。
        H_fit, n_inl = _fit(src, dst)
        if H_fit is not None and n_inl >= 24:
            grid = fit_residual_grid(src, dst, H, size)
    try:
        color = np.asarray(read_native(Path(paths[primary])))
        if color.ndim == 3:
            color = color[..., 0] * 0.299 + color[..., 1] * 0.587 + color[..., 2] * 0.114
        ref_img = np.asarray(read_native(Path(paths[ref])))
        if ref_img.ndim == 2:
            ref_img = ref_img[None, :, :]
        else:
            ref_img = np.moveaxis(ref_img, -1, 0)
        warped = warp_to_color(ref_img.astype(np.float32), H, size, None)[0]
        if grid is not None:
            warped = apply_residual(warped, grid)
        grid = refine_residual_grid(color, warped, grid, size)
        raw = warp_to_color(ref_img.astype(np.float32), H, size, None)[0]
        grid = refine_color_local_residual(color, raw, grid, size)
        grid = keep_residual_without_reopening(color, raw, grid, size, either_direction=True)
        grid = refine_subpixel_residual(color, raw, grid, size)
        grid = keep_residual_without_reopening(color, raw, grid, size, either_direction=True)
    except (OSError, ValueError, TypeError) as exc:
        return grid, residual_skip_reason(grid, str(exc), grid is not None)
    return grid, residual_skip_reason(grid, None, grid is not None)


def _shot_cluster_residual(paths: dict, chosen: dict, ref: str, primary: str, G: np.ndarray, residual, size: tuple[int, int]):
    """在已完成参考波段到主波段纠正后，估计光谱簇相对参考波段的共同剩余残差。"""
    if ref not in paths:
        return None
    from ms_mosaic.band_refinement import apply_residual_chain, estimate_remaining_correction
    from ms_mosaic.rawio import read_native

    def _gray(path: str) -> np.ndarray:
        arr = np.asarray(read_native(Path(path)))
        if arr.ndim == 3:
            arr = arr[..., 0] * 0.299 + arr[..., 1] * 0.587 + arr[..., 2] * 0.114
        return arr.astype(np.float32)

    try:
        warped = {}
        for band, path in paths.items():
            if band == primary:
                if band == ref:
                    warped[band] = _gray(path)
                continue
            if band not in chosen:
                continue
            H = G @ chosen[band][0]
            image = warp_to_color(_gray(path)[None, :, :], H / H[2, 2], size, None)[0]
            if residual is not None:
                image = apply_residual_chain(image, residual)
            warped[band] = image
        if ref not in warped:
            return None
        corrections = estimate_remaining_correction(warped[ref], warped, ref, size)
        if not corrections:
            return None
        return corrections
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _shot_source_report(paths, chosen, ref, primary, G, residual, cluster, size):
    from ms_mosaic.band_refinement import apply_residual_chain
    from ms_mosaic.rawio import read_native

    def _gray(path: str) -> np.ndarray:
        arr = np.asarray(read_native(Path(path)))
        if arr.ndim == 3:
            arr = arr[..., 0] * 0.299 + arr[..., 1] * 0.587 + arr[..., 2] * 0.114
        return arr.astype(np.float32)

    try:
        images = {}
        if primary in paths:
            images[primary] = _gray(paths[primary])
        for band, path in paths.items():
            if band == primary:
                continue
            if band == ref:
                image = warp_to_color(_gray(path)[None, :, :], G, size, None)[0]
                if residual is not None:
                    image = apply_residual_chain(image, residual)
                images[band] = image
                continue
            if band not in chosen:
                continue
            H = G @ chosen[band][0]
            image = warp_to_color(_gray(path)[None, :, :], H / H[2, 2], size, None)[0]
            steps = []
            if residual is not None:
                steps.append(residual)
            extra = None if not cluster else cluster.get(band)
            if extra is not None:
                steps.append(extra)
            if steps:
                image = apply_residual_chain(image, steps)
            images[band] = image
        return inspect_source_alignment(images, ref, primary)
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def warp_to_color(arr: np.ndarray, H: np.ndarray, size: tuple[int, int], residual=None) -> np.ndarray:
    """(bands, h, w) 原始影像 → Color 像方 float32，像幅外为 nan。

    单应和残差链合成一张取样图后只插值一次。各波段的残差步数不同，逐步插值会让它们糊得不一样。
    """
    import cv2

    from ms_mosaic.band_refinement import _iter_residual_steps, trace_residual

    out = np.empty((arr.shape[0], size[1], size[0]), np.float32)
    border = dict(borderMode=cv2.BORDER_CONSTANT, borderValue=float("nan"))
    if not list(_iter_residual_steps(residual)):
        for b in range(arr.shape[0]):
            out[b] = cv2.warpPerspective(arr[b].astype(np.float32), H, size, flags=cv2.INTER_LINEAR, **border)
        return out
    dx, dy = trace_residual(residual, size)
    grid_x, grid_y = np.meshgrid(np.arange(size[0], dtype=np.float64), np.arange(size[1], dtype=np.float64))
    x, y = grid_x - dx, grid_y - dy
    inv = np.linalg.inv(np.asarray(H, np.float64))
    depth = inv[2, 0] * x + inv[2, 1] * y + inv[2, 2]
    map_x = ((inv[0, 0] * x + inv[0, 1] * y + inv[0, 2]) / depth).astype(np.float32)
    map_y = ((inv[1, 0] * x + inv[1, 1] * y + inv[1, 2]) / depth).astype(np.float32)
    for b in range(arr.shape[0]):
        out[b] = cv2.remap(arr[b].astype(np.float32), map_x, map_y, cv2.INTER_LINEAR, **border)
    return out

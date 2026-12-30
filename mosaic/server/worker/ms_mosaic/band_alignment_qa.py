"""正射成果的多光谱通道对齐检查。

按实际输出波段动态生成比较关系，不依赖固定的 550nm 组合。
没有执行有效比较、可测窗口为 0、或某个目标波段无法连到统一参考时，不能判为通过。
检查只写报告，不修改成果，也不改变任务状态。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np

WINDOW = 384
SMALL_WINDOW = 128
MIN_RESPONSE = 0.25
MIN_MEASURABLE_RATIO = 0.35
# 重叠有效像元过半即可测量。边缘窗口不再因为不足 80% 被直接跳过。
MIN_VALID = 0.5
SATURATED_DN = 65534.0
# 未饱和像元低于 0.40 时，窗口不能再作为对齐证据。
# 桥面近红外实测未饱和约 0.42～0.47，饱和区按邻域结构填回后仍能确认真实错位。
MIN_UNSATURATED = 0.40
MIN_NCC_SCORE = 0.45
REVIEW_SHIFT = 1.0
# Color 与多光谱窗口的相位响应可能低于 0.25，但互相关和特征点仍能给出可靠位移。
LOW_RESPONSE_FLOOR = 0.12
FEATURE_AGREE_PX = 2.0
COLOR_BAND = "Color"
# 映射曝光在本波段无效时允许改用其他有效视角。超过这个比例说明拼接线没有沿用同一来源。
MAX_SOURCE_MISMATCH_RATIO = 0.05

# 多光谱内部验收。这是工程目标，不是已经全部达到的现状。
MS_MEDIAN_PX = 0.3
MS_P95_PX = 0.5
MS_P99_PX = 1.0
# Color 与多光谱联合验收。
COLOR_MEDIAN_PX = 0.5
COLOR_P95_PX = 1.0
COLOR_P99_PX = 1.5
CONFIRMED_FAIL_PX = 2.0

_WAVELENGTH = re.compile(r"^(\d+)nm$")


def wavelength_nm(band: str) -> int | None:
    matched = _WAVELENGTH.match(str(band))
    return int(matched.group(1)) if matched else None


def pick_qa_reference(bands: list[str] | tuple[str, ...]) -> str | None:
    """选择质量检查的统一参考波段。550nm 只是候选，不是必要条件。"""
    ms = [band for band in bands if band != COLOR_BAND]
    if not ms:
        return None
    spectral = [(wavelength_nm(band), band) for band in ms]
    known = [(wl, band) for wl, band in spectral if wl is not None]
    if known:
        return min(known, key=lambda item: (abs(item[0] - 550), item[0], item[1]))[1]
    return sorted(ms)[0]


def plan_comparisons(bands: list[str] | tuple[str, ...]) -> list[tuple[str, str]]:
    """根据实际波段生成比较关系，保证每个多光谱波段都能连到统一参考。"""
    names = [str(band) for band in bands]
    ref = pick_qa_reference(names)
    if ref is None:
        return []
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(band: str, reference: str) -> None:
        if band == reference:
            return
        key = (band, reference)
        reverse = (reference, band)
        if key in seen or reverse in seen:
            return
        seen.add(key)
        pairs.append(key)

    for band in names:
        if band != COLOR_BAND and band != ref:
            add(band, ref)
    spectral = sorted(
        (band for band in names if band != COLOR_BAND and wavelength_nm(band) is not None),
        key=lambda band: wavelength_nm(band) or 0,
    )
    for left, right in zip(spectral, spectral[1:]):
        add(right, left)
    if COLOR_BAND in names:
        add(COLOR_BAND, ref)
    return pairs


def _gradient(image: np.ndarray) -> np.ndarray:
    import cv2

    image = image.astype(np.float32)
    gx = cv2.Sobel(image, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(image, cv2.CV_32F, 0, 1, ksize=3)
    return cv2.magnitude(gx, gy)


def _read_window(dataset, x: int, y: int, size: int) -> np.ndarray:
    from rasterio.windows import Window

    if dataset.count >= 3:
        data = dataset.read([1, 2, 3], window=Window(x, y, size, size)).astype(np.float32)
        image = data[0] * 0.299 + data[1] * 0.587 + data[2] * 0.114
        if dataset.count >= 4:
            alpha = dataset.read(4, window=Window(x, y, size, size))
            image = np.where(alpha > 0, image, 0)
        return image
    image = dataset.read(1, window=Window(x, y, size, size)).astype(np.float32)
    if dataset.nodata is not None:
        image = np.where(image == dataset.nodata, 0, image)
    return image


def _valid_fraction(image: np.ndarray) -> float:
    return float(np.mean(np.isfinite(image) & (image > 0)))


def unsaturated_pair_fraction(a: np.ndarray, b: np.ndarray) -> float:
    left = np.asarray(a, np.float32)
    right = np.asarray(b, np.float32)
    sat = (left >= SATURATED_DN) | (right >= SATURATED_DN)
    keep = np.isfinite(left) & np.isfinite(right) & (left > 0) & (right > 0) & ~sat
    return float(np.mean(keep))


def mask_saturated_pair(a: np.ndarray, b: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """饱和像元不能作为通道对齐证据。

    平坦中值会把相位相关拉向零位移，桥面栏杆上的真实错位因此进不了残差。
    用邻域结构填回饱和区，未饱和像元保持原值。
    """
    import cv2

    left = np.asarray(a, np.float32)
    right = np.asarray(b, np.float32)
    sat = (left >= SATURATED_DN) | (right >= SATURATED_DN)
    if not np.any(sat):
        return left, right
    left = np.array(left, copy=True)
    right = np.array(right, copy=True)
    if bool(np.all(sat)):
        left[sat] = 0.0
        right[sat] = 0.0
        return left, right
    mask = sat.astype(np.uint8) * 255

    def fill(image: np.ndarray) -> np.ndarray:
        scaled = np.clip(np.nan_to_num(image, nan=0.0) / 256.0, 0, 255).astype(np.uint8)
        filled = cv2.inpaint(scaled, mask, 5, cv2.INPAINT_NS).astype(np.float32) * 256.0
        filled[~sat] = image[~sat]
        return filled

    return fill(left), fill(right)


def overlap_valid_fraction(a: np.ndarray, b: np.ndarray) -> float:
    left = np.asarray(a, np.float32)
    right = np.asarray(b, np.float32)
    keep = np.isfinite(left) & np.isfinite(right) & (left > 0) & (right > 0)
    return float(np.mean(keep))


def fill_invalid_pair(a: np.ndarray, b: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """无效像元不能留下对齐假边。用两侧共同有效像元的中值替换。"""
    left = np.array(a, np.float32, copy=True)
    right = np.array(b, np.float32, copy=True)
    keep = np.isfinite(left) & np.isfinite(right) & (left > 0) & (right > 0)
    if not np.any(keep) or bool(np.all(keep)):
        return left, right
    left[~keep] = float(np.median(left[keep]))
    right[~keep] = float(np.median(right[keep]))
    return left, right


def crop_overlap_valid(a: np.ndarray, b: np.ndarray) -> tuple[np.ndarray, np.ndarray] | None:
    """只保留两侧共同有效的外接矩形，避免无效边在零位移上形成假对齐。"""
    left = np.asarray(a, np.float32)
    right = np.asarray(b, np.float32)
    keep = np.isfinite(left) & np.isfinite(right) & (left > 0) & (right > 0)
    rows = np.any(keep, axis=1)
    cols = np.any(keep, axis=0)
    if not np.any(rows) or not np.any(cols):
        return None
    r0, r1 = int(np.argmax(rows)), int(len(rows) - np.argmax(rows[::-1]))
    c0, c1 = int(np.argmax(cols)), int(len(cols) - np.argmax(cols[::-1]))
    if r1 - r0 < 64 or c1 - c0 < 64:
        return None
    return left[r0:r1, c0:c1], right[r0:r1, c0:c1]


def prepare_alignment_pair(a: np.ndarray, b: np.ndarray) -> tuple[np.ndarray, np.ndarray] | None:
    """重叠有效且未饱和像元过半时，返回可用于对齐测量的窗口。"""
    if overlap_valid_fraction(a, b) < MIN_VALID:
        return None
    if unsaturated_pair_fraction(a, b) < MIN_UNSATURATED:
        return None
    cropped = crop_overlap_valid(a, b)
    if cropped is None:
        return None
    left, right = mask_saturated_pair(*cropped)
    left, right = fill_invalid_pair(left, right)
    if not _structure_ok(left) or not _structure_ok(right):
        return None
    return left, right


def _structure_ok(image: np.ndarray) -> bool:
    """过曝或纹理过弱的窗口不能作为错位证据。"""
    valid = image[np.isfinite(image) & (image > 0)]
    if valid.size < 64:
        return False
    hi = float(np.percentile(valid, 99))
    if hi <= 1e-6:
        return False
    saturated = float(np.mean(valid >= 0.98 * hi))
    contrast = float(valid.std()) / hi
    if saturated > 0.55 and contrast < 0.08:
        return False
    return float(image.std()) >= 1e-3


def _phase_shift(a: np.ndarray, b: np.ndarray) -> tuple[float, float, float]:
    import cv2

    ga = _gradient(a)
    gb = _gradient(b)
    ga = ga - ga.mean()
    gb = gb - gb.mean()
    window = cv2.createHanningWindow((ga.shape[1], ga.shape[0]), cv2.CV_32F)
    (dx, dy), response = cv2.phaseCorrelate(ga, gb, window)
    return float(dx), float(dy), float(response)


def _feature_shift(a: np.ndarray, b: np.ndarray) -> tuple[float | None, int]:
    """用独立特征点复核大偏差窗口，避免周期纹理或过曝造成的假峰值。"""
    import cv2

    def _u8(image: np.ndarray) -> np.ndarray:
        valid = image[np.isfinite(image) & (image > 0)]
        if valid.size == 0:
            return np.zeros(image.shape, np.uint8)
        lo, hi = np.percentile(valid, [2, 98])
        scaled = np.clip((image - lo) / max(hi - lo, 1e-6), 0, 1)
        return (scaled * 255).astype(np.uint8)

    orb = cv2.ORB_create(1500)
    ka, da = orb.detectAndCompute(_u8(a), None)
    kb, db = orb.detectAndCompute(_u8(b), None)
    if da is None or db is None or len(ka) < 8 or len(kb) < 8:
        return None, 0
    matches = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True).match(da, db)
    if len(matches) < 8:
        return None, len(matches)
    deltas = []
    for match in matches:
        pa = ka[match.queryIdx].pt
        pb = kb[match.trainIdx].pt
        deltas.append((pa[0] - pb[0], pa[1] - pb[1]))
    arr = np.asarray(deltas, float)
    med = np.median(arr, axis=0)
    return float(np.hypot(med[0], med[1])), int(len(matches))


def _ncc_shift(a: np.ndarray, b: np.ndarray, radius: int = 12) -> tuple[float, float, float, float]:
    """在整数平移范围内寻找梯度归一化互相关峰值，返回位移大小、分数和方向。"""
    import cv2

    ga = _gradient(a)
    gb = _gradient(b)
    h, w = ga.shape
    margin = radius + 8
    if h <= 2 * margin or w <= 2 * margin:
        return 0.0, 0.0, 0.0, 0.0
    template = ga[margin : h - margin, margin : w - margin]
    if float(template.std()) < 1e-6:
        return 0.0, 0.0, 0.0, 0.0
    result = cv2.matchTemplate(gb, template, cv2.TM_CCOEFF_NORMED)
    _, score, _, loc = cv2.minMaxLoc(result)
    dx = float(loc[0] - margin)
    dy = float(loc[1] - margin)
    return float(np.hypot(dx, dy)), float(score), dx, dy


def _signed_peak(a: np.ndarray, b: np.ndarray, dx: float, dy: float) -> tuple[float, float, float]:
    """带符号灰度相关中绝对值最大的峰：返回 (分数, dx, dy)。

    梯度幅值不区分明暗方向。水面植被在可见光偏暗、近红外偏亮时，梯度仍会给出几像素的峰，
    但两者看到的并不是同一条边。带符号相关能把这种反差翻转和真实错位分开。
    """
    import cv2

    def _detail(image: np.ndarray) -> np.ndarray:
        image = np.asarray(image, np.float32)
        valid = np.isfinite(image) & (image > 0)
        fill = float(np.median(image[valid])) if valid.any() else 0.0
        image = np.log1p(np.where(valid, image, fill))
        return image - cv2.GaussianBlur(image, (0, 0), 8)

    margin = int(min(32, np.ceil(max(abs(dx), abs(dy)))) + 8)
    left, right = _detail(a), _detail(b)
    if min(left.shape) <= 2 * margin + 8:
        return 0.0, 0.0, 0.0
    template = left[margin:-margin, margin:-margin]
    if float(template.std()) < 1e-6:
        return 0.0, 0.0, 0.0
    scores = cv2.matchTemplate(right, template, cv2.TM_CCOEFF_NORMED)
    row, col = np.unravel_index(int(np.argmax(np.abs(scores))), scores.shape)
    return float(scores[row, col]), float(col - margin), float(row - margin)


def is_shift_supported(a: np.ndarray, b: np.ndarray, dx: float, dy: float) -> bool:
    """位移能否作为搬动像元的依据：带符号相关必须为正，且峰位与该位移一致。"""
    score, px, py = _signed_peak(a, b, dx, dy)
    return score > 0 and abs(px - dx) <= 1.5 and abs(py - dy) <= 1.5


def _signed_detail(image: np.ndarray) -> np.ndarray:
    import cv2

    image = np.asarray(image, np.float32)
    valid = np.isfinite(image) & (image > 0)
    fill = float(np.median(image[valid])) if valid.any() else 0.0
    image = np.log1p(np.where(valid, image, fill))
    return image - cv2.GaussianBlur(image, (0, 0), 8)


def signed_correlation_at(a: np.ndarray, b: np.ndarray, dx: float, dy: float) -> float | None:
    """带符号相关在指定位移处的分数。"""
    import cv2

    left, right = _signed_detail(a), _signed_detail(b)
    height, width = left.shape
    matrix = np.float32([[1, 0, -float(dx)], [0, 1, -float(dy)]])
    moved = cv2.warpAffine(right, matrix, (width, height), flags=cv2.INTER_LINEAR, borderValue=0)
    mask = cv2.warpAffine(
        np.ones((height, width), np.uint8), matrix, (width, height), flags=cv2.INTER_NEAREST, borderValue=0
    ).astype(bool)
    if int(mask.sum()) < 64:
        return None
    sample_a = left[mask]
    sample_b = moved[mask]
    if float(sample_a.std()) < 1e-6 or float(sample_b.std()) < 1e-6:
        return None
    return float(np.corrcoef(sample_a, sample_b)[0, 1])


def shift_improves_signed_alignment(a: np.ndarray, b: np.ndarray, dx: float, dy: float) -> bool:
    """正向带符号相关时，声称的错位必须比零位移更吻合。反差翻转仍按原确认规则计数。"""
    peak, _px, _py = _signed_peak(a, b, dx, dy)
    if peak <= 0:
        return True
    at_zero = signed_correlation_at(a, b, 0.0, 0.0)
    at_shift = signed_correlation_at(a, b, dx, dy)
    if at_zero is None or at_shift is None:
        return True
    return float(at_shift) > float(at_zero)


def is_confirmed_shift(item: dict) -> bool:
    """相位、互相关和特征点互相支持时，才把大偏差记为确认错位。"""
    shift = float(item.get("phase_shift_px") or 0.0)
    ncc_shift = float(item.get("ncc_shift_px") or 0.0)
    ncc_score = float(item.get("ncc_score") or 0.0)
    dx = float(item.get("phase_dx") or 0.0)
    dy = float(item.get("phase_dy") or 0.0)
    ncc_dx = float(item.get("ncc_dx") or 0.0)
    ncc_dy = float(item.get("ncc_dy") or 0.0)
    feature_shift = item.get("feature_shift_px")
    feature_n = int(item.get("feature_matches") or 0)
    direction_ok = abs(ncc_dx - dx) <= 1.5 and abs(ncc_dy - dy) <= 1.5
    feature_agrees = (
        feature_shift is not None
        and abs(float(feature_shift) - ncc_shift) <= FEATURE_AGREE_PX
    )
    if ncc_shift > CONFIRMED_FAIL_PX:
        # 大偏差必须同时满足特征点超过 2 px，且幅度与互相关一致。
        # 只要求特征点大于 2 px，会把弱纹理上的假峰记成确认错位。
        feature_ok = (
            feature_shift is not None
            and float(feature_shift) > CONFIRMED_FAIL_PX
            and feature_agrees
        )
    else:
        feature_ok = feature_shift is None or float(feature_shift) > REVIEW_SHIFT
    classic = (
        ncc_score >= MIN_NCC_SCORE
        and direction_ok
        and abs(ncc_shift - shift) <= 1.0
        and ncc_shift > REVIEW_SHIFT
        and feature_ok
    )
    if classic:
        return True
    # Color 与多光谱纹理响应可能偏低，但相位、互相关位移和大量特征点仍指向同一错位。
    if (
        ncc_score >= 0.30
        and direction_ok
        and abs(ncc_shift - shift) <= 1.0
        and ncc_shift > CONFIRMED_FAIL_PX
        and feature_shift is not None
        and float(feature_shift) > CONFIRMED_FAIL_PX
        and feature_agrees
        and feature_n >= 40
    ):
        return True
    # 相位响应偏低时，相位位移可能不可靠；只要互相关分数足够，且特征点幅度与互相关一致，仍确认大偏差。
    phase_response = item.get("phase_response")
    if (
        phase_response is not None
        and float(phase_response) < MIN_RESPONSE
        and ncc_score >= MIN_NCC_SCORE
        and ncc_shift > CONFIRMED_FAIL_PX
        and feature_shift is not None
        and float(feature_shift) > CONFIRMED_FAIL_PX
        and feature_agrees
        and feature_n >= 20
    ):
        return True
    return False


def _summary(values: list[float]) -> dict:
    if not values:
        return {"count": 0, "median": None, "p95": None, "p99": None, "max": None, "over_1px": 0, "over_2px": 0}
    arr = np.asarray(values, float)
    return {
        "count": int(arr.size),
        "median": float(np.median(arr)),
        "p95": float(np.percentile(arr, 95)),
        "p99": float(np.percentile(arr, 99)),
        "max": float(arr.max()),
        "over_1px": int((arr > 1.0).sum()),
        "over_2px": int((arr > 2.0).sum()),
    }


def _window_origins(height: int, width: int, size: int, step: int | None = None) -> list[tuple[int, int]]:
    if height < size or width < size:
        return []
    step = max(size // 2, 1) if step is None else max(int(step), 1)
    ys = list(range(0, height - size + 1, step))
    xs = list(range(0, width - size + 1, step))
    if ys[-1] != height - size:
        ys.append(height - size)
    if xs[-1] != width - size:
        xs.append(width - size)
    return [(x, y) for y in ys for x in xs]


def _compare_pair(src, dst, size: int | None = None) -> dict:
    shifts: list[float] = []
    low_response = 0
    insufficient = 0
    anomalies = []
    confirmed = []
    if size is None:
        size = WINDOW if min(dst.height, dst.width) >= WINDOW else min(dst.height, dst.width)
    if size < 64:
        size = min(dst.height, dst.width)
    step = 32 if size == SMALL_WINDOW else None
    for x, y in _window_origins(dst.height, dst.width, size, step):
        a = _read_window(src, x, y, size)
        b = _read_window(dst, x, y, size)
        prepared = prepare_alignment_pair(a, b)
        if prepared is None:
            insufficient += 1
            continue
        a, b = prepared
        dx, dy, response = _phase_shift(a, b)
        shift = float(np.hypot(dx, dy))
        low = response < MIN_RESPONSE
        if low:
            low_response += 1
            if response < LOW_RESPONSE_FLOOR:
                continue
        else:
            shifts.append(shift)
            if shift <= REVIEW_SHIFT:
                continue
        ncc_shift, ncc_score, ncc_dx, ncc_dy = _ncc_shift(a, b, radius=32)
        if low and ncc_score < 0.30:
            continue
        item = {
            "col": x,
            "row": y,
            "phase_shift_px": round(shift, 3),
            "phase_dx": round(dx, 3),
            "phase_dy": round(dy, 3),
            "phase_response": round(response, 3),
            "ncc_shift_px": round(ncc_shift, 3),
            "ncc_dx": round(ncc_dx, 3),
            "ncc_dy": round(ncc_dy, 3),
            "ncc_score": round(ncc_score, 3),
        }
        feature_shift, feature_n = _feature_shift(a, b)
        item["feature_shift_px"] = None if feature_shift is None else round(feature_shift, 3)
        item["feature_matches"] = feature_n
        if is_confirmed_shift(item) and shift_improves_signed_alignment(a, b, ncc_dx, ncc_dy):
            item["confirmed"] = True
            # 只做标注，便于人工区分反差翻转与真实错位；不改变确认数量和结论。
            signed, signed_dx, signed_dy = _signed_peak(a, b, ncc_dx, ncc_dy)
            item["signed_ncc"] = round(signed, 3)
            item["signed_dx"] = signed_dx
            item["signed_dy"] = signed_dy
            confirmed.append(item)
        else:
            item["confirmed"] = False
        anomalies.append(item)
    stats = _summary(shifts)
    stats.update(
        {
            "low_response_windows": low_response,
            "insufficient_coverage_windows": insufficient,
            "review_windows": anomalies,
            "confirmed_over_1px": len(confirmed),
            "confirmed_over_2px": sum(1 for item in confirmed if item["ncc_shift_px"] > CONFIRMED_FAIL_PX),
            "confirmed_contrast_reversed": sum(
                1 for item in confirmed if item["ncc_shift_px"] > CONFIRMED_FAIL_PX and item["signed_ncc"] < 0
            ),
            "window_px": size,
        }
    )
    attempted = int(stats["count"]) + low_response
    stats["measurable_ratio"] = None if attempted <= 0 else float(stats["count"]) / float(attempted)
    return stats


def _band_connected(bands: list[str], comparisons: dict, ref: str | None) -> list[str]:
    if ref is None:
        return [band for band in bands if band != COLOR_BAND]
    linked = {ref}
    changed = True
    while changed:
        changed = False
        for name, stats in comparisons.items():
            if stats.get("count", 0) <= 0:
                continue
            left, _, right = name.partition(" vs ")
            if left in linked and right not in linked:
                linked.add(right)
                changed = True
            elif right in linked and left not in linked:
                linked.add(left)
                changed = True
    missing = []
    for band in bands:
        if band == COLOR_BAND:
            continue
        if band not in linked:
            missing.append(band)
    return missing


def _read_full_gray(dataset) -> np.ndarray:
    if dataset.count >= 3:
        data = dataset.read([1, 2, 3]).astype(np.float32)
        image = data[0] * 0.299 + data[1] * 0.587 + data[2] * 0.114
        if dataset.count >= 4:
            alpha = dataset.read(4)
            image = np.where(alpha > 0, image, 0)
        return image
    image = dataset.read(1).astype(np.float32)
    if dataset.nodata is not None:
        image = np.where(image == dataset.nodata, 0, image)
    return image


def _fringe_stats(src, dst) -> dict:
    """检查通道边缘是否整体错开。同时看中央区和四边条带。"""
    a = _read_full_gray(src)
    b = _read_full_gray(dst)
    h, w = a.shape
    patches = []
    y0, x0 = max(0, h // 2 - 512), max(0, w // 2 - 512)
    patches.append((a[y0 : y0 + min(1024, h), x0 : x0 + min(1024, w)], b[y0 : y0 + min(1024, h), x0 : x0 + min(1024, w)]))
    band = min(128, h, w)
    if band >= 64:
        patches.extend(
            [
                (a[:band, :], b[:band, :]),
                (a[-band:, :], b[-band:, :]),
                (a[:, :band], b[:, :band]),
                (a[:, -band:], b[:, -band:]),
            ]
        )
    best_shift = 0.0
    best_response = 0.0
    for wa, wb in patches:
        if min(wa.shape) < 64:
            continue
        dx, dy, response = _phase_shift(wa, wb)
        shift = float(np.hypot(dx, dy))
        if response >= best_response:
            best_shift = shift
            best_response = float(response)
        elif shift > best_shift and response >= MIN_RESPONSE:
            best_shift = shift
            best_response = float(response)
    return {"edge_shift_px": best_shift, "response": best_response}


def _seam_stats(src, dst) -> dict:
    """沿高梯度接缝附近比较通道差，专门看接缝两侧是否留下彩边。"""
    a = _read_full_gray(src)
    b = _read_full_gray(dst)
    ga = _gradient(a)
    gb = _gradient(b)
    seam = (ga > np.percentile(ga, 90)) | (gb > np.percentile(gb, 90))
    if not seam.any():
        return {"seam_pixels": 0, "median_abs_diff": None}
    diff = np.abs(a - b)
    return {
        "seam_pixels": int(seam.sum()),
        "median_abs_diff": float(np.median(diff[seam])),
    }


def compare_source_maps(reference: np.ndarray, other: np.ndarray) -> dict:
    """比较两幅来源曝光图。只统计两边都有来源的像元。"""
    ref = np.asarray(reference)
    oth = np.asarray(other)
    if ref.shape != oth.shape:
        return {
            "compared_pixels": 0,
            "mismatch_pixels": 0,
            "mismatch_ratio": None,
            "reason": "来源图尺寸不一致",
        }
    both = (ref >= 0) & (oth >= 0)
    compared = int(both.sum())
    mismatch = int((both & (ref != oth)).sum())
    return {
        "compared_pixels": compared,
        "mismatch_pixels": mismatch,
        "mismatch_ratio": None if compared <= 0 else float(mismatch) / float(compared),
        "only_reference_pixels": int(((ref >= 0) & (oth < 0)).sum()),
        "only_other_pixels": int(((ref < 0) & (oth >= 0)).sum()),
    }


def _limits(name: str) -> tuple[float, float, float]:
    if name.startswith(f"{COLOR_BAND} "):
        return COLOR_MEDIAN_PX, COLOR_P95_PX, COLOR_P99_PX
    return MS_MEDIAN_PX, MS_P95_PX, MS_P99_PX


def _write_report(report: dict, output_path: Path | None) -> dict:
    if output_path is None:
        return report
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    return report


def check_channel_alignment(files: dict[str, str | Path], output_path: Path | None = None) -> dict:
    """检查已写出的各波段正射成果。files 为波段名到 GeoTIFF 路径。"""
    import rasterio

    available = {band: Path(path) for band, path in files.items() if Path(path).is_file()}
    report: dict = {
        "window_px": WINDOW,
        "small_window_px": SMALL_WINDOW,
        "min_response": MIN_RESPONSE,
        "min_measurable_ratio": MIN_MEASURABLE_RATIO,
        "max_source_mismatch_ratio": MAX_SOURCE_MISMATCH_RATIO,
        "note": "偏差单位为成果像素。低响应窗口不判为通过。多光谱无显式掩膜时，以非零像元比例作为有效覆盖的筛查依据。",
        "grid": {},
        "comparisons": {},
        "reference": pick_qa_reference(list(available)),
        "planned_comparisons": [f"{a} vs {b}" for a, b in plan_comparisons(list(available))],
        "insufficient_coverage_reported": True,
        "fringe": {},
        "seam": {},
    }
    ms_bands = [band for band in available if band != COLOR_BAND]
    if not available:
        report["status"] = "insufficient_evidence"
        report["reason"] = "没有可检查的成果文件"
        return _write_report(report, output_path)
    if not ms_bands:
        report["status"] = "not_applicable"
        report["reason"] = "没有多光谱通道，不适用通道间配准检查"
        return _write_report(report, output_path)
    if len(ms_bands) == 1 and COLOR_BAND not in available:
        report["status"] = "not_applicable"
        report["reason"] = "只有一个多光谱通道，不适用通道间配准检查"
        return _write_report(report, output_path)

    datasets = {band: rasterio.open(path) for band, path in available.items()}
    try:
        ref_name = report["reference"] or next(iter(available))
        ref = datasets[ref_name]
        grids = {}
        same = True
        for band, ds in datasets.items():
            grids[band] = {
                "width": ds.width,
                "height": ds.height,
                "crs": str(ds.crs),
                "transform": list(ds.transform)[:6],
                "dtype": ds.dtypes[0],
                "count": ds.count,
                "nodata": ds.nodata,
            }
            if (ds.width, ds.height, ds.crs, ds.transform) != (ref.width, ref.height, ref.crs, ref.transform):
                same = False
        report["grid"] = {"consistent": same, "bands": grids}

        report["small_comparisons"] = {}
        for band, reference in plan_comparisons(list(available)):
            if band not in datasets or reference not in datasets:
                continue
            name = f"{band} vs {reference}"
            report["comparisons"][name] = _compare_pair(datasets[band], datasets[reference])
            if min(datasets[band].height, datasets[band].width) >= SMALL_WINDOW:
                report["small_comparisons"][name] = _compare_pair(
                    datasets[band], datasets[reference], SMALL_WINDOW
                )
            report["fringe"][name] = _fringe_stats(datasets[band], datasets[reference])
            report["seam"][name] = _seam_stats(datasets[band], datasets[reference])
    finally:
        for ds in datasets.values():
            ds.close()

    compared = report["comparisons"]
    failed: list[str] = []
    warnings: list[str] = []
    measurable = 0
    for name, stats in compared.items():
        stats["included_in_status"] = True
        measurable += int(stats.get("count") or 0)
        if stats["confirmed_over_2px"] > 0:
            failed.append(name)
            continue
        if stats.get("count", 0) <= 0:
            failed.append(f"{name} 没有可测窗口")
            continue
        median_lim, p95_lim, p99_lim = _limits(name)
        over_target = False
        if stats["median"] is not None and stats["median"] > median_lim:
            over_target = True
        if stats["p95"] is not None and stats["p95"] > p95_lim:
            over_target = True
        if stats["p99"] is not None and stats["p99"] > p99_lim:
            over_target = True
        if over_target:
            # 超过最终工程目标但尚未出现确认的大于 2 像素错位时记为警告，不能判为通过。
            if (stats["p95"] is not None and stats["p95"] > 1.0) or (
                name.startswith(f"{COLOR_BAND} ") and stats["p95"] is not None and stats["p95"] > COLOR_P95_PX
            ):
                failed.append(name)
            else:
                warnings.append(name)
        ratio = stats.get("measurable_ratio")
        if ratio is not None and ratio < MIN_MEASURABLE_RATIO:
            failed.append(f"{name} 可测窗口比例 {ratio:.2f} 低于 {MIN_MEASURABLE_RATIO:.2f}")

    for name, stats in (report.get("small_comparisons") or {}).items():
        if int(stats.get("confirmed_over_2px") or 0) > 0:
            failed.append(f"{name} 小窗口确认超过 2 px")
            continue
        median_lim, p95_lim, p99_lim = _limits(name)
        over_small = False
        if stats.get("median") is not None and stats["median"] > median_lim:
            over_small = True
        if stats.get("p95") is not None and stats["p95"] > p95_lim:
            over_small = True
        if stats.get("p99") is not None and stats["p99"] > p99_lim:
            over_small = True
        if over_small:
            warnings.append(f"{name} 小窗口超过工程门槛")
    for name, stats in (report.get("fringe") or {}).items():
        shift = stats.get("edge_shift_px")
        response = stats.get("response")
        if shift is not None and response is not None and float(shift) > CONFIRMED_FAIL_PX and float(response) >= MIN_RESPONSE:
            failed.append(f"{name} 边缘彩边超过 2 px")

    disconnected = _band_connected(list(available), compared, report["reference"])
    if disconnected:
        failed.append("目标波段缺少可靠验收关系：" + "、".join(disconnected))
    if not report["grid"].get("consistent", False):
        failed.append("格网不一致")
    if not compared:
        report["status"] = "insufficient_evidence"
        report["reason"] = "没有执行任何有效波段比较"
    elif measurable <= 0 and not any(
        int(stats.get("confirmed_over_2px") or 0) > 0 for stats in compared.values()
    ) and not any(
        int(stats.get("confirmed_over_2px") or 0) > 0
        for stats in (report.get("small_comparisons") or {}).values()
    ):
        report["status"] = "insufficient_evidence"
        report["reason"] = "有效检测窗口数量为 0"
    elif failed:
        report["status"] = "failed"
    elif warnings:
        report["status"] = "warning"
    else:
        report["status"] = "passed"
    report["failed_comparisons"] = failed
    report["warning_comparisons"] = warnings
    report["acceptance"] = {
        "multispectral": {
            "median_px": MS_MEDIAN_PX,
            "p95_px": MS_P95_PX,
            "p99_px": MS_P99_PX,
            "confirmed_over_2px": 0,
        },
        "color": {
            "median_px": COLOR_MEDIAN_PX,
            "p95_px": COLOR_P95_PX,
            "p99_px": COLOR_P99_PX,
            "confirmed_over_2px": 0,
        },
        "note": "这是本次建议的工程检查门槛，不改变任务成功状态。没有可靠证据时不能判为通过。",
    }
    return _write_report(report, output_path)

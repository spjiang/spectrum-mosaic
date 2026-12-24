"""动态波段关系图。

根据实际输入选择参考波段、生成候选匹配关系，并检查路径闭环。
波长距离只用于缩小搜索范围，不作为接受或拒绝配准的唯一条件。
"""

from __future__ import annotations

import numpy as np

from ms_mosaic.band_registry import wavelength_nm


def pick_reference(bands: list[str] | tuple[str, ...], *, preferred_nm: float = 550.0) -> str:
    """选择测区统一参考波段。优先选择最接近可见光中段且名称可解析的波段。"""
    names = [str(band) for band in bands]
    if not names:
        raise ValueError("没有可选择的参考波段")
    known = [(wavelength_nm(band), band) for band in names if wavelength_nm(band) is not None]
    if known:
        return min(known, key=lambda item: (abs(item[0] - preferred_nm), item[0], item[1]))[1]
    return sorted(names)[0]


def _spectral_order(bands: list[str]) -> list[str]:
    known = [band for band in bands if wavelength_nm(band) is not None]
    known.sort(key=lambda band: (wavelength_nm(band) or 0.0, band))
    unknown = sorted(band for band in bands if wavelength_nm(band) is None)
    return known + unknown


def candidate_pairs(bands: list[str] | tuple[str, ...], ref: str) -> list[tuple[str, str]]:
    """生成直接到参考波段、相邻波段和隔一个波段的候选关系。"""
    names = [str(band) for band in bands]
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(src: str, dst: str) -> None:
        if src == dst:
            return
        key = (src, dst)
        reverse = (dst, src)
        if key in seen or reverse in seen:
            return
        seen.add(key)
        pairs.append(key)

    for band in names:
        if band != ref:
            add(band, ref)
    order = _spectral_order(names)
    for i, band in enumerate(order):
        for step in (1, 2):
            j = i + step
            if j < len(order):
                add(band, order[j])
    return pairs


def adjacent_anchor(band: str, bands: list[str] | tuple[str, ...], ref: str) -> str | None:
    """返回光谱上最近、且不是自身的可用锚点。"""
    names = [str(item) for item in bands if str(item) != band]
    if not names:
        return None
    target = wavelength_nm(band)
    if target is None:
        return ref if ref in names else names[0]
    known = [(abs((wavelength_nm(item) or 0.0) - target), item) for item in names if wavelength_nm(item) is not None]
    if not known:
        return ref if ref in names else names[0]
    known.sort(key=lambda item: (item[0], item[1]))
    return known[0][1]


def _apply(H: np.ndarray, pt) -> np.ndarray:
    p = np.asarray(H, float) @ np.array([pt[0], pt[1], 1.0])
    if abs(p[2]) < 1e-12:
        return np.array([np.inf, np.inf])
    return p[:2] / p[2]


def _cycle_points(size: tuple[int, int], *, interior: bool) -> list[tuple[float, float]]:
    w, h = size
    if interior:
        xs = (0.25 * w, 0.5 * w, 0.75 * w)
        ys = (0.25 * h, 0.5 * h, 0.75 * h)
        return [(x, y) for y in ys for x in xs]
    return [(0, 0), (w, 0), (0, h), (w, h), (w / 2.0, h / 2.0)]


def _cycle_gap_on(H_ab: np.ndarray, H_bc: np.ndarray, H_ac: np.ndarray, pts: list[tuple[float, float]]) -> float:
    gaps = []
    for pt in pts:
        via = _apply(H_bc, _apply(H_ab, pt))
        direct = _apply(H_ac, pt)
        gaps.append(float(np.linalg.norm(via - direct)))
    return max(gaps) if all(np.isfinite(gaps)) else float("inf")


def cycle_gap(H_ab: np.ndarray, H_bc: np.ndarray, H_ac: np.ndarray, size: tuple[int, int]) -> float:
    """比较 A→B→C 与 A→C 在中心和四角上的最大位置差。"""
    return _cycle_gap_on(H_ab, H_bc, H_ac, _cycle_points(size, interior=False))


def cycle_gap_interior(H_ab: np.ndarray, H_bc: np.ndarray, H_ac: np.ndarray, size: tuple[int, int]) -> float:
    """比较闭环在影像内部规则网格上的最大位置差，避免只看边角外推。"""
    return _cycle_gap_on(H_ab, H_bc, H_ac, _cycle_points(size, interior=True))

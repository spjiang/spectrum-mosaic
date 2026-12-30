"""受约束的局部残差修正。

在全局单应之后，用可靠匹配点估计平滑残差场。位移、梯度和外推都有上限，
纹理不足或留出点没有变好时不修正。
"""

from __future__ import annotations

import numpy as np

# 残差网格按像幅自适应，大约 64 像元一格。固定 8×6 过粗，
# 像方边缘 7～8 像素的局部错位会被平滑掉，还会把邻近区域拉偏。
GRID_CELL_PX = 64
MIN_GRID_COLS = 8
MIN_GRID_ROWS = 6
MIN_POINTS = 24
MAX_SHIFT_PX = 10.0
MAX_CORR_SHIFT_PX = 48.0
MAX_NEIGHBOR_DELTA_PX = 2.5
# 全局单应之后仍超过该距离的匹配视为野点，不参与残差估计。
# 4.5 像素会丢掉边缘真实的 7～8 像素局部错位；上限与位移封顶一致，仍拒绝更大野点。
MAX_INLIER_RESIDUAL_PX = 10.0
# 特征点铺不满的植被区，用局部相关补剩余位移。响应和方向都要过关，避免把光谱差当成错位。
CORR_HALF_PX = 96
MIN_CORR_RESPONSE = 0.20
MIN_CORR_NCC = 0.30
MIN_LARGE_CORR_NCC = 0.45
MIN_LARGE_CORR_RESPONSE = 0.30
MIN_CORR_SHIFT_PX = 1.5
MIN_CORR_CELLS = 6
CORR_NCC_RADIUS = 48
MIN_HOLDOUT = 8
MIN_HOLDOUT_GAIN_PX = 0.15
# 正式残差的局部应变上限（相邻像元位移差，px/px）。同一次曝光的各镜头只差几厘米，
# 单应之后的真实剩余位移是平滑的；更陡的位移场会把影像撕开或把一小块贴到旁边。
MAX_RESIDUAL_STRAIN = 0.08
STABLE_CELL_PX = 16
# 亚像素平滑纠正：窗口、步长、可用相关分数、搜索半径，以及与邻窗的最大分歧。
SUBPIXEL_WINDOW_PX = 128
SUBPIXEL_STEP_PX = 64
SUBPIXEL_MIN_SCORE = 0.6
SUBPIXEL_RADIUS = 6
SUBPIXEL_AGREE_PX = 0.6
# 只处理连续偏移达到该值的区域；更小的差异已在测量噪声内，搬动它会让独立指标变差。
SUBPIXEL_REGION_PX = 0.6
SUBPIXEL_MAX_LOSS_PX = 0.02
SUBPIXEL_MIN_GAIN = 0.15  # 留出窗口的中位数或 P95 至少下降的比例


def fit_residual_grid(
    src: np.ndarray,
    dst: np.ndarray,
    H: np.ndarray,
    size: tuple[int, int],
) -> dict | None:
    """根据 src→dst 的匹配点和全局单应，估计目标像方上的残差网格。"""
    import cv2

    src = np.asarray(src, np.float32).reshape(-1, 2)
    dst = np.asarray(dst, np.float32).reshape(-1, 2)
    if len(src) < MIN_POINTS or len(dst) != len(src):
        return None
    proj = cv2.perspectiveTransform(src.reshape(-1, 1, 2), np.asarray(H, float)).reshape(-1, 2)
    residual = dst - proj
    err = np.linalg.norm(residual, axis=1)
    ok = np.isfinite(residual).all(axis=1) & np.isfinite(proj).all(axis=1) & (err <= MAX_INLIER_RESIDUAL_PX)
    if int(ok.sum()) < MIN_POINTS:
        return None
    src = src[ok]
    dst = dst[ok]
    proj = proj[ok]
    residual = residual[ok]
    hold = np.arange(len(src)) % 5 == 0
    train = ~hold
    if int(train.sum()) < MIN_POINTS or int(hold.sum()) < MIN_HOLDOUT:
        return None
    grid = _fit_grid(proj[train], residual[train], size)
    if grid is None:
        return None
    before = np.linalg.norm(residual[hold], axis=1)
    after = np.linalg.norm(residual[hold] - sample_residual(proj[hold], grid, size), axis=1)
    # 全局中位会被已经对齐的大多数点主导。局部错位必须看尚未对齐的留出点，
    # 否则边缘 7 像素误差会被判定为“没有改进”而整幅放弃纠正。
    if float(np.median(after)) > float(np.median(before)) + 0.05:
        return None
    hard = before > 1.0
    if int(hard.sum()) >= MIN_HOLDOUT:
        if float(np.median(after[hard])) > float(np.median(before[hard])) - MIN_HOLDOUT_GAIN_PX:
            return None
    elif float(np.median(after)) > float(np.median(before)) - MIN_HOLDOUT_GAIN_PX:
        return None
    if float(np.percentile(after, 90)) > float(np.percentile(before, 90)) + 0.2:
        return None
    # 验收通过后用全部可靠点重估，供实际纠正使用。
    return _fit_grid(proj, residual, size)


def sample_residual(points: np.ndarray, grid: dict, size: tuple[int, int]) -> np.ndarray:
    """在目标像方点上取样残差。"""
    pts = np.asarray(points, np.float32).reshape(-1, 2)
    w, h = size
    cols = grid["dx"].shape[1]
    rows = grid["dx"].shape[0]
    # 与 apply_residual 里 cv2.resize 的半像元约定一致，避免留出验收和实际纠正不是同一张场。
    gx = (pts[:, 0] + 0.5) * cols / max(w, 1) - 0.5
    gy = (pts[:, 1] + 0.5) * rows / max(h, 1) - 0.5
    mapped = np.column_stack([gx, gy])
    dx = _sample_grid(grid["dx"], mapped, cols, rows)
    dy = _sample_grid(grid["dy"], mapped, cols, rows)
    return np.column_stack([dx, dy])


def refine_residual_grid(
    reference: np.ndarray,
    warped: np.ndarray,
    grid: dict | None,
    size: tuple[int, int],
) -> dict | None:
    """在已有残差之后，用局部相关补上特征点没有覆盖到的剩余位移。"""
    import cv2

    ref = np.asarray(reference, np.float32)
    src = np.asarray(warped, np.float32)
    if ref.ndim != 2 or src.shape != ref.shape:
        return grid
    rows, cols = _grid_shape(size)
    extra_dx = np.full((rows, cols), np.nan, np.float32)
    extra_dy = np.full((rows, cols), np.nan, np.float32)
    used = 0
    width, height = size
    for row in range(rows):
        for col in range(cols):
            u = int(round((col + 0.5) * width / cols))
            v = int(round((row + 0.5) * height / rows))
            item = _local_shift(
                ref[max(v - CORR_HALF_PX, 0) : min(v + CORR_HALF_PX, height), max(u - CORR_HALF_PX, 0) : min(u + CORR_HALF_PX, width)],
                src[max(v - CORR_HALF_PX, 0) : min(v + CORR_HALF_PX, height), max(u - CORR_HALF_PX, 0) : min(u + CORR_HALF_PX, width)],
            )
            if item is None:
                continue
            extra_dx[row, col] = -item[0]
            extra_dy[row, col] = -item[1]
            used += 1
    extra_dx, extra_dy, used = _drop_isolated_large(extra_dx, extra_dy, used)
    if used < MIN_CORR_CELLS:
        return grid
    extra_dx, extra_dy = _fill_supported(extra_dx, extra_dy)
    extra_dx, extra_dy = _smooth_consistent(extra_dx, extra_dy)
    if grid is None:
        dx = extra_dx
        dy = extra_dy
    else:
        dx = np.nan_to_num(np.asarray(grid["dx"], np.float32), nan=0.0) + cv2.resize(
            extra_dx, (grid["dx"].shape[1], grid["dx"].shape[0]), interpolation=cv2.INTER_LINEAR
        )
        dy = np.nan_to_num(np.asarray(grid["dy"], np.float32), nan=0.0) + cv2.resize(
            extra_dy, (grid["dy"].shape[1], grid["dy"].shape[0]), interpolation=cv2.INTER_LINEAR
        )
    dx, dy = _cap_shift(dx, dy, MAX_CORR_SHIFT_PX)
    refined = {"dx": dx.astype(np.float32), "dy": dy.astype(np.float32), "max_shift": MAX_CORR_SHIFT_PX}
    before = _sample_remaining(ref, src, size)
    # src 已经施加过已有残差。这里只验收新增的 extra；refined 是合成场，不能再叠到已纠正影像上。
    after_img = apply_residual(src, refined if grid is None else {"dx": extra_dx, "dy": extra_dy, "max_shift": MAX_CORR_SHIFT_PX})
    after = _sample_remaining(ref, after_img, size)
    if before and after:
        before_arr = np.asarray(before, float)
        after_arr = np.asarray(after, float)
        if float(np.percentile(after_arr, 90)) > float(np.percentile(before_arr, 90)) + 0.3:
            return grid
        if int((after_arr > 3.0).sum()) > int((before_arr > 3.0).sum()):
            return grid
        if float(np.median(after_arr)) > float(np.median(before_arr)) + 0.25:
            return grid
    return refined


# 多光谱簇相对参考波段的剩余位移通常小于 Color 残差，但仍可能超过工程验收。
CLUSTER_MIN_SHIFT_PX = 0.35
CLUSTER_MAX_SHIFT_PX = 3.0
# 3 px 以上的局部错位，只有相位、互相关方向一致且邻近格子支持时才保留。
LOCAL_MAX_SHIFT_PX = 32.0
LOCAL_NCC_RADIUS = 32
LOCAL_WINDOW_PX = 128
# 源片局部检查和纠正用更密的步长。成果 128 窗口仍按半窗步长验收，
# 但源片窗口和成果窗口落点不同，半窗步长会漏掉成果里已经确认的局部错位。
LOCAL_WINDOW_STEP = 32
CLUSTER_AGREE_PX = 0.55
CLUSTER_MIN_CELLS = 6
CLUSTER_MIN_RESPONSE = 0.20
CLUSTER_MIN_NCC = 0.35
CLUSTER_HALF_PX = 96
# 成簇看正式验收同类的相位 P95。内部相关测量会把已对齐的近红外估高，导致簇长不起来。
CLUSTER_GROW_P95_PX = 0.60
PHASE_WINDOW_PX = 384
PHASE_MIN_RESPONSE = 0.25


def _iter_residual_steps(residual):
    """展开一层或多层残差步骤。Color 局部残差和簇残差都可能再包一层列表。"""
    if residual is None:
        return
    if isinstance(residual, (list, tuple)):
        for item in residual:
            yield from _iter_residual_steps(item)
        return
    yield residual


def apply_residual_chain(arr: np.ndarray, residual) -> np.ndarray:
    """按估计顺序施加一次或多次残差。合成位移场一次重采样不能代替顺序纠正。"""
    if residual is None:
        return arr
    out = arr
    applied = False
    for grid in _iter_residual_steps(residual):
        out = apply_residual(out, grid)
        applied = True
    return out if applied else arr


def compose_residual_chain(steps) -> dict | None:
    """把多步残差合成一张位移场，只用于和分步重采样做对比。"""
    if not steps:
        return None
    if isinstance(steps, dict):
        return steps
    merged = None
    for grid in _iter_residual_steps(steps):
        merged = compose_residual(merged, grid)
    return merged


def trace_residual(residual, size: tuple[int, int]) -> tuple[np.ndarray, np.ndarray]:
    """按施加顺序追踪残差链，返回逐像元总位移：目标像方 p 处的内容取自 p - 位移。"""
    import cv2

    w, h = size
    grid_x, grid_y = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
    total_x = np.zeros((h, w), np.float32)
    total_y = np.zeros((h, w), np.float32)
    for grid in _iter_residual_steps(residual):
        dx = cv2.resize(np.asarray(grid["dx"], np.float32), (w, h), interpolation=cv2.INTER_LINEAR)
        dy = cv2.resize(np.asarray(grid["dy"], np.float32), (w, h), interpolation=cv2.INTER_LINEAR)
        dx, dy = _cap_shift(dx, dy, float(grid.get("max_shift") or MAX_SHIFT_PX))
        map_x, map_y = grid_x - dx, grid_y - dy
        # 后一步在 p 处取样 p-d，再由前面各步决定该处的来源。
        total_x = dx + cv2.remap(total_x, map_x, map_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        total_y = dy + cv2.remap(total_y, map_x, map_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    return total_x, total_y


def stabilize_residual(residual, size: tuple[int, int]) -> dict | None:
    """把残差链精确合成为一张位移场，并限制局部应变。

    合成按施加顺序追踪取样坐标，几何与逐步重采样一致，但正式影像只重采样一次，
    不会因为多步双线性插值变糊。应变超限处向位移较小的一侧收，不带动原本没有位移的区域。
    合成后仍超过 MAX_SHIFT_PX 的位置是行驶车辆一类的运动目标，不按它搬动静止地物。
    """
    import cv2

    steps = list(_iter_residual_steps(residual))
    if not steps:
        return None
    w, h = size
    total_x, total_y = trace_residual(steps, size)
    ramp = max(max(w / np.shape(grid["dx"])[1], h / np.shape(grid["dx"])[0]) for grid in steps)
    total_x, total_y = _drop_moving(total_x, total_y, int(np.ceil(ramp)))
    cols = max(MIN_GRID_COLS, int(round(w / STABLE_CELL_PX)))
    rows = max(MIN_GRID_ROWS, int(round(h / STABLE_CELL_PX)))
    cell = (h / rows, w / cols)
    dx = _limit_strain(cv2.resize(total_x, (cols, rows), interpolation=cv2.INTER_AREA), cell)
    dy = _limit_strain(cv2.resize(total_y, (cols, rows), interpolation=cv2.INTER_AREA), cell)
    peak = float(np.hypot(dx, dy).max())
    if peak < 1e-3:
        return None
    return {"dx": dx, "dy": dy, "max_shift": peak + 1e-3}


def keep_residual_without_reopening(
    reference: np.ndarray,
    image: np.ndarray,
    residual,
    size: tuple[int, int],
    *,
    either_direction: bool = False,
):
    """应变约束后如果确认窗变多，或已经收回的窗口重新超过 2 px，就保留纠正前的残差。"""
    if residual is None:
        return None
    stable = stabilize_residual(residual, size)
    before = apply_residual_chain(np.asarray(image, np.float32), residual)
    after = np.asarray(image, np.float32) if stable is None else apply_residual_chain(np.asarray(image, np.float32), stable)
    report = _pair_window_report if either_direction else _small_window_report
    before_report = report(reference, before, size)
    after_report = report(reference, after, size)
    before_n = int(before_report.get("confirmed_over_2px") or 0)
    after_n = int(after_report.get("confirmed_over_2px") or 0)
    if stable is None or after_n > before_n:
        return residual
    old = {(int(x), int(y)) for x, y, *_ in before_report.get("confirmed_centers") or []}
    for x, y, *_ in after_report.get("confirmed_centers") or []:
        if not any(abs(int(x) - ox) <= LOCAL_WINDOW_STEP and abs(int(y) - oy) <= LOCAL_WINDOW_STEP for ox, oy in old):
            return residual
    before_map = _window_ncc_map(reference, before, size)
    if not _correction_keeps_aligned_windows(
        reference, before, after, size, before_map=before_map, after_centers=after_report.get("confirmed_centers")
    ):
        return residual
    return stable


def _drop_moving(dx: np.ndarray, dy: np.ndarray, ramp: int) -> tuple[np.ndarray, np.ndarray]:
    """去掉运动目标的位移及其插值过渡带，换成最近静止地物的位移。"""
    import cv2

    moving = (np.hypot(dx, dy) > MAX_SHIFT_PX).astype(np.uint8)
    if not moving.any():
        return dx, dy
    side = 2 * ramp + 1
    moving = cv2.dilate(moving, np.ones((side, side), np.uint8))
    still = np.flatnonzero(moving == 0)
    if not still.size:
        return np.zeros_like(dx), np.zeros_like(dy)
    _dist, labels = cv2.distanceTransformWithLabels(moving, cv2.DIST_L2, 5, labelType=cv2.DIST_LABEL_PIXEL)
    source = np.zeros(int(labels.max()) + 1, np.int64)
    source[labels.ravel()[still]] = still
    nearest = source[labels]
    return dx.ravel()[nearest], dy.ravel()[nearest]


def _limit_strain(values: np.ndarray, cell: tuple[float, float]) -> np.ndarray:
    """在不放大任何位移的前提下，把相邻格子的位移差压到应变上限以内。"""

    def _erode(field: np.ndarray) -> np.ndarray:
        out = field.copy()
        for _ in range(sum(field.shape)):
            prev = out.copy()
            for axis, length in enumerate(cell):
                step = MAX_RESIDUAL_STRAIN * length
                for order in (1, -1):
                    view = np.moveaxis(out, axis, 0)[::order]
                    for i in range(1, view.shape[0]):
                        np.minimum(view[i], view[i - 1] + step, out=view[i])
            if np.array_equal(prev, out):
                break
        return out

    values = np.asarray(values, np.float32)
    return _erode(np.maximum(values, 0.0)) - _erode(np.maximum(-values, 0.0))


def compose_residual(base: dict | None, extra: dict | None) -> dict | None:
    """把后一次残差叠加到已有残差上。两次修正作用在同一目标像方。"""
    import cv2

    if extra is None:
        return base
    if base is None:
        return extra
    rows, cols = np.asarray(base["dx"]).shape
    extra_dx = cv2.resize(np.asarray(extra["dx"], np.float32), (cols, rows), interpolation=cv2.INTER_LINEAR)
    extra_dy = cv2.resize(np.asarray(extra["dy"], np.float32), (cols, rows), interpolation=cv2.INTER_LINEAR)
    dx = np.nan_to_num(np.asarray(base["dx"], np.float32), nan=0.0) + extra_dx
    dy = np.nan_to_num(np.asarray(base["dy"], np.float32), nan=0.0) + extra_dy
    max_shift = max(float(base.get("max_shift") or MAX_SHIFT_PX), float(extra.get("max_shift") or CLUSTER_MAX_SHIFT_PX))
    dx, dy = _cap_shift(dx, dy, max_shift)
    return {"dx": dx.astype(np.float32), "dy": dy.astype(np.float32), "max_shift": max_shift}


def estimate_cluster_residual(
    reference: np.ndarray,
    warped_bands: dict[str, np.ndarray],
    ref: str,
    size: tuple[int, int],
) -> tuple[dict | None, list[str]]:
    """估计一组光谱相邻、剩余位移一致的波段相对参考波段的共同残差。

    只修正至少两个波段组成的簇，避免单独拉动一个波段后破坏已经对齐的相邻通道。
    """
    from ms_mosaic.band_registry import wavelength_nm

    ref_img = np.asarray(reference, np.float32)
    if ref_img.ndim != 2:
        return None, []
    names = [band for band in warped_bands if band != ref and wavelength_nm(band) is not None]
    if len(names) < 2:
        return None, []
    ref_wl = wavelength_nm(ref)
    left = sorted(band for band in names if (wavelength_nm(band) or 0) < (ref_wl or 0))
    right = sorted((band for band in names if (wavelength_nm(band) or 0) > (ref_wl or 0)), reverse=True)
    candidates = []
    for side in (left, right):
        group = _grow_cluster(side, warped_bands, size, ref_img, ref)
        if len(group) >= 2:
            candidates.append(group)
    best = None
    best_members: list[str] = []
    best_gain = 0.0
    for group in candidates:
        grid = _cluster_grid(ref_img, [warped_bands[band] for band in group], size)
        if grid is None:
            continue
        if not _cluster_accept(ref_img, warped_bands, ref, group, grid, size):
            continue
        before = _group_remaining_p95(ref_img, warped_bands, group, size)
        after_imgs = {band: apply_residual(warped_bands[band], grid) for band in group}
        after = _group_remaining_p95(ref_img, after_imgs, group, size)
        gain = before - after
        if gain > best_gain:
            best = grid
            best_members = group
            best_gain = gain
    if best is None or best_gain < 0.10:
        return None, []
    return best, best_members


def _grow_cluster(
    bands_far_to_near: list[str],
    warped_bands: dict,
    size: tuple[int, int],
    reference: np.ndarray | None = None,
    ref: str | None = None,
) -> list[str]:
    """从光谱远端向参考波段生长：相邻波段内部已经对齐时，作为同一簇处理。

    已经对齐到参考波段的近邻不再并入远侧簇，避免把已合格通道一起拉动。
    """
    group: list[str] = []
    for band in bands_far_to_near:
        if band not in warped_bands:
            if group:
                break
            continue
        vs_ref = None
        if reference is not None and ref is not None and band != ref:
            vs_ref = _phase_pair_p95(reference, warped_bands[band], size)
        if not group:
            if vs_ref is not None and vs_ref <= 0.50 and not _needs_local_correction(reference, warped_bands[band], size):
                continue
            group = [band]
            continue
        if vs_ref is not None and vs_ref <= 0.50 and not _needs_local_correction(reference, warped_bands[band], size):
            break
        pair = _phase_pair_p95(warped_bands[group[-1]], warped_bands[band], size)
        if pair is None or pair > CLUSTER_GROW_P95_PX:
            break
        group.append(band)
    return group if len(group) >= 2 else []


def _band_remaining(reference: np.ndarray, warped: np.ndarray, size: tuple[int, int]):
    width, height = size
    samples = []
    for v in range(CLUSTER_HALF_PX, height - CLUSTER_HALF_PX, 64):
        for u in range(CLUSTER_HALF_PX, width - CLUSTER_HALF_PX, 64):
            item = _cluster_measure(
                reference[max(v - CLUSTER_HALF_PX, 0) : min(v + CLUSTER_HALF_PX, height), max(u - CLUSTER_HALF_PX, 0) : min(u + CLUSTER_HALF_PX, width)],
                warped[max(v - CLUSTER_HALF_PX, 0) : min(v + CLUSTER_HALF_PX, height), max(u - CLUSTER_HALF_PX, 0) : min(u + CLUSTER_HALF_PX, width)],
            )
            if item is not None:
                samples.append(item)
    if len(samples) < 4:
        return None
    arr = np.asarray(samples, float)
    vec = np.median(arr, axis=0)
    return vec, float(np.hypot(vec[0], vec[1]))


def _cluster_measure(reference: np.ndarray, warped: np.ndarray):
    import cv2

    from ms_mosaic.band_alignment_qa import prepare_alignment_pair

    a = np.nan_to_num(np.asarray(reference, np.float32), nan=0.0)
    b = np.nan_to_num(np.asarray(warped, np.float32), nan=0.0)
    prepared = prepare_alignment_pair(a, b)
    if prepared is None:
        return None
    a, b = prepared
    if a.size < 64 or b.shape != a.shape or float(a.std()) < 1.0 or float(b.std()) < 1.0:
        return None
    ga = cv2.magnitude(cv2.Sobel(a, cv2.CV_32F, 1, 0, ksize=3), cv2.Sobel(a, cv2.CV_32F, 0, 1, ksize=3))
    gb = cv2.magnitude(cv2.Sobel(b, cv2.CV_32F, 1, 0, ksize=3), cv2.Sobel(b, cv2.CV_32F, 0, 1, ksize=3))
    window = cv2.createHanningWindow((ga.shape[1], ga.shape[0]), cv2.CV_32F)
    (dx, dy), response = cv2.phaseCorrelate(ga - float(ga.mean()), gb - float(gb.mean()), window)
    if float(response) < CLUSTER_MIN_RESPONSE:
        return None
    radius = LOCAL_NCC_RADIUS
    margin = radius + 8
    if ga.shape[0] <= 2 * margin or ga.shape[1] <= 2 * margin:
        return None
    template = ga[margin : ga.shape[0] - margin, margin : ga.shape[1] - margin]
    if float(template.std()) < 1e-6:
        return None
    result = cv2.matchTemplate(gb, template, cv2.TM_CCOEFF_NORMED)
    _, score, _, loc = cv2.minMaxLoc(result)
    ndx = float(loc[0] - margin)
    ndy = float(loc[1] - margin)
    if float(score) < CLUSTER_MIN_NCC:
        return None
    if abs(float(dx) - ndx) > 1.5 or abs(float(dy) - ndy) > 1.5:
        return None
    shift = 0.5 * (float(np.hypot(dx, dy)) + float(np.hypot(ndx, ndy)))
    if shift > LOCAL_MAX_SHIFT_PX:
        return None
    if shift > CLUSTER_MAX_SHIFT_PX and float(score) < 0.45:
        return None
    if not _shift_supported(a, b, 0.5 * (float(dx) + ndx), 0.5 * (float(dy) + ndy)):
        return None
    return 0.5 * (float(dx) + ndx), 0.5 * (float(dy) + ndy)


def _shift_supported(reference: np.ndarray, warped: np.ndarray, dx: float, dy: float) -> bool:
    """大于 1 px 的位移要搬动像元，必须排除光谱反差翻转造成的假峰。"""
    from ms_mosaic.band_alignment_qa import (
        FEATURE_AGREE_PX,
        REVIEW_SHIFT,
        _feature_shift,
        _signed_peak,
        is_shift_supported,
    )

    if float(np.hypot(dx, dy)) <= REVIEW_SHIFT or is_shift_supported(reference, warped, dx, dy):
        return True
    # 带符号相关为正说明不是反差翻转。峰位略偏时，只要特征点幅度与互相关一致，仍按真实错位纠正。
    score, _px, _py = _signed_peak(reference, warped, dx, dy)
    if score <= 0:
        return False
    feature_shift, _n = _feature_shift(reference, warped)
    return (
        feature_shift is not None
        and float(feature_shift) > 2.0
        and abs(float(feature_shift) - float(np.hypot(dx, dy))) <= FEATURE_AGREE_PX
    )


def _cluster_local_shift(reference: np.ndarray, warped: np.ndarray):
    item = _cluster_measure(reference, warped)
    if item is None:
        return None
    if float(np.hypot(item[0], item[1])) < CLUSTER_MIN_SHIFT_PX:
        return None
    return item


def _cluster_grid(reference: np.ndarray, members: list[np.ndarray], size: tuple[int, int]) -> dict | None:
    width, height = size
    rows, cols = _grid_shape(size)
    dx = np.full((rows, cols), np.nan, np.float32)
    dy = np.full((rows, cols), np.nan, np.float32)
    used = 0
    for row in range(rows):
        for col in range(cols):
            u = int(round((col + 0.5) * width / cols))
            v = int(round((row + 0.5) * height / rows))
            samples = []
            ref_win = reference[
                max(v - CLUSTER_HALF_PX, 0) : min(v + CLUSTER_HALF_PX, height),
                max(u - CLUSTER_HALF_PX, 0) : min(u + CLUSTER_HALF_PX, width),
            ]
            for image in members:
                src_win = image[
                    max(v - CLUSTER_HALF_PX, 0) : min(v + CLUSTER_HALF_PX, height),
                    max(u - CLUSTER_HALF_PX, 0) : min(u + CLUSTER_HALF_PX, width),
                ]
                item = _cluster_local_shift(ref_win, src_win)
                if item is not None:
                    samples.append(item)
            if len(samples) < 2:
                continue
            arr = np.asarray(samples, float)
            med = np.median(arr, axis=0)
            if float(np.max(np.linalg.norm(arr - med, axis=1))) > CLUSTER_AGREE_PX:
                continue
            dx[row, col] = -float(med[0])
            dy[row, col] = -float(med[1])
            used += 1
    if used < CLUSTER_MIN_CELLS:
        return None
    dx, dy, used = _drop_isolated_over(dx, dy, used, CLUSTER_MAX_SHIFT_PX)
    if used < CLUSTER_MIN_CELLS:
        return None
    dx = np.nan_to_num(dx, nan=0.0)
    dy = np.nan_to_num(dy, nan=0.0)
    dx, dy = _cap_shift(dx, dy, LOCAL_MAX_SHIFT_PX)
    return {"dx": dx.astype(np.float32), "dy": dy.astype(np.float32), "max_shift": LOCAL_MAX_SHIFT_PX}


def _group_remaining_p95(reference, warped_bands, group, size) -> float:
    values = []
    for band in group:
        item = _phase_pair_p95(reference, np.asarray(warped_bands[band], np.float32), size)
        if item is not None:
            values.append(item)
    return float(np.median(values)) if values else 0.0


def _phase_pair_p95(a: np.ndarray, b: np.ndarray, size: tuple[int, int]) -> float | None:
    """用正式验收同一套相位窗口估计一对影像的 P95 偏差。"""
    from ms_mosaic.band_alignment_qa import (
        MIN_RESPONSE,
        WINDOW,
        prepare_alignment_pair,
        _phase_shift,
        _window_origins,
    )

    left = np.nan_to_num(np.asarray(a, np.float32), nan=0.0)
    right = np.nan_to_num(np.asarray(b, np.float32), nan=0.0)
    if left.ndim != 2 or right.shape != left.shape:
        return None
    height, width = left.shape
    win = WINDOW if min(height, width) >= WINDOW else min(height, width)
    if win < 64:
        return None
    values = []
    for x, y in _window_origins(height, width, win):
        wa = left[y : y + win, x : x + win]
        wb = right[y : y + win, x : x + win]
        prepared = prepare_alignment_pair(wa, wb)
        if prepared is None:
            continue
        wa, wb = prepared
        dx, dy, response = _phase_shift(wa, wb)
        if response < MIN_RESPONSE:
            continue
        values.append(float(np.hypot(dx, dy)))
    if len(values) < 3:
        return None
    return float(np.percentile(values, 95))


def _single_band_grid(reference: np.ndarray, image: np.ndarray, size: tuple[int, int]) -> dict | None:
    width, height = size
    rows, cols = _grid_shape(size)
    dx = np.full((rows, cols), np.nan, np.float32)
    dy = np.full((rows, cols), np.nan, np.float32)
    used = 0
    for row in range(rows):
        for col in range(cols):
            u = int(round((col + 0.5) * width / cols))
            v = int(round((row + 0.5) * height / rows))
            item = _cluster_local_shift(
                reference[
                    max(v - CLUSTER_HALF_PX, 0) : min(v + CLUSTER_HALF_PX, height),
                    max(u - CLUSTER_HALF_PX, 0) : min(u + CLUSTER_HALF_PX, width),
                ],
                image[
                    max(v - CLUSTER_HALF_PX, 0) : min(v + CLUSTER_HALF_PX, height),
                    max(u - CLUSTER_HALF_PX, 0) : min(u + CLUSTER_HALF_PX, width),
                ],
            )
            if item is None:
                continue
            dx[row, col] = -float(item[0])
            dy[row, col] = -float(item[1])
            used += 1
    if used < CLUSTER_MIN_CELLS:
        return None
    dx, dy, used = _drop_isolated_over(dx, dy, used, CLUSTER_MAX_SHIFT_PX)
    if used < CLUSTER_MIN_CELLS:
        return None
    dx = np.nan_to_num(dx, nan=0.0)
    dy = np.nan_to_num(dy, nan=0.0)
    dx, dy = _cap_shift(dx, dy, LOCAL_MAX_SHIFT_PX)
    return {"dx": dx.astype(np.float32), "dy": dy.astype(np.float32), "max_shift": LOCAL_MAX_SHIFT_PX}


def _isolated_accept(reference, warped_bands, ref, band, grid, size) -> bool:
    from ms_mosaic.band_registry import wavelength_nm

    corrected = apply_residual(warped_bands[band], grid)
    before = _phase_pair_p95(reference, warped_bands[band], size)
    after = _phase_pair_p95(reference, corrected, size)
    before_small = _small_window_report(reference, warped_bands[band], size)
    after_small = _small_window_report(reference, corrected, size)
    improved = after_small["confirmed_over_2px"] < before_small["confirmed_over_2px"]
    if before is None or after is None or (after > before - 0.05 and not improved):
        return False
    if after_small["confirmed_over_2px"] > before_small["confirmed_over_2px"]:
        return False
    names = [name for name in warped_bands if name != ref and wavelength_nm(name) is not None]
    names.append(ref)
    names = sorted(set(names), key=lambda name: (wavelength_nm(name) or 0, name))
    if band not in names:
        return False
    idx = names.index(band)
    for nb in (names[idx - 1] if idx else None, names[idx + 1] if idx + 1 < len(names) else None):
        if nb is None or nb == ref or nb not in warped_bands:
            continue
        pair_before = _phase_pair_p95(warped_bands[band], warped_bands[nb], size)
        pair_after = _phase_pair_p95(corrected, warped_bands[nb], size)
        if pair_before is None or pair_after is None:
            continue
        # 已经对齐的邻带不能被单波段拉动拆开。簇生长阈值以内都视为同一簇。
        if pair_before <= CLUSTER_GROW_P95_PX:
            return False
        if pair_after > pair_before + 0.10:
            return False
    return True


def _smooth_grid(grid: dict) -> dict:
    import cv2

    return {
        "dx": cv2.GaussianBlur(np.asarray(grid["dx"], np.float32), (0, 0), 1.2),
        "dy": cv2.GaussianBlur(np.asarray(grid["dy"], np.float32), (0, 0), 1.2),
        "max_shift": grid.get("max_shift", CLUSTER_MAX_SHIFT_PX),
    }


def _wavelength_names(images: dict, ref: str) -> list[str]:
    from ms_mosaic.band_registry import wavelength_nm

    names = [band for band in images if wavelength_nm(band) is not None]
    if ref not in names and ref in images:
        names.append(ref)
    return sorted(set(names), key=lambda band: (wavelength_nm(band) or 0, band))


def _aligned_cluster_away(band: str, images: dict, ref: str, size: tuple[int, int]) -> list[str]:
    from ms_mosaic.band_registry import wavelength_nm

    names = _wavelength_names(images, ref)
    if band not in names:
        return [band]
    idx = names.index(band)
    step = 1 if (wavelength_nm(band) or 0) > (wavelength_nm(ref) or 0) else -1
    group = [band]
    prev = band
    j = idx + step
    while 0 <= j < len(names):
        nxt = names[j]
        if nxt == ref or nxt not in images:
            break
        pair = _phase_pair_p95(images[prev], images[nxt], size)
        if pair is None or pair > CLUSTER_GROW_P95_PX:
            break
        group.append(nxt)
        prev = nxt
        j += step
    return group


def _nearest_aligned_anchor(band: str, images: dict, ref: str, size: tuple[int, int]) -> str | None:
    from ms_mosaic.band_registry import wavelength_nm

    names = _wavelength_names(images, ref)
    if band not in names or ref not in images:
        return None
    idx = names.index(band)
    step = -1 if (wavelength_nm(band) or 0) > (wavelength_nm(ref) or 0) else 1
    j = idx + step
    while 0 <= j < len(names):
        cand = names[j]
        if cand in images:
            if cand == ref:
                return cand
            cand_p95 = _phase_pair_p95(images[ref], images[cand], size)
            if cand_p95 is not None and cand_p95 <= 0.50:
                return cand
        j += step
    return None


def _bridge_accept(images, corrected, group, ref, anchor, size) -> bool:
    band = group[0]
    before_pair = _phase_pair_p95(images[anchor], images[band], size)
    after_pair = _phase_pair_p95(images[anchor], corrected[band], size)
    if before_pair is None or after_pair is None or after_pair > before_pair - 0.05:
        return False
    for item in group:
        vs_before = _phase_pair_p95(images[ref], images[item], size)
        vs_after = _phase_pair_p95(images[ref], corrected[item], size)
        if vs_before is not None and vs_after is not None and vs_after > vs_before + 0.08:
            return False
    for left, right in zip(group, group[1:]):
        before = _phase_pair_p95(images[left], images[right], size)
        after = _phase_pair_p95(corrected[left], corrected[right], size)
        if before is not None and after is not None and after > before + 0.08:
            return False
    return True


def _neighbor_bridge_pass(images: dict, ref: str, size: tuple[int, int], store) -> None:
    """用已对齐的光谱近邻做桥，把仍超标的内部对齐簇整簇拉过去。"""
    from ms_mosaic.band_registry import wavelength_nm

    claimed: set[str] = set()
    names = [band for band in images if band != ref and wavelength_nm(band) is not None]
    names = sorted(names, key=lambda band: abs((wavelength_nm(band) or 0) - (wavelength_nm(ref) or 0)))
    for band in names:
        if band in claimed or band not in images:
            continue
        vs_ref = _phase_pair_p95(images[ref], images[band], size)
        anchor = _nearest_aligned_anchor(band, images, ref, size)
        pair = None if anchor is None else _phase_pair_p95(images[anchor], images[band], size)
        if vs_ref is not None and vs_ref <= 0.50 and not _needs_local_correction(images[ref], images[band], size):
            continue
        if vs_ref is None and (pair is None or pair <= 0.50):
            continue
        if anchor is None or anchor == ref or pair is None or pair <= 0.35:
            continue
        group = _aligned_cluster_away(band, images, ref, size)
        if any(item in claimed for item in group):
            continue
        grid = _single_band_grid(images[anchor], images[band], size)
        if grid is None:
            continue
        chosen = None
        for candidate in (grid, _smooth_grid(grid)):
            corrected = {item: apply_residual(images[item], candidate) for item in group}
            if _bridge_accept(images, corrected, group, ref, anchor, size):
                chosen = candidate
                break
        if chosen is None:
            continue
        for item in group:
            store(item, chosen)
            claimed.add(item)


def _refine_near_reference(images: dict, ref: str, size: tuple[int, int], store) -> None:
    """参考波段近邻若仍接近验收上限，继续向参考波段收紧，给远侧簇提供更稳的桥。"""
    from ms_mosaic.band_registry import wavelength_nm

    names = [band for band in images if band != ref and wavelength_nm(band) is not None]
    names = sorted(names, key=lambda band: abs((wavelength_nm(band) or 0) - (wavelength_nm(ref) or 0)))
    names_sorted = _wavelength_names(images, ref)
    for band in names:
        before = _phase_pair_p95(images[ref], images[band], size)
        if before is None or (before <= 0.40 and not _needs_local_correction(images[ref], images[band], size)):
            continue
        idx = names_sorted.index(band)
        grid = _single_band_grid(images[ref], images[band], size)
        if grid is None:
            continue
        corrected = apply_residual(images[band], grid)
        after = _phase_pair_p95(images[ref], corrected, size)
        if after is None or after > before - 0.04:
            continue
        blocked = False
        for nb in (
            names_sorted[idx - 1] if idx else None,
            names_sorted[idx + 1] if idx + 1 < len(names_sorted) else None,
        ):
            if nb is None or nb == ref or nb not in images:
                continue
            pair_before = _phase_pair_p95(images[band], images[nb], size)
            pair_after = _phase_pair_p95(corrected, images[nb], size)
            if pair_before is not None and pair_after is not None and pair_before <= CLUSTER_GROW_P95_PX and pair_after > pair_before + 0.08:
                blocked = True
        if blocked:
            continue
        store(band, grid)


def estimate_remaining_correction(
    reference: np.ndarray,
    warped_bands: dict[str, np.ndarray],
    ref: str,
    size: tuple[int, int],
) -> dict[str, list]:
    """在簇残差之后继续收剩余错位。已对齐的邻对不能被单波段拉动拆开。

    返回每个波段按估计顺序排列的残差步骤。生产重采样必须按这个顺序施加，
    不能把多步位移场加总后只重采样一次。
    """
    from ms_mosaic.band_registry import wavelength_nm

    images = {band: np.asarray(image, np.float32) for band, image in warped_bands.items()}
    corrections: dict[str, list] = {}
    ref_img = np.asarray(reference, np.float32)
    images[ref] = ref_img

    def _store(band: str, grid: dict) -> None:
        corrections.setdefault(band, []).append(grid)
        images[band] = apply_residual(images[band], grid)

    _neighbor_bridge_pass(images, ref, size, _store)

    for _ in range(2):
        grid, members = estimate_cluster_residual(ref_img, images, ref, size)
        if grid is None or len(members) < 2:
            break
        for band in members:
            _store(band, grid)

    _refine_near_reference(images, ref, size, _store)
    _neighbor_bridge_pass(images, ref, size, _store)

    for _ in range(2):
        grid, members = estimate_cluster_residual(ref_img, images, ref, size)
        if grid is None or len(members) < 2:
            break
        for band in members:
            _store(band, grid)

    names = [band for band in images if band != ref and wavelength_nm(band) is not None]
    names = sorted(names, key=lambda band: abs((wavelength_nm(band) or 0) - (wavelength_nm(ref) or 0)))
    for band in names:
        before = _phase_pair_p95(ref_img, images[band], size)
        if before is None or (before <= 0.50 and not _needs_local_correction(ref_img, images[band], size)):
            continue
        grid = _single_band_grid(ref_img, images[band], size)
        if grid is None or not _isolated_accept(ref_img, images, ref, band, grid, size):
            continue
        _store(band, grid)

    _follow_cluster_to_reference(images, ref, size, _store)
    _restore_adjacent_pairs(images, ref, size, _store)
    _follow_cluster_to_reference(images, ref, size, _store)
    _restore_adjacent_pairs(images, ref, size, _store)
    _tighten_over_reference(images, ref, size, _store)
    snapshot_images = {band: np.array(image, copy=True) for band, image in images.items()}
    snapshot_corr = {band: list(steps) for band, steps in corrections.items()}
    for _ in range(3):
        _official_over_reference(images, ref, size, _store)
        _official_restore_adjacent(images, ref, size, _store)
    if not _official_final_ok(snapshot_images, images, ref, size):
        for band, image in snapshot_images.items():
            images[band] = image
        corrections.clear()
        corrections.update(snapshot_corr)
    _local_small_window_pass(images, ref, size, _store)
    _local_adjacent_small_window_pass(images, ref, size, _store)
    return corrections


def _store_group(images, group, grid, store) -> None:
    for band in group:
        store(band, grid)


def _follow_cluster_to_reference(images: dict, ref: str, size: tuple[int, int], store) -> None:
    """近参考波段向参考收紧时，带动内部已经对齐的远侧簇一起移动。"""
    from ms_mosaic.band_registry import wavelength_nm

    names = _wavelength_names(images, ref)
    ordered = sorted((band for band in names if band != ref), key=lambda band: abs((wavelength_nm(band) or 0) - (wavelength_nm(ref) or 0)))
    for band in ordered:
        before = _phase_pair_p95(images[ref], images[band], size)
        if before is None or (before <= 0.40 and not _needs_local_correction(images[ref], images[band], size)):
            continue
        grid = _single_band_grid(images[ref], images[band], size)
        if grid is None:
            continue
        group = [band] + [item for item in _aligned_cluster_away(band, images, ref, size) if item != band]
        chosen = None
        for candidate in (grid, _smooth_grid(grid)):
            corrected = {item: apply_residual(images[item], candidate) for item in group}
            after = _phase_pair_p95(images[ref], corrected[band], size)
            if after is None or after > before - 0.03:
                continue
            blocked = False
            for item in group:
                vs_before = _phase_pair_p95(images[ref], images[item], size)
                vs_after = _phase_pair_p95(images[ref], corrected[item], size)
                if vs_before is not None and vs_after is not None and vs_after > vs_before + 0.05:
                    blocked = True
                    break
            if blocked:
                continue
            for left, right in zip(group, group[1:]):
                pair_before = _phase_pair_p95(images[left], images[right], size)
                pair_after = _phase_pair_p95(corrected[left], corrected[right], size)
                if pair_before is not None and pair_after is not None and pair_after > pair_before + 0.05:
                    blocked = True
                    break
            if blocked:
                continue
            idx = names.index(band)
            step = -1 if (wavelength_nm(band) or 0) > (wavelength_nm(ref) or 0) else 1
            inward = names[idx + step] if 0 <= idx + step < len(names) else None
            if inward and inward != ref and inward in images:
                pair_before = _phase_pair_p95(images[band], images[inward], size)
                pair_after = _phase_pair_p95(corrected[band], images[inward], size)
                if pair_before is not None and pair_after is not None and pair_before <= CLUSTER_GROW_P95_PX and pair_after > pair_before + 0.08:
                    continue
            chosen = candidate
            break
        if chosen is None:
            continue
        _store_group(images, group, chosen, store)


def _restore_adjacent_pairs(images: dict, ref: str, size: tuple[int, int], store) -> None:
    """整簇跟随后，把被拉开的光谱邻对收回来，且不把已合格的参考比较重新拉超。"""
    names = _wavelength_names(images, ref)
    for left, right in zip(names, names[1:]):
        if left == ref or right == ref or left not in images or right not in images:
            continue
        pair = _phase_pair_p95(images[left], images[right], size)
        if pair is None or pair <= 0.50:
            continue
        left_ref = _phase_pair_p95(images[ref], images[left], size)
        right_ref = _phase_pair_p95(images[ref], images[right], size)
        from ms_mosaic.band_registry import wavelength_nm

        if (wavelength_nm(left) or 0) < (wavelength_nm(right) or 0):
            near, far = left, right
            near_ref, far_ref = left_ref, right_ref
        else:
            near, far = right, left
            near_ref, far_ref = right_ref, left_ref
        if near_ref is not None and far_ref is not None and far_ref + 0.02 < near_ref:
            anchor, band = far, near
        else:
            anchor, band = near, far
        group = [band]
        if band == far:
            group = _aligned_cluster_away(band, images, ref, size)
        grid = _single_band_grid(images[anchor], images[band], size)
        if grid is None:
            continue
        chosen = None
        for candidate in (grid, _smooth_grid(grid)):
            corrected = dict(images)
            for item in group:
                corrected[item] = apply_residual(images[item], candidate)
            after = _phase_pair_p95(corrected[left], corrected[right], size)
            pair_ok = after is not None and after <= pair - 0.02
            if not pair_ok:
                continue
            safe = True
            for item in group:
                vs_before = _phase_pair_p95(images[ref], images[item], size)
                vs_after = _phase_pair_p95(images[ref], corrected[item], size)
                if vs_before is None or vs_after is None:
                    continue
                if vs_before <= 0.50 and vs_after > 0.50:
                    safe = False
                if vs_after > vs_before + 0.08:
                    safe = False
            if safe:
                chosen = candidate
                break
        if chosen is None:
            continue
        _store_group(images, group, chosen, store)


def _tighten_over_reference(images: dict, ref: str, size: tuple[int, int], store) -> None:
    """相对参考仍超标时，继续向已对齐近邻收紧，但不把已合格波段重新拉超。"""
    from ms_mosaic.band_registry import wavelength_nm

    names = [band for band in images if band != ref and wavelength_nm(band) is not None]
    names = sorted(names, key=lambda band: abs((wavelength_nm(band) or 0) - (wavelength_nm(ref) or 0)))
    for band in names:
        before = _phase_pair_p95(images[ref], images[band], size)
        if before is None or (before <= 0.50 and not _needs_local_correction(images[ref], images[band], size)):
            continue
        anchor = _nearest_aligned_anchor(band, images, ref, size) or ref
        group = _aligned_cluster_away(band, images, ref, size)
        grid = _single_band_grid(images[anchor], images[band], size)
        if grid is None:
            continue
        chosen = None
        for candidate in (grid, _smooth_grid(grid)):
            corrected = {item: apply_residual(images[item], candidate) for item in group}
            after = _phase_pair_p95(images[ref], corrected[band], size)
            if after is None or after > before - 0.02:
                continue
            safe = True
            for item in group:
                vs_before = _phase_pair_p95(images[ref], images[item], size)
                vs_after = _phase_pair_p95(images[ref], corrected[item], size)
                if vs_before is not None and vs_after is not None and vs_before <= 0.50 and vs_after > 0.50:
                    safe = False
            if safe:
                chosen = candidate
                break
        if chosen is None:
            continue
        _store_group(images, group, chosen, store)


def _official_band_grid(reference: np.ndarray, image: np.ndarray, size: tuple[int, int]) -> dict | None:
    """用正式验收同一套 384 窗口估计平滑残差。96 像素格子会漏掉部分亚像素系统偏差。"""
    from ms_mosaic.band_alignment_qa import (
        MIN_RESPONSE,
        WINDOW,
        prepare_alignment_pair,
        _phase_shift,
        _window_origins,
    )

    width, height = size
    rows, cols = _grid_shape(size)
    dx = np.full((rows, cols), np.nan, np.float32)
    dy = np.full((rows, cols), np.nan, np.float32)
    left = np.nan_to_num(np.asarray(reference, np.float32), nan=0.0)
    right = np.nan_to_num(np.asarray(image, np.float32), nan=0.0)
    if left.ndim != 2 or right.shape != left.shape:
        return None
    win = WINDOW if min(height, width) >= WINDOW else min(height, width)
    if win < 64:
        return None
    samples = [[[] for _ in range(cols)] for _ in range(rows)]
    used = 0
    for x, y in _window_origins(height, width, win):
        wa = left[y : y + win, x : x + win]
        wb = right[y : y + win, x : x + win]
        prepared = prepare_alignment_pair(wa, wb)
        if prepared is None:
            continue
        wa, wb = prepared
        sx, sy, response = _phase_shift(wa, wb)
        if response < MIN_RESPONSE:
            continue
        mag = float(np.hypot(sx, sy))
        if mag < 0.20 or mag > LOCAL_MAX_SHIFT_PX:
            continue
        col = min(cols - 1, max(0, int((x + win / 2.0) / max(width, 1) * cols)))
        row = min(rows - 1, max(0, int((y + win / 2.0) / max(height, 1) * rows)))
        samples[row][col].append((sx, sy))
    for row in range(rows):
        for col in range(cols):
            items = samples[row][col]
            if not items:
                continue
            med = np.median(np.asarray(items, float), axis=0)
            dx[row, col] = -float(med[0])
            dy[row, col] = -float(med[1])
            used += 1
    if used < CLUSTER_MIN_CELLS:
        return None
    dx = _fill_nearby(dx)
    dy = _fill_nearby(dy)
    dx, dy = _cap_shift(dx, dy, LOCAL_MAX_SHIFT_PX)
    dx, dy = _limit_gradient(dx, dy)
    dx, dy = _cap_shift(dx, dy, LOCAL_MAX_SHIFT_PX)
    return {"dx": dx.astype(np.float32), "dy": dy.astype(np.float32), "max_shift": LOCAL_MAX_SHIFT_PX}


def _official_move_ok(images, corrected, group, ref, anchor, size, keep_passers=True) -> bool:
    band = group[0]
    before = _phase_pair_p95(images[anchor], images[band], size)
    after = _phase_pair_p95(corrected[anchor], corrected[band], size)
    if before is None or after is None or after > before - 0.03:
        return False
    for item in group:
        vs_before = _phase_pair_p95(images[ref], images[item], size)
        vs_after = _phase_pair_p95(images[ref], corrected[item], size)
        if vs_before is None or vs_after is None:
            continue
        if keep_passers and vs_before <= 0.50 and vs_after > 0.50:
            return False
        if vs_after > vs_before + 0.08:
            return False
    for left, right in zip(group, group[1:]):
        pair_before = _phase_pair_p95(images[left], images[right], size)
        pair_after = _phase_pair_p95(corrected[left], corrected[right], size)
        if pair_before is None or pair_after is None:
            continue
        if pair_after > 0.50 and pair_after > pair_before:
            return False
    return True


def _official_try_move(images, ref, anchor, band, size, store, keep_passers=True) -> bool:
    grid = _official_band_grid(images[anchor], images[band], size)
    if grid is None:
        return False
    groups = []
    cluster = _aligned_cluster_away(band, images, ref, size)
    if cluster:
        groups.append(cluster)
    if [band] not in groups:
        groups.append([band])
    for group in groups:
        for candidate in (grid, _smooth_grid(grid)):
            corrected = dict(images)
            for item in group:
                corrected[item] = apply_residual(images[item], candidate)
            if _official_move_ok(images, corrected, group, ref, anchor, size, keep_passers=keep_passers):
                _store_group(images, group, candidate, store)
                return True
    return False


def _official_over_reference(images: dict, ref: str, size: tuple[int, int], store) -> None:
    """96 像素格子之后仍超过参考验收的波段，改用正式 384 窗口继续收。"""
    from ms_mosaic.band_registry import wavelength_nm

    names = [band for band in images if band != ref and wavelength_nm(band) is not None]
    names = sorted(names, key=lambda band: abs((wavelength_nm(band) or 0) - (wavelength_nm(ref) or 0)))
    for band in names:
        before = _phase_pair_p95(images[ref], images[band], size)
        if before is None or (before <= 0.50 and not _needs_local_correction(images[ref], images[band], size)):
            continue
        _official_try_move(images, ref, ref, band, size, store)


def _official_pairs(images: dict, ref: str) -> list[tuple[str, str]]:
    names = _wavelength_names(images, ref)
    pairs = [(band, ref) for band in names if band != ref and band in images]
    pairs.extend((right, left) for left, right in zip(names, names[1:]) if left in images and right in images)
    return pairs


def _official_final_ok(before: dict, after: dict, ref: str, size: tuple[int, int]) -> bool:
    """正式窗口纠正结束后，已合格比较不能被重新拉超，超标比较也不能变得更差。"""
    for left, right in _official_pairs(after, ref):
        prev = _phase_pair_p95(before[left], before[right], size)
        now = _phase_pair_p95(after[left], after[right], size)
        if prev is None or now is None:
            continue
        if now > 0.50 and now > prev:
            return False
        if prev <= 0.50 and now > 0.50:
            return False
        before_small = _small_window_report(before[left], before[right], size)
        after_small = _small_window_report(after[left], after[right], size)
        if after_small["confirmed_over_2px"] > before_small["confirmed_over_2px"]:
            return False
    return True


def _official_restore_adjacent(images: dict, ref: str, size: tuple[int, int], store) -> None:
    """正式窗口纠正后，把仍超标的光谱邻对收回来。"""
    from ms_mosaic.band_registry import wavelength_nm

    names = _wavelength_names(images, ref)
    for left, right in zip(names, names[1:]):
        if left == ref or right == ref or left not in images or right not in images:
            continue
        pair = _phase_pair_p95(images[left], images[right], size)
        if pair is None or pair <= 0.50:
            continue
        left_ref = _phase_pair_p95(images[ref], images[left], size)
        right_ref = _phase_pair_p95(images[ref], images[right], size)
        if (wavelength_nm(left) or 0) < (wavelength_nm(right) or 0):
            near, far = left, right
            near_ref, far_ref = left_ref, right_ref
        else:
            near, far = right, left
            near_ref, far_ref = right_ref, left_ref
        if near_ref is not None and far_ref is not None and far_ref + 0.02 < near_ref:
            anchor, band = far, near
        else:
            anchor, band = near, far
        _official_try_move(images, ref, anchor, band, size, store, keep_passers=False)


def _pair_p95(a: np.ndarray, b: np.ndarray, size: tuple[int, int]) -> float | None:
    width, height = size
    values = []
    for v in range(CLUSTER_HALF_PX, height - CLUSTER_HALF_PX, 96):
        for u in range(CLUSTER_HALF_PX, width - CLUSTER_HALF_PX, 96):
            item = _cluster_measure(
                a[max(v - 128, 0) : min(v + 128, height), max(u - 128, 0) : min(u + 128, width)],
                b[max(v - 128, 0) : min(v + 128, height), max(u - 128, 0) : min(u + 128, width)],
            )
            if item is not None:
                values.append(float(np.hypot(item[0], item[1])))
    if len(values) < 3:
        return None
    return float(np.percentile(values, 95))


def _cluster_accept(reference, warped_bands, ref, group, grid, size) -> bool:
    from ms_mosaic.band_registry import wavelength_nm

    corrected = {band: apply_residual(warped_bands[band], grid) for band in group}
    for band in group:
        before = _phase_pair_p95(reference, warped_bands[band], size)
        after = _phase_pair_p95(reference, corrected[band], size)
        if before is not None and after is not None and after > before + 0.08:
            return False
    for left, right in zip(group, group[1:]):
        before = _phase_pair_p95(warped_bands[left], warped_bands[right], size)
        after = _phase_pair_p95(corrected[left], corrected[right], size)
        if before is not None and after is not None and after > before + 0.05:
            return False
    names = [band for band in warped_bands if band != ref and wavelength_nm(band) is not None]
    names.append(ref)
    names = sorted(set(names), key=lambda band: (wavelength_nm(band) or 0, band))
    group_set = set(group)
    for band in group:
        idx = names.index(band)
        for nb in (names[idx - 1] if idx else None, names[idx + 1] if idx + 1 < len(names) else None):
            if nb is None or nb in group_set or nb not in warped_bands:
                continue
            before = _phase_pair_p95(warped_bands[band], warped_bands[nb], size)
            after = _phase_pair_p95(corrected[band], warped_bands[nb], size)
            if before is not None and after is not None and after > before + 0.05:
                return False
    return True


def apply_residual(arr: np.ndarray, grid: dict | None) -> np.ndarray:
    """把已变换到目标像方的影像按残差场重采样。"""
    import cv2

    if grid is None:
        return arr
    data = np.asarray(arr)
    squeezed = False
    if data.ndim == 2:
        data = data[None, :, :]
        squeezed = True
    _, h, w = data.shape
    grid_x, grid_y = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
    dx = cv2.resize(np.asarray(grid["dx"], np.float32), (w, h), interpolation=cv2.INTER_LINEAR)
    dy = cv2.resize(np.asarray(grid["dy"], np.float32), (w, h), interpolation=cv2.INTER_LINEAR)
    dx, dy = _cap_shift(dx, dy, float(grid.get("max_shift") or MAX_SHIFT_PX))
    # 残差 = 目标点 - 全局单应投影点。目标像方内容目前落在 目标点-残差，取样时减回去。
    map_x = grid_x - dx
    map_y = grid_y - dy
    out = np.empty_like(data, dtype=np.float32)
    for i in range(data.shape[0]):
        out[i] = cv2.remap(
            data[i].astype(np.float32),
            map_x,
            map_y,
            interpolation=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=float("nan"),
        )
    return out[0] if squeezed else out


def _grid_shape(size: tuple[int, int]) -> tuple[int, int]:
    w, h = size
    cols = max(MIN_GRID_COLS, int(round(w / float(GRID_CELL_PX))))
    rows = max(MIN_GRID_ROWS, int(round(h / float(GRID_CELL_PX))))
    return rows, cols


def _fit_grid(proj: np.ndarray, residual: np.ndarray, size: tuple[int, int]) -> dict | None:
    w, h = size
    rows_n, cols_n = _grid_shape(size)
    dx = np.full((rows_n, cols_n), np.nan, np.float32)
    dy = np.full((rows_n, cols_n), np.nan, np.float32)
    xs = np.clip((proj[:, 0] / max(w, 1) * cols_n).astype(int), 0, cols_n - 1)
    ys = np.clip((proj[:, 1] / max(h, 1) * rows_n).astype(int), 0, rows_n - 1)
    for row in range(rows_n):
        for col in range(cols_n):
            sel = (xs == col) & (ys == row)
            if int(sel.sum()) < 2:
                continue
            dx[row, col] = float(np.median(residual[sel, 0]))
            dy[row, col] = float(np.median(residual[sel, 1]))
    if int(np.isfinite(dx).sum()) < 6:
        return None
    dx = _fill_nearby(dx)
    dy = _fill_nearby(dy)
    dx, dy = _cap_shift(dx, dy, MAX_SHIFT_PX)
    dx, dy = _limit_gradient(dx, dy)
    dx, dy = _cap_shift(dx, dy, MAX_SHIFT_PX)
    return {"dx": dx.astype(np.float32), "dy": dy.astype(np.float32), "max_shift": MAX_SHIFT_PX}


def _fill_nearby(values: np.ndarray) -> np.ndarray:
    """只向相邻网格补值，远处没有控制点的格子保持 0，避免无约束外推。"""
    from scipy.ndimage import gaussian_filter

    filled = np.array(values, np.float32)
    missing = ~np.isfinite(filled)
    if missing.any() and (~missing).any():
        next_vals = filled.copy()
        rows, cols = filled.shape
        for row in range(rows):
            for col in range(cols):
                if np.isfinite(filled[row, col]):
                    continue
                samples = []
                for dr in (-1, 0, 1):
                    for dc in (-1, 0, 1):
                        rr, cc = row + dr, col + dc
                        if 0 <= rr < rows and 0 <= cc < cols and np.isfinite(filled[rr, cc]):
                            samples.append(filled[rr, cc])
                if samples:
                    next_vals[row, col] = float(np.median(samples))
        filled = next_vals
    filled[~np.isfinite(filled)] = 0.0
    return gaussian_filter(filled, 0.8, mode="nearest")


def _cap_shift(dx: np.ndarray, dy: np.ndarray, max_shift: float) -> tuple[np.ndarray, np.ndarray]:
    mag = np.hypot(dx, dy)
    scale = np.maximum(mag / max(max_shift, 1e-6), 1.0)
    return dx / scale, dy / scale


def _limit_gradient(dx: np.ndarray, dy: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    out_x = dx.copy()
    out_y = dy.copy()
    for row in range(dx.shape[0]):
        for col in range(dx.shape[1]):
            neighbors = []
            if col:
                neighbors.append((out_x[row, col - 1], out_y[row, col - 1]))
            if row:
                neighbors.append((out_x[row - 1, col], out_y[row - 1, col]))
            if not neighbors:
                continue
            mx = float(np.mean([item[0] for item in neighbors]))
            my = float(np.mean([item[1] for item in neighbors]))
            delta = float(np.hypot(out_x[row, col] - mx, out_y[row, col] - my))
            if delta > MAX_NEIGHBOR_DELTA_PX:
                scale = MAX_NEIGHBOR_DELTA_PX / delta
                out_x[row, col] = mx + (out_x[row, col] - mx) * scale
                out_y[row, col] = my + (out_y[row, col] - my) * scale
    return out_x, out_y


def _measure_shift(reference: np.ndarray, warped: np.ndarray) -> tuple[float, float] | None:
    """返回 warped 相对 reference 的局部平移。方向不一致或响应不足时放弃。"""
    import cv2

    a = np.nan_to_num(np.asarray(reference, np.float32), nan=0.0)
    b = np.nan_to_num(np.asarray(warped, np.float32), nan=0.0)
    if a.size < 64 or b.shape != a.shape or float(a.std()) < 1.0 or float(b.std()) < 1.0:
        return None
    ga = cv2.magnitude(cv2.Sobel(a, cv2.CV_32F, 1, 0, ksize=3), cv2.Sobel(a, cv2.CV_32F, 0, 1, ksize=3))
    gb = cv2.magnitude(cv2.Sobel(b, cv2.CV_32F, 1, 0, ksize=3), cv2.Sobel(b, cv2.CV_32F, 0, 1, ksize=3))
    window = cv2.createHanningWindow((ga.shape[1], ga.shape[0]), cv2.CV_32F)
    (dx, dy), response = cv2.phaseCorrelate(ga - float(ga.mean()), gb - float(gb.mean()), window)
    if float(response) < MIN_CORR_RESPONSE:
        return None
    margin = CORR_NCC_RADIUS + 8
    if ga.shape[0] <= 2 * margin or ga.shape[1] <= 2 * margin:
        return None
    template = ga[margin : ga.shape[0] - margin, margin : ga.shape[1] - margin]
    if float(template.std()) < 1e-6:
        return None
    result = cv2.matchTemplate(gb, template, cv2.TM_CCOEFF_NORMED)
    _, score, _, loc = cv2.minMaxLoc(result)
    ndx = float(loc[0] - margin)
    ndy = float(loc[1] - margin)
    if float(score) < MIN_CORR_NCC:
        return None
    if abs(float(dx) - ndx) > 1.5 or abs(float(dy) - ndy) > 1.5:
        return None
    shift = 0.5 * (float(np.hypot(dx, dy)) + float(np.hypot(ndx, ndy)))
    if shift > MAX_CORR_SHIFT_PX:
        return None
    if shift > MAX_SHIFT_PX and (float(score) < MIN_LARGE_CORR_NCC or float(response) < MIN_LARGE_CORR_RESPONSE):
        return None
    if not _shift_supported(a, b, 0.5 * (float(dx) + ndx), 0.5 * (float(dy) + ndy)):
        return None
    return 0.5 * (float(dx) + ndx), 0.5 * (float(dy) + ndy)


def _local_shift(reference: np.ndarray, warped: np.ndarray) -> tuple[float, float] | None:
    item = _measure_shift(reference, warped)
    if item is None:
        return None
    if float(np.hypot(item[0], item[1])) < MIN_CORR_SHIFT_PX:
        return None
    return item


def _sample_remaining(reference: np.ndarray, warped: np.ndarray, size: tuple[int, int]) -> list[float]:
    width, height = size
    values = []
    for v in range(96, height - 96, 64):
        for u in range(96, width - 96, 64):
            item = _measure_shift(
                reference[max(v - 128, 0) : min(v + 128, height), max(u - 128, 0) : min(u + 128, width)],
                warped[max(v - 128, 0) : min(v + 128, height), max(u - 128, 0) : min(u + 128, width)],
            )
            if item is not None:
                values.append(float(np.hypot(item[0], item[1])))
    return values


def _smooth_consistent(dx: np.ndarray, dy: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """按邻域中位平滑残差。成片一致的大位移保持不变，避免扫描顺序把整块压小。"""
    out_x = np.asarray(dx, np.float32).copy()
    out_y = np.asarray(dy, np.float32).copy()
    rows, cols = out_x.shape
    for _ in range(2):
        next_x = out_x.copy()
        next_y = out_y.copy()
        for row in range(rows):
            for col in range(cols):
                samples_x = [float(out_x[row, col])]
                samples_y = [float(out_y[row, col])]
                current = float(np.hypot(out_x[row, col], out_y[row, col]))
                for rr, cc in ((row - 1, col), (row + 1, col), (row, col - 1), (row, col + 1)):
                    if 0 <= rr < rows and 0 <= cc < cols:
                        # 已对齐的近零邻居不能把成片大位移拉回去。
                        if current >= MIN_CORR_SHIFT_PX and float(np.hypot(out_x[rr, cc], out_y[rr, cc])) < MIN_CORR_SHIFT_PX:
                            continue
                        samples_x.append(float(out_x[rr, cc]))
                        samples_y.append(float(out_y[rr, cc]))
                mx = float(np.median(samples_x))
                my = float(np.median(samples_y))
                delta = float(np.hypot(out_x[row, col] - mx, out_y[row, col] - my))
                if delta > MAX_NEIGHBOR_DELTA_PX:
                    scale = MAX_NEIGHBOR_DELTA_PX / delta
                    next_x[row, col] = mx + (out_x[row, col] - mx) * scale
                    next_y[row, col] = my + (out_y[row, col] - my) * scale
        out_x, out_y = next_x, next_y
    return out_x, out_y


def _fill_supported(dx: np.ndarray, dy: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """只把与邻近可靠格子一致的空洞补上，远处保持 0。"""
    out_x = np.nan_to_num(dx, nan=0.0)
    out_y = np.nan_to_num(dy, nan=0.0)
    rows, cols = dx.shape
    for row in range(rows):
        for col in range(cols):
            if np.isfinite(dx[row, col]):
                continue
            samples = []
            for rr in range(max(row - 1, 0), min(row + 2, rows)):
                for cc in range(max(col - 1, 0), min(col + 2, cols)):
                    if np.isfinite(dx[rr, cc]):
                        samples.append((float(dx[rr, cc]), float(dy[rr, cc])))
            if len(samples) < 2:
                continue
            mx = float(np.median([item[0] for item in samples]))
            my = float(np.median([item[1] for item in samples]))
            if float(np.hypot(mx, my)) < MIN_CORR_SHIFT_PX:
                continue
            if max(float(np.hypot(item[0] - mx, item[1] - my)) for item in samples) > 3.0:
                continue
            out_x[row, col] = mx
            out_y[row, col] = my
    return out_x, out_y


def _drop_isolated_large(dx: np.ndarray, dy: np.ndarray, used: int) -> tuple[np.ndarray, np.ndarray, int]:
    """大于常规上限的位移必须有邻近格子支持，避免单窗假峰拉动局部。"""
    keep_dx = dx.copy()
    keep_dy = dy.copy()
    rows, cols = dx.shape
    for row in range(rows):
        for col in range(cols):
            if not np.isfinite(dx[row, col]):
                continue
            shift = float(np.hypot(dx[row, col], dy[row, col]))
            if shift <= MAX_SHIFT_PX:
                continue
            supported = False
            for rr in range(max(row - 1, 0), min(row + 2, rows)):
                for cc in range(max(col - 1, 0), min(col + 2, cols)):
                    if rr == row and cc == col:
                        continue
                    if not np.isfinite(dx[rr, cc]):
                        continue
                    if float(np.hypot(dx[rr, cc] - dx[row, col], dy[rr, cc] - dy[row, col])) <= 3.0:
                        supported = True
                        break
                if supported:
                    break
            if not supported:
                keep_dx[row, col] = np.nan
                keep_dy[row, col] = np.nan
                used -= 1
    return keep_dx, keep_dy, used


def _drop_isolated_over(dx: np.ndarray, dy: np.ndarray, used: int, limit: float) -> tuple[np.ndarray, np.ndarray, int]:
    """超过常规上限的格子必须有邻近支持，避免单窗假峰。"""
    keep_dx = dx.copy()
    keep_dy = dy.copy()
    rows, cols = dx.shape
    for row in range(rows):
        for col in range(cols):
            if not np.isfinite(dx[row, col]):
                continue
            shift = float(np.hypot(dx[row, col], dy[row, col]))
            if shift <= limit:
                continue
            supported = False
            for rr in range(max(row - 1, 0), min(row + 2, rows)):
                for cc in range(max(col - 1, 0), min(col + 2, cols)):
                    if rr == row and cc == col:
                        continue
                    if not np.isfinite(dx[rr, cc]):
                        continue
                    if float(np.hypot(dx[rr, cc] - dx[row, col], dy[rr, cc] - dy[row, col])) <= 3.0:
                        supported = True
                        break
                if supported:
                    break
            if not supported:
                keep_dx[row, col] = np.nan
                keep_dy[row, col] = np.nan
                used -= 1
    return keep_dx, keep_dy, used


def _gray_image(image: np.ndarray) -> np.ndarray:
    arr = np.asarray(image, np.float32)
    if arr.ndim == 3:
        if arr.shape[0] in (3, 4) and arr.shape[-1] not in (3, 4):
            arr = arr[0] * 0.299 + arr[1] * 0.587 + arr[2] * 0.114
        else:
            arr = arr[..., 0] * 0.299 + arr[..., 1] * 0.587 + arr[..., 2] * 0.114
    return arr


def _small_window_report(reference: np.ndarray, warped: np.ndarray, size: tuple[int, int]) -> dict:
    """用与成果 QA 相同的 128 窗口检查局部确认错位。"""
    from ms_mosaic.band_alignment_qa import (
        LOW_RESPONSE_FLOOR,
        MIN_RESPONSE,
        REVIEW_SHIFT,
        prepare_alignment_pair,
        _feature_shift,
        _ncc_shift,
        _phase_shift,
        _window_origins,
        is_confirmed_shift,
        shift_improves_signed_alignment,
    )

    left = np.nan_to_num(_gray_image(reference), nan=0.0)
    right = np.nan_to_num(_gray_image(warped), nan=0.0)
    height, width = left.shape
    win = LOCAL_WINDOW_PX if min(height, width) >= LOCAL_WINDOW_PX else min(height, width)
    confirmed = 0
    unsupported = 0
    max_confirmed = 0.0
    values = []
    centers = []
    if win < 64 or right.shape != left.shape:
        return {"confirmed_over_2px": 0, "unsupported_over_2px": 0, "max_confirmed_px": 0.0, "count": 0, "p95": None}
    for x, y in _window_origins(height, width, win, LOCAL_WINDOW_STEP):
        wa = left[y : y + win, x : x + win]
        wb = right[y : y + win, x : x + win]
        prepared = prepare_alignment_pair(wa, wb)
        if prepared is None:
            continue
        wa, wb = prepared
        dx, dy, response = _phase_shift(wa, wb)
        low_response = response < MIN_RESPONSE
        if low_response and response < LOW_RESPONSE_FLOOR:
            continue
        shift = float(np.hypot(dx, dy))
        ncc_shift = ncc_score = ncc_dx = ncc_dy = 0.0
        feature_shift, feature_n = None, 0
        if low_response or shift > REVIEW_SHIFT:
            ncc_shift, ncc_score, ncc_dx, ncc_dy = _ncc_shift(wa, wb, radius=LOCAL_NCC_RADIUS)
            feature_shift, feature_n = _feature_shift(wa, wb)
        # 低响应窗口仍走确认规则。0.45 会把互相关和特征点已经一致的错位提前丢掉。
        if low_response and ncc_score < 0.30:
            continue
        if not low_response:
            values.append(shift)
            if shift <= REVIEW_SHIFT:
                continue
        item = {
            "phase_shift_px": shift,
            "phase_dx": dx,
            "phase_dy": dy,
            "ncc_shift_px": ncc_shift,
            "ncc_dx": ncc_dx,
            "ncc_dy": ncc_dy,
            "ncc_score": ncc_score,
            "feature_shift_px": feature_shift,
            "feature_matches": feature_n,
            "phase_response": response,
        }
        if is_confirmed_shift(item) and ncc_shift > 2.0:
            # 反差翻转的窗口不能驱动纠正，也不能拦住正确的纠正；单独计数，不从报告里隐去。
            if not _shift_supported(wa, wb, ncc_dx, ncc_dy):
                unsupported += 1
                continue
            if not shift_improves_signed_alignment(wa, wb, ncc_dx, ncc_dy):
                continue
            confirmed += 1
            max_confirmed = max(max_confirmed, float(ncc_shift), shift)
            centers.append((x, y, float(ncc_shift)))
    p95 = float(np.percentile(values, 95)) if len(values) >= 3 else None
    return {
        "confirmed_over_2px": confirmed,
        "unsupported_over_2px": unsupported,
        "max_confirmed_px": max_confirmed,
        "count": len(values),
        "p95": p95,
        "confirmed_centers": centers,
    }


def _pair_window_report(reference: np.ndarray, image: np.ndarray, size: tuple[int, int]) -> dict:
    """同一对影像按两个方向取更严的确认结果，避免单向相位漏检。"""
    forward = _small_window_report(reference, image, size)
    backward = _small_window_report(image, reference, size)
    confirmed = max(int(forward.get("confirmed_over_2px") or 0), int(backward.get("confirmed_over_2px") or 0))
    max_confirmed = max(float(forward.get("max_confirmed_px") or 0.0), float(backward.get("max_confirmed_px") or 0.0))
    centers = list(forward.get("confirmed_centers") or []) + list(backward.get("confirmed_centers") or [])
    return {
        "confirmed_over_2px": confirmed,
        "unsupported_over_2px": max(
            int(forward.get("unsupported_over_2px") or 0), int(backward.get("unsupported_over_2px") or 0)
        ),
        "max_confirmed_px": max_confirmed,
        "count": min(int(forward.get("count") or 0), int(backward.get("count") or 0)),
        "p95": forward.get("p95"),
        "confirmed_centers": centers,
    }


def _needs_local_correction(
    reference: np.ndarray,
    image: np.ndarray,
    size: tuple[int, int],
    *,
    either_direction: bool = False,
) -> bool:
    report = _pair_window_report(reference, image, size) if either_direction else _small_window_report(reference, image, size)
    return int(report.get("confirmed_over_2px") or 0) > 0


def _window_shift_sample(
    reference: np.ndarray,
    image: np.ndarray,
    *,
    either_direction: bool = False,
    confirmed_only: bool = False,
):
    """测量一个窗口的局部位移。必要时改用反方向，并把位移符号翻回当前影像。"""
    from ms_mosaic.band_alignment_qa import (
        LOW_RESPONSE_FLOOR,
        MIN_RESPONSE,
        REVIEW_SHIFT,
        _feature_shift,
        _ncc_shift,
        _phase_shift,
        is_confirmed_shift,
        shift_improves_signed_alignment,
    )

    def _measure(left: np.ndarray, right: np.ndarray):
        sx, sy, response = _phase_shift(left, right)
        low_response = response < MIN_RESPONSE
        if low_response and response < LOW_RESPONSE_FLOOR:
            return None
        ncc_shift, ncc_score, ncc_dx, ncc_dy = _ncc_shift(left, right, radius=LOCAL_NCC_RADIUS)
        if ncc_score < 0.30:
            return None
        if not low_response and (abs(ncc_dx - sx) > 1.5 or abs(ncc_dy - sy) > 1.5):
            return None
        mag = float(ncc_shift) if low_response else 0.5 * (float(np.hypot(sx, sy)) + float(ncc_shift))
        min_shift = 2.0 if confirmed_only or low_response else CLUSTER_MIN_SHIFT_PX
        if mag < min_shift or mag > LOCAL_MAX_SHIFT_PX:
            return None
        if mag > REVIEW_SHIFT or confirmed_only or low_response:
            feature_shift, feature_n = _feature_shift(left, right)
            item = {
                "phase_shift_px": float(np.hypot(sx, sy)),
                "phase_dx": sx,
                "phase_dy": sy,
                "ncc_shift_px": ncc_shift,
                "ncc_dx": ncc_dx,
                "ncc_dy": ncc_dy,
                "ncc_score": ncc_score,
                "feature_shift_px": feature_shift,
                "feature_matches": feature_n,
                "phase_response": response,
            }
            if not is_confirmed_shift(item):
                return None
        elif ncc_score < CLUSTER_MIN_NCC:
            return None
        if not _shift_supported(left, right, ncc_dx, ncc_dy):
            return None
        if (confirmed_only or mag > 2.0) and not shift_improves_signed_alignment(left, right, ncc_dx, ncc_dy):
            return None
        if low_response:
            return float(ncc_dx), float(ncc_dy)
        return 0.5 * (sx + ncc_dx), 0.5 * (sy + ncc_dy)

    sample = _measure(reference, image)
    if sample is not None or not either_direction:
        return sample
    reverse = _measure(image, reference)
    if reverse is None:
        return None
    return -float(reverse[0]), -float(reverse[1])


def _window_looks_aligned(left: np.ndarray, right: np.ndarray, *, either_direction: bool = False) -> bool:
    """窗口已经落在 2 px 内时，确认窗收尾不能再按邻窗的大位移搬动它。"""
    from ms_mosaic.band_alignment_qa import MIN_RESPONSE, _ncc_shift, _phase_shift

    def _aligned(a: np.ndarray, b: np.ndarray) -> bool:
        dx, dy, response = _phase_shift(a, b)
        if response >= MIN_RESPONSE and float(np.hypot(dx, dy)) <= 1.0:
            return True
        ncc_shift, ncc_score, _nx, _ny = _ncc_shift(a, b, radius=LOCAL_NCC_RADIUS)
        return ncc_score >= 0.30 and float(ncc_shift) <= 2.0

    if _aligned(left, right):
        return True
    return bool(either_direction and _aligned(right, left))


def _small_window_grid(
    reference: np.ndarray,
    image: np.ndarray,
    size: tuple[int, int],
    *,
    tight: bool = False,
    either_direction: bool = False,
    confirmed_only: bool = False,
) -> dict | None:
    """按 128 窗口估计局部残差，允许纠正 3 px 以上且邻近一致的位移。"""
    from ms_mosaic.band_alignment_qa import (
        prepare_alignment_pair,
        _window_origins,
    )

    width, height = size
    # 局部残差用更细的格子，让 128 窗口能覆盖多个格子，避免单格被当成孤立假峰丢掉。
    rows = max(MIN_GRID_ROWS, int(round(height / 32.0)))
    cols = max(MIN_GRID_COLS, int(round(width / 32.0)))
    dx = np.full((rows, cols), np.nan, np.float32)
    dy = np.full((rows, cols), np.nan, np.float32)
    left = np.nan_to_num(_gray_image(reference), nan=0.0)
    right = np.nan_to_num(_gray_image(image), nan=0.0)
    win = LOCAL_WINDOW_PX if min(height, width) >= LOCAL_WINDOW_PX else min(height, width)
    if win < 64:
        return None
    samples = [[[] for _ in range(cols)] for _ in range(rows)]
    confirmed_dist = np.full((rows, cols), np.inf, np.float32)
    aligned_dist = np.full((rows, cols), np.inf, np.float32)
    used = 0
    for x, y in _window_origins(height, width, win, LOCAL_WINDOW_STEP):
        wa = left[y : y + win, x : x + win]
        wb = right[y : y + win, x : x + win]
        prepared = prepare_alignment_pair(wa, wb)
        if prepared is None:
            continue
        wa, wb = prepared
        sample = _window_shift_sample(
            wa, wb, either_direction=either_direction, confirmed_only=confirmed_only
        )
        aligned = sample is None and confirmed_only and _window_looks_aligned(
            wa, wb, either_direction=either_direction
        )
        if sample is None and not aligned:
            continue
        wx = x + win / 2.0
        wy = y + win / 2.0
        # 128 窗口要盖住多个 32 px 格子才能真正搬动。只改中心格会留下确认错位。
        # 确认窗收尾时，离对齐窗口更近的格子不能跟着邻窗的大位移走。
        for row in range(rows):
            cy = (row + 0.5) * height / rows
            if cy < y or cy >= y + win:
                continue
            for col in range(cols):
                cx = (col + 0.5) * width / cols
                if cx < x or cx >= x + win:
                    continue
                dist = float(np.hypot(cx - wx, cy - wy))
                if sample is not None:
                    samples[row][col].append(sample)
                    confirmed_dist[row, col] = min(float(confirmed_dist[row, col]), dist)
                elif aligned:
                    aligned_dist[row, col] = min(float(aligned_dist[row, col]), dist)
    for row in range(rows):
        for col in range(cols):
            items = samples[row][col]
            if not items:
                continue
            if confirmed_only and aligned_dist[row, col] < confirmed_dist[row, col]:
                continue
            arr = np.asarray(items, float)
            med = np.median(arr, axis=0)
            if len(items) >= 2 and float(np.median(np.linalg.norm(arr - med, axis=1))) > 2.0:
                continue
            dx[row, col] = -float(med[0])
            dy[row, col] = -float(med[1])
            used += 1
    min_used = 1 if confirmed_only else 2
    if used < min_used:
        return None
    if not confirmed_only:
        dx, dy, used = _drop_isolated_over(dx, dy, used, CLUSTER_MAX_SHIFT_PX)
        if used < min_used:
            return None
    # 局部错位不能向未测格子外推，否则会把旁边已经对齐的窗口拉开。
    dx = np.nan_to_num(dx, nan=0.0)
    dy = np.nan_to_num(dy, nan=0.0)
    dx, dy = _cap_shift(dx, dy, LOCAL_MAX_SHIFT_PX)
    return {"dx": dx.astype(np.float32), "dy": dy.astype(np.float32), "max_shift": LOCAL_MAX_SHIFT_PX}


def _window_ncc_map(reference: np.ndarray, image: np.ndarray, size: tuple[int, int]) -> dict[tuple[int, int], tuple[float, float]]:
    """每个有效 128 窗口的互相关位移和分数，供纠正后回测原先已经收回的窗口。"""
    from ms_mosaic.band_alignment_qa import (
        MIN_RESPONSE,
        prepare_alignment_pair,
        _ncc_shift,
        _phase_shift,
        _window_origins,
    )

    left = np.nan_to_num(_gray_image(reference), nan=0.0)
    right = np.nan_to_num(_gray_image(image), nan=0.0)
    height, width = left.shape
    win = LOCAL_WINDOW_PX if min(height, width) >= LOCAL_WINDOW_PX else min(height, width)
    out: dict[tuple[int, int], tuple[float, float]] = {}
    if win < 64 or right.shape != left.shape:
        return out
    for x, y in _window_origins(height, width, win, LOCAL_WINDOW_STEP):
        wa = left[y : y + win, x : x + win]
        wb = right[y : y + win, x : x + win]
        prepared = prepare_alignment_pair(wa, wb)
        if prepared is None:
            continue
        wa, wb = prepared
        dx, dy, response = _phase_shift(wa, wb)
        phase = float(np.hypot(dx, dy))
        # 相位已经落在 1 px 内的窗口不必再做互相关。回测只关心原先不超过 2 px 的窗口有没有被拉开。
        if response >= MIN_RESPONSE and phase <= 1.0:
            out[(x, y)] = (phase, 1.0)
            continue
        ncc_shift, ncc_score, _nx, _ny = _ncc_shift(wa, wb, radius=LOCAL_NCC_RADIUS)
        out[(x, y)] = (float(ncc_shift), float(ncc_score))
    return out


def _correction_keeps_aligned_windows(
    reference: np.ndarray,
    before: np.ndarray,
    after: np.ndarray,
    size: tuple[int, int],
    *,
    before_map: dict | None = None,
    after_centers=None,
) -> bool:
    """原先不超过 2 px 的窗口，纠正后不能再被确认拉开。确认数下降也不能掩盖这种回退。"""
    previous = before_map if before_map is not None else _window_ncc_map(reference, before, size)
    current = _window_ncc_map(reference, after, size)
    confirmed = [(int(x), int(y)) for x, y, *_ in after_centers or []]
    for (x, y), (shift, _score) in previous.items():
        if shift > 2.0:
            continue
        measured = current.get((x, y))
        if measured is None:
            continue
        after_shift, after_score = measured
        pulled = after_shift > 2.0 and (
            after_score >= 0.30 or (after_shift >= shift + 1.0 and after_score >= 0.28)
        )
        if not pulled:
            continue
        # 没有特征点支持的互相关峰不能单独拦住纠正；成果确认仍要求特征点一致。
        if after_centers is None or any(
            abs(x - cx) <= LOCAL_WINDOW_STEP and abs(y - cy) <= LOCAL_WINDOW_STEP for cx, cy in confirmed
        ):
            return False
    return True


def _trial_residuals(candidates: list, size: tuple[int, int]) -> list:
    """先试受应变约束的位移场，再试原始局部场。前者少撕开邻窗，后者才能收回陡的局部错位。"""
    trials = []
    seen = set()
    for grid in candidates:
        if grid is None:
            continue
        stable = stabilize_residual(grid, size)
        for item in (stable, grid):
            if item is None:
                continue
            key = id(item)
            if key in seen:
                continue
            seen.add(key)
            trials.append(item)
    return trials


def _median_ncc_at(reference: np.ndarray, image: np.ndarray, centers) -> float | None:
    """回测原先确认窗口的互相关位移。窗口变得不可测时记为大偏差，避免假改善。"""
    from ms_mosaic.band_alignment_qa import _ncc_shift

    if not centers:
        return None
    left = np.nan_to_num(_gray_image(reference), nan=0.0)
    right = np.nan_to_num(_gray_image(image), nan=0.0)
    values = []
    for x, y, _shift in centers:
        wa = left[y : y + LOCAL_WINDOW_PX, x : x + LOCAL_WINDOW_PX]
        wb = right[y : y + LOCAL_WINDOW_PX, x : x + LOCAL_WINDOW_PX]
        if wa.shape != (LOCAL_WINDOW_PX, LOCAL_WINDOW_PX) or wb.shape != wa.shape:
            values.append(32.0)
            continue
        ncc_shift, ncc_score, _dx, _dy = _ncc_shift(wa, wb, radius=LOCAL_NCC_RADIUS)
        values.append(float(ncc_shift) if ncc_score >= 0.30 else 32.0)
    return float(np.median(values))


def _report_improved(before: dict, after: dict, *, before_track: float | None = None, after_track: float | None = None) -> bool:
    if before_track is not None and after_track is not None and after_track > before_track - 0.5:
        return False
    # 确认数下降也不能接受：已经收回的窗口不能被重新拉开，也不能新出现确认错位。
    old = {(int(x), int(y)) for x, y, *_ in before.get("confirmed_centers") or []}
    for x, y, *_ in after.get("confirmed_centers") or []:
        if not any(abs(int(x) - ox) <= LOCAL_WINDOW_STEP and abs(int(y) - oy) <= LOCAL_WINDOW_STEP for ox, oy in old):
            return False
    before_n = int(before.get("confirmed_over_2px") or 0)
    after_n = int(after.get("confirmed_over_2px") or 0)
    if after_n < before_n:
        return True
    return after_n == before_n and float(after.get("max_confirmed_px") or 0.0) < float(before.get("max_confirmed_px") or 0.0) - 0.3


def _cleanup_confirmed_leftover(
    reference: np.ndarray,
    image: np.ndarray,
    size: tuple[int, int],
    before: dict,
    original: np.ndarray | None = None,
):
    """大位移铺开后，用确认窗口收尾，避免半窗边缘留下新的确认错位。"""
    steps = []
    current = np.asarray(image, np.float32)
    baseline = current if original is None else np.asarray(original, np.float32)
    for _ in range(5):
        tight = _small_window_grid(reference, current, size, tight=True, either_direction=True, confirmed_only=True)
        if tight is None:
            break
        current = apply_residual(current, tight)
        steps.append(tight)
        after = _pair_window_report(reference, current, size)
        # 与 Color 主循环同一套回测：没有特征点支持的互相关峰不能单独拦住收尾。
        if _report_improved(before, after) and _correction_keeps_aligned_windows(
            reference,
            baseline,
            current,
            size,
            after_centers=after.get("confirmed_centers"),
        ):
            return steps, current
    return None


def _local_small_window_pass(images: dict, ref: str, size: tuple[int, int], store) -> None:
    """384 窗口已经合格时，继续纠正 128 窗口确认的局部错位。"""
    from ms_mosaic.band_registry import wavelength_nm

    names = [band for band in images if band != ref and wavelength_nm(band) is not None]
    names = sorted(names, key=lambda band: abs((wavelength_nm(band) or 0) - (wavelength_nm(ref) or 0)))
    names_sorted = _wavelength_names(images, ref)
    for band in names:
        for _ in range(8):
            if not _needs_local_correction(images[ref], images[band], size, either_direction=True):
                break
            grid = _small_window_grid(images[ref], images[band], size, either_direction=True)
            tight = _small_window_grid(images[ref], images[band], size, tight=True, either_direction=True)
            leftover = _small_window_grid(
                images[ref], images[band], size, tight=True, either_direction=True, confirmed_only=True
            )
            confirmed = _small_window_grid(images[ref], images[band], size, either_direction=True, confirmed_only=True)
            if grid is None and tight is None and leftover is None and confirmed is None:
                break
            group = [band]
            cluster = _aligned_cluster_away(band, images, ref, size)
            if cluster:
                group = cluster
            chosen = None
            candidates = []
            if grid is not None:
                candidates.extend((grid, _smooth_grid(grid)))
            if tight is not None:
                candidates.append(tight)
            if leftover is not None:
                candidates.append(leftover)
            if confirmed is not None:
                candidates.append(confirmed)
            candidates = _trial_residuals(candidates, size)
            before_map = _window_ncc_map(images[ref], images[band], size)
            for candidate in candidates:
                corrected = {item: apply_residual(images[item], candidate) for item in group}
                before = _pair_window_report(images[ref], images[band], size)
                centers = before.get("confirmed_centers") or []
                before_track = _median_ncc_at(images[ref], images[band], centers)
                after = _pair_window_report(images[ref], corrected[band], size)
                after_track = _median_ncc_at(images[ref], corrected[band], centers)
                accepted_steps = [candidate]
                kept = _correction_keeps_aligned_windows(
                    images[ref], images[band], corrected[band], size, before_map=before_map
                )
                if not kept or not _report_improved(before, after, before_track=before_track, after_track=after_track):
                    cleaned = _cleanup_confirmed_leftover(images[ref], corrected[band], size, before, images[band])
                    if cleaned is None:
                        continue
                    extra_steps, cleaned_band = cleaned
                    accepted_steps.extend(extra_steps)
                    corrected = {item: apply_residual_chain(images[item], accepted_steps) for item in group}
                    after = _pair_window_report(images[ref], corrected[band], size)
                    after_track = _median_ncc_at(images[ref], corrected[band], centers)
                    if not _correction_keeps_aligned_windows(
                        images[ref], images[band], corrected[band], size, before_map=before_map
                    ):
                        continue
                    if not _report_improved(before, after, before_track=before_track, after_track=after_track):
                        continue
                blocked = False
                idx = names_sorted.index(band) if band in names_sorted else -1
                neighbors = []
                if idx >= 0:
                    neighbors = [
                        names_sorted[idx - 1] if idx else None,
                        names_sorted[idx + 1] if idx + 1 < len(names_sorted) else None,
                    ]
                for nb in neighbors:
                    if nb is None or nb == ref or nb not in images or nb in group:
                        continue
                    pair_before = _small_window_report(images[band], images[nb], size)
                    pair_after = _small_window_report(corrected[band], images[nb], size)
                    if pair_after["confirmed_over_2px"] > pair_before["confirmed_over_2px"]:
                        blocked = True
                        break
                if blocked:
                    continue
                chosen = accepted_steps
                break
            if chosen is None:
                break
            for item in group:
                for step in chosen:
                    store(item, step)


def _local_adjacent_small_window_pass(images: dict, ref: str, size: tuple[int, int], store) -> None:
    """相对参考没有确认窗口时，仍收回相邻波段已经确认的 128 窗口错位。"""
    from ms_mosaic.band_registry import wavelength_nm

    names = _wavelength_names(images, ref)
    for left, right in zip(names, names[1:]):
        if left == ref or right == ref or left not in images or right not in images:
            continue
        for _ in range(4):
            if not _needs_local_correction(images[left], images[right], size, either_direction=True):
                break
            left_vs = _pair_window_report(images[ref], images[left], size) if ref in images else {}
            right_vs = _pair_window_report(images[ref], images[right], size) if ref in images else {}
            left_n = int(left_vs.get("confirmed_over_2px") or 0)
            right_n = int(right_vs.get("confirmed_over_2px") or 0)
            left_far = abs((wavelength_nm(left) or 0) - (wavelength_nm(ref) or 0))
            right_far = abs((wavelength_nm(right) or 0) - (wavelength_nm(ref) or 0))
            if right_n > left_n or (right_n == left_n and right_far >= left_far):
                anchor, band = left, right
            else:
                anchor, band = right, left
            group = [band]
            cluster = _aligned_cluster_away(band, images, ref, size)
            if cluster and anchor not in cluster:
                group = cluster
            candidates = []
            for kwargs in (
                {"either_direction": True, "confirmed_only": True},
                {"tight": True, "either_direction": True, "confirmed_only": True},
                {"either_direction": True},
                {"tight": True, "either_direction": True},
            ):
                grid = _small_window_grid(images[anchor], images[band], size, **kwargs)
                if grid is not None:
                    candidates.append(grid)
            candidates = _trial_residuals(candidates, size)
            chosen = None
            before_map = _window_ncc_map(images[left], images[right], size)
            for candidate in candidates:
                corrected = {item: apply_residual(images[item], candidate) for item in group}
                before = _pair_window_report(images[left], images[right], size)
                centers = before.get("confirmed_centers") or []
                before_track = _median_ncc_at(images[left], images[right], centers)
                after = _pair_window_report(
                    corrected.get(left, images[left]),
                    corrected.get(right, images[right]),
                    size,
                )
                after_track = _median_ncc_at(
                    corrected.get(left, images[left]),
                    corrected.get(right, images[right]),
                    centers,
                )
                if not _correction_keeps_aligned_windows(
                    images[left],
                    images[right],
                    corrected.get(right, images[right]) if band == right else images[right],
                    size,
                    before_map=before_map,
                ):
                    continue
                if band == left and not _correction_keeps_aligned_windows(
                    images[right], images[left], corrected.get(left, images[left]), size
                ):
                    continue
                if not _report_improved(before, after, before_track=before_track, after_track=after_track):
                    continue
                blocked = False
                if ref in images:
                    for item in group:
                        vs_before = _pair_window_report(images[ref], images[item], size)
                        vs_after = _pair_window_report(images[ref], corrected[item], size)
                        if vs_after["confirmed_over_2px"] > vs_before["confirmed_over_2px"]:
                            blocked = True
                            break
                if blocked:
                    continue
                chosen = candidate
                break
            if chosen is None:
                break
            for item in group:
                store(item, chosen)


def refine_color_local_residual(
    color: np.ndarray,
    warped: np.ndarray,
    grid: dict | None,
    size: tuple[int, int],
) -> dict | list | None:
    """在已有 Color 残差之后，按 128 窗口补局部剩余量。"""
    src = np.asarray(warped, np.float32)
    steps: list = []
    if isinstance(grid, (list, tuple)):
        steps.extend(grid)
        src = apply_residual_chain(src, grid)
    elif grid is not None:
        steps.append(grid)
        src = apply_residual(src, grid)
    for _ in range(8):
        if not _needs_local_correction(color, src, size, either_direction=True):
            break
        extra = _small_window_grid(color, src, size, either_direction=True)
        candidates = [extra] if extra is not None else []
        tight = _small_window_grid(color, src, size, tight=True, either_direction=True)
        if tight is not None:
            candidates.append(tight)
        leftover = _small_window_grid(color, src, size, tight=True, either_direction=True, confirmed_only=True)
        if leftover is not None:
            candidates.append(leftover)
        confirmed = _small_window_grid(color, src, size, either_direction=True, confirmed_only=True)
        if confirmed is not None:
            candidates.append(confirmed)
        candidates = _trial_residuals(candidates, size)
        if not candidates:
            break
        before = _pair_window_report(color, src, size)
        before_map = _window_ncc_map(color, src, size)
        centers = before.get("confirmed_centers") or []
        before_track = _median_ncc_at(color, src, centers)
        accepted = None
        for candidate in candidates:
            corrected = apply_residual(src, candidate)
            after = _pair_window_report(color, corrected, size)
            after_track = _median_ncc_at(color, corrected, centers)
            accepted_steps = [candidate]
            kept = _correction_keeps_aligned_windows(
                color, src, corrected, size, before_map=before_map, after_centers=after.get("confirmed_centers")
            )
            improved = _report_improved(before, after, before_track=before_track, after_track=after_track)
            if not kept or not improved:
                cleaned = _cleanup_confirmed_leftover(color, corrected, size, before, src)
                if cleaned is None:
                    continue
                extra_steps, corrected = cleaned
                accepted_steps.extend(extra_steps)
                after = _pair_window_report(color, corrected, size)
                after_track = _median_ncc_at(color, corrected, centers)
                if not _correction_keeps_aligned_windows(
                    color, src, corrected, size, before_map=before_map, after_centers=after.get("confirmed_centers")
                ):
                    continue
                if not _report_improved(before, after, before_track=before_track, after_track=after_track):
                    continue
            accepted = (accepted_steps, corrected)
            break
        if accepted is None:
            break
        steps.extend(accepted[0])
        src = accepted[1]
    if not steps:
        return None
    if len(steps) == 1:
        return steps[0]
    return steps


def _signed_subpixel(a: np.ndarray, b: np.ndarray) -> tuple[float, float] | None:
    """b 需要移动多少才与 a 重合。只认明暗同向、相关足够高、峰不在搜索边界的结果。"""
    import cv2

    r = SUBPIXEL_RADIUS
    template = b[r:-r, r:-r]
    if float(template.std()) < 1e-6 or float(a.std()) < 1e-6:
        return None
    scores = cv2.matchTemplate(a, template, cv2.TM_CCOEFF_NORMED)
    row, col = np.unravel_index(int(np.argmax(scores)), scores.shape)
    if scores[row, col] < SUBPIXEL_MIN_SCORE or not (0 < row < 2 * r and 0 < col < 2 * r):
        return None

    def _vertex(low: float, mid: float, high: float) -> float:
        curve = low - 2 * mid + high
        return 0.0 if curve >= -1e-9 else float(np.clip(0.5 * (low - high) / curve, -0.5, 0.5))

    fx = _vertex(scores[row, col - 1], scores[row, col], scores[row, col + 1])
    fy = _vertex(scores[row - 1, col], scores[row, col], scores[row + 1, col])
    return float(col - r + fx), float(row - r + fy)


def _subpixel_field(reference: np.ndarray, image: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    """按网格测量剩余位移，返回 (rows, cols, 2)，测不准的格子为 nan。格心与残差网格一致。"""
    import cv2

    def _detail(values):
        valid = np.isfinite(values) & (values > 0)
        fill = float(np.median(values[valid])) if valid.any() else 0.0
        logged = np.log1p(np.where(valid, values, fill)).astype(np.float32)
        return cv2.GaussianBlur(logged, (0, 0), 1.0), valid

    w, h = size
    left, left_ok = _detail(reference)
    right, right_ok = _detail(image)
    ok = left_ok & right_ok
    rows, cols = max(h // SUBPIXEL_STEP_PX, 1), max(w // SUBPIXEL_STEP_PX, 1)
    field = np.full((rows, cols, 2), np.nan, np.float32)
    half = SUBPIXEL_WINDOW_PX // 2
    for row in range(rows):
        y = int((row + 0.5) * h / rows) - half
        for col in range(cols):
            x = int((col + 0.5) * w / cols) - half
            if y < 0 or x < 0 or y + 2 * half > h or x + 2 * half > w:
                continue
            box = (slice(y, y + 2 * half), slice(x, x + 2 * half))
            if ok[box].mean() < 0.98:
                continue
            shift = _signed_subpixel(left[box], right[box])
            if shift is not None:
                field[row, col] = shift
    return field


def _consistent_field(field: np.ndarray) -> np.ndarray:
    """去掉与周围多数窗口不一致的格子：行驶车辆、重复纹理都是孤立的。"""
    out = np.full_like(field, np.nan)
    rows, cols = field.shape[:2]
    for row, col in zip(*np.nonzero(np.isfinite(field[..., 0]))):
        near = field[max(row - 2, 0) : row + 3, max(col - 2, 0) : col + 3].reshape(-1, 2)
        near = near[np.isfinite(near[:, 0])]
        if len(near) < 5:
            continue
        if float(np.hypot(*(field[row, col] - np.median(near, axis=0)))) <= SUBPIXEL_AGREE_PX:
            out[row, col] = field[row, col]
    return out


def _subpixel_grid(field: np.ndarray) -> dict | None:
    """按有效格子加权平滑成残差网格；离控制点远的地方衰减到 0，不外推。"""
    from scipy.ndimage import gaussian_filter

    known = np.isfinite(field[..., 0])
    if int(known.sum()) < MIN_CORR_CELLS:
        return None
    weight = gaussian_filter(known.astype(np.float32), 0.8, mode="nearest")
    trust = np.clip(weight / 0.25, 0.0, 1.0)
    dx, dy = (
        gaussian_filter(np.where(known, field[..., k], 0.0), 0.8, mode="nearest") / np.maximum(weight, 1e-3) * trust
        for k in (0, 1)
    )
    peak = float(np.hypot(dx, dy).max())
    return {"dx": dx.astype(np.float32), "dy": dy.astype(np.float32), "max_shift": peak + 1e-3}


def _offset_region(field: np.ndarray) -> np.ndarray | None:
    """连续偏移达到门槛的格子及其相邻一圈。"""
    from scipy.ndimage import binary_dilation, label

    over = np.nan_to_num(np.hypot(field[..., 0], field[..., 1]), nan=0.0) >= SUBPIXEL_REGION_PX
    parts, count = label(over)
    for k in range(1, count + 1):
        if int((parts == k).sum()) < MIN_CORR_CELLS:
            over[parts == k] = False
    return binary_dilation(over, np.ones((3, 3), bool)) if over.any() else None


def refine_subpixel_residual(reference: np.ndarray, warped: np.ndarray, residual, size: tuple[int, int]):
    """收回大位移门槛以下、但连续成片的剩余偏移。

    只搬动首轮测得连续偏移的区域，其余位置不动。用一半窗口拟合、另一半窗口验收：区域内留出窗口的
    中位数和 P95 都不得上升，且至少一项明显下降；384 与 128 窗口的相位 P95 不得变差，确认数不得增加，否则保留原残差。返回合成后的单张残差；没有改进时原样返回 residual。
    """
    ref = np.asarray(reference, np.float32)
    raw = np.asarray(warped, np.float32)

    def _spread(field, mask):
        size_px = np.hypot(field[..., 0], field[..., 1])[mask]
        return (float(np.median(size_px)), float(np.percentile(size_px, 95)))

    def _not_worse(before, after) -> bool:
        return before is None or (after is not None and after <= before + SUBPIXEL_MAX_LOSS_PX)

    best = residual
    region = None
    for _ in range(3):
        current = apply_residual_chain(raw, best) if best is not None else raw
        field = _consistent_field(_subpixel_field(ref, current, size))
        if region is None:
            region = _offset_region(field)
            if region is None:
                break
        # 区域外记为“无需移动”，既不搬动也不让平滑把位移带出去。
        field = np.where(region[..., None], field, 0.0)
        known = np.isfinite(field[..., 0]) & region
        rows, cols = np.indices(known.shape)
        even = (rows + cols) % 2 == 0
        if int((known & even).sum()) < MIN_HOLDOUT or int((known & ~even).sum()) < MIN_HOLDOUT:
            break
        trial = _subpixel_grid(np.where((even | ~region)[..., None], field, np.nan))
        if trial is None:
            break
        after = _subpixel_field(ref, apply_residual(current, trial), size)
        held = known & ~even & np.isfinite(after[..., 0])
        if int(held.sum()) < MIN_HOLDOUT:
            break
        med0, p950 = _spread(field, held)
        med1, p951 = _spread(after, held)
        keep = 1 - SUBPIXEL_MIN_GAIN
        if p951 > p950 or med1 > med0 or (p951 > p950 * keep and med1 > med0 * keep):
            break
        steps = list(_iter_residual_steps(best)) + [_subpixel_grid(field)]
        candidate = stabilize_residual(steps, size)
        if candidate is None:
            break
        moved = apply_residual(raw, candidate)
        before, now = _pair_window_report(ref, current, size), _pair_window_report(ref, moved, size)
        if now["confirmed_over_2px"] > before["confirmed_over_2px"] or not _not_worse(before["p95"], now["p95"]):
            break
        if not _not_worse(_pair_p95(ref, current, size), _pair_p95(ref, moved, size)):
            break
        best = candidate
    return best


def _sample_grid(grid: np.ndarray, points: np.ndarray, cols: int, rows: int) -> np.ndarray:
    xs = np.clip(points[:, 0], 0, cols - 1)
    ys = np.clip(points[:, 1], 0, rows - 1)
    x0 = np.floor(xs).astype(int)
    y0 = np.floor(ys).astype(int)
    x1 = np.clip(x0 + 1, 0, cols - 1)
    y1 = np.clip(y0 + 1, 0, rows - 1)
    wx = xs - x0
    wy = ys - y0
    return (
        grid[y0, x0] * (1 - wx) * (1 - wy)
        + grid[y0, x1] * wx * (1 - wy)
        + grid[y1, x0] * (1 - wx) * wy
        + grid[y1, x1] * wx * wy
    )

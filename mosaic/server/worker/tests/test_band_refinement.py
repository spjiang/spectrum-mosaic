"""受约束的局部残差修正。"""

import numpy as np
import pytest

from ms_mosaic.band_refinement import (
    _official_band_grid,
    _pair_window_report,
    _phase_pair_p95,
    apply_residual,
    apply_residual_chain,
    compose_residual,
    estimate_cluster_residual,
    estimate_remaining_correction,
    fit_residual_grid,
    refine_residual_grid,
    sample_residual,
)


def _apply_correction(image, correction):
    if isinstance(correction, list):
        return apply_residual_chain(image, correction)
    return apply_residual(image, correction)


def test_residual_grid_recovers_local_shift_of_seven_pixels():
    size = (640, 480)
    rng = np.random.default_rng(3)
    src = rng.uniform([30, 30], [610, 450], size=(240, 2)).astype(np.float32)
    dst = src.copy()
    # 右下角局部平移 7 像素。旧的 4.5 像素内点上限会把这些点当成野点丢掉。
    local = (src[:, 0] > 420) & (src[:, 1] > 300)
    dst[local] += np.array([0.0, 7.0], np.float32)
    grid = fit_residual_grid(src, dst, np.eye(3), size)
    assert grid is not None
    corr = dst[local] - sample_residual(dst[local], grid, size)
    err = np.linalg.norm(corr - src[local], axis=1)
    # 局部阶跃会被梯度上限抹圆，中位残差应明显低于原来的 7 像素。
    assert float(np.median(err)) < 2.0


def test_residual_grid_recovers_smooth_local_shift():
    size = (320, 240)
    H = np.eye(3)
    rng = np.random.default_rng(0)
    src = rng.uniform([20, 20], [300, 220], size=(80, 2)).astype(np.float32)
    # 右半幅额外平移 3 像素
    dst = src.copy()
    dst[:, 0] += np.where(src[:, 0] > 160, 3.0, 0.0)
    grid = fit_residual_grid(src, dst, H, size)
    assert grid is not None
    corr = dst - sample_residual(dst, grid, size)
    err = np.linalg.norm(corr - src, axis=1)
    assert float(np.median(err)) < 0.8


def test_residual_grid_rejects_sparse_matches():
    src = np.array([[10.0, 10.0], [20.0, 20.0]], np.float32)
    dst = src + 4.0
    assert fit_residual_grid(src, dst, np.eye(3), (320, 240)) is None


def test_residual_grid_ignores_outliers_and_does_not_invent_far_shift():
    size = (320, 240)
    rng = np.random.default_rng(1)
    src = rng.uniform([20, 20], [150, 120], size=(60, 2)).astype(np.float32)
    dst = src + np.array([1.5, -0.5], np.float32)
    outliers = rng.uniform([200, 160], [300, 220], size=(20, 2)).astype(np.float32)
    src = np.vstack([src, outliers])
    dst = np.vstack([dst, outliers + np.array([18.0, -16.0], np.float32)])
    grid = fit_residual_grid(src, dst, np.eye(3), size)
    assert grid is not None
    far = sample_residual(np.array([[300.0, 220.0]], np.float32), grid, size)[0]
    assert float(np.hypot(far[0], far[1])) < 2.0
    mag = np.hypot(grid["dx"], grid["dy"])
    assert float(mag.max()) <= 10.0 + 1e-5


def test_residual_grid_rejects_when_holdout_does_not_improve():
    size = (320, 240)
    rng = np.random.default_rng(2)
    src = rng.uniform([20, 20], [300, 220], size=(80, 2)).astype(np.float32)
    dst = src.copy()
    assert fit_residual_grid(src, dst, np.eye(3), size) is None


def test_apply_residual_limits_displacement():
    image = np.zeros((1, 16, 16), np.float32)
    image[0, 8, 6] = 10.0
    grid = {
        "dx": np.full((5, 5), 20.0, np.float32),
        "dy": np.zeros((5, 5), np.float32),
        "max_shift": 4.0,
    }
    out = apply_residual(image, grid)
    assert out.shape == image.shape
    # 位移被限制在 4 像素内：当前落在 x=6 的内容应被移到 x=10，而不是按 20 像素外推。
    assert float(out[0, 8, 10]) > 5.0
    assert float(np.nanmax(out[0, 8, 12:])) < 1.0


def _texture(size=512, seed=7):
    import cv2

    rng = np.random.default_rng(seed)
    image = rng.random((size, size)).astype(np.float32)
    image = cv2.GaussianBlur(image, (0, 0), 1.6)
    for _ in range(80):
        x, y = rng.integers(0, size, size=2)
        cv2.circle(image, (int(x), int(y)), int(rng.integers(4, 16)), float(rng.random()), -1)
    return image * 40000 + 1000


def test_refine_residual_recovers_nine_pixel_shift_without_features():
    import cv2

    color = _texture()
    warped = np.zeros_like(color)
    # 内容整体上移 9 像素，相关残差应把它移回原位。
    warped[9:] = color[:-9]
    grid = refine_residual_grid(color, warped, None, (color.shape[1], color.shape[0]))
    assert grid is not None
    corrected = apply_residual(warped, grid)
    before = cv2.phaseCorrelate(color, warped)[0]
    after = cv2.phaseCorrelate(color, np.nan_to_num(corrected, nan=0.0))[0]
    assert float(np.hypot(*before)) > 7.0
    assert float(np.hypot(*after)) < 1.5


def test_refine_residual_keeps_local_correction_when_most_windows_are_aligned():
    import cv2

    color = _texture(seed=9)
    warped = color.copy()
    # 只有右下局部上移 8 像素。纠正后，不能因为少数残留窗口把整幅修正丢掉。
    warped[328:, 320:] = color[320:-8, 320:]
    grid = refine_residual_grid(color, warped, None, (color.shape[1], color.shape[0]))
    assert grid is not None
    corrected = apply_residual(warped, grid)
    patch = (slice(360, 480), slice(360, 480))
    before = cv2.phaseCorrelate(color[patch], warped[patch])[0]
    after = cv2.phaseCorrelate(color[patch], np.nan_to_num(corrected[patch], nan=0.0))[0]
    assert float(np.hypot(*before)) > 6.0
    assert float(np.hypot(*after)) < 2.5


def test_refine_residual_leaves_aligned_images_nearly_unchanged():
    color = _texture(seed=8)
    grid = refine_residual_grid(color, color.copy(), None, (color.shape[1], color.shape[0]))
    if grid is None:
        return
    mag = np.hypot(grid["dx"], grid["dy"])
    assert float(np.nanmax(mag)) < 1.0


def _shift_image(image: np.ndarray, dy: int, dx: int) -> np.ndarray:
    out = np.zeros_like(image)
    src_y = slice(max(-dy, 0), image.shape[0] - max(dy, 0))
    dst_y = slice(max(dy, 0), image.shape[0] - max(-dy, 0))
    src_x = slice(max(-dx, 0), image.shape[1] - max(dx, 0))
    dst_x = slice(max(dx, 0), image.shape[1] - max(-dx, 0))
    out[dst_y, dst_x] = image[src_y, src_x]
    return out


def test_cluster_residual_moves_agreeing_bands_together():
    import cv2

    ref = _texture(seed=11)
    shifted = _shift_image(ref, 0, 2)
    neighbor = ref.copy()
    grid, members = estimate_cluster_residual(
        ref,
        {"550nm": ref, "720nm": neighbor, "750nm": shifted, "800nm": shifted.copy(), "850nm": shifted.copy()},
        "550nm",
        (ref.shape[1], ref.shape[0]),
    )
    assert grid is not None
    assert set(members) == {"750nm", "800nm", "850nm"}
    corrected = apply_residual(shifted, grid)
    before = cv2.phaseCorrelate(ref, shifted)[0]
    after = cv2.phaseCorrelate(ref, np.nan_to_num(corrected, nan=0.0))[0]
    assert float(np.hypot(*before)) > 1.4
    assert float(np.hypot(*after)) < 0.8
    neighbor_after = cv2.phaseCorrelate(neighbor, np.nan_to_num(corrected, nan=0.0))[0]
    assert float(np.hypot(*neighbor_after)) < 1.0


def test_cluster_residual_skips_single_band_shift():
    ref = _texture(seed=12)
    shifted = _shift_image(ref, 2, 0)
    grid, members = estimate_cluster_residual(
        ref,
        {"550nm": ref, "720nm": ref.copy(), "850nm": shifted},
        "550nm",
        (ref.shape[1], ref.shape[0]),
    )
    assert grid is None
    assert members == []


def test_remaining_correction_aligns_isolated_short_wave_band():
    import cv2

    ref = _texture(seed=21)
    shifted = _shift_image(ref, 0, 2)
    corrections = estimate_remaining_correction(
        ref,
        {"450nm": shifted, "550nm": ref, "650nm": ref.copy()},
        "550nm",
        (ref.shape[1], ref.shape[0]),
    )
    assert "450nm" in corrections
    corrected = _apply_correction(shifted, corrections["450nm"])
    before = cv2.phaseCorrelate(ref, shifted)[0]
    after = cv2.phaseCorrelate(ref, np.nan_to_num(corrected, nan=0.0))[0]
    assert float(np.hypot(*before)) > 1.4
    assert float(np.hypot(*after)) < 0.8


def test_remaining_correction_keeps_aligned_neighbor_pair():
    import cv2

    ref = _texture(seed=22)
    shifted = _shift_image(ref, 1, 0)
    corrections = estimate_remaining_correction(
        ref,
        {"550nm": ref, "800nm": shifted, "850nm": shifted.copy()},
        "550nm",
        (ref.shape[1], ref.shape[0]),
    )
    assert "800nm" in corrections and "850nm" in corrections
    corrected_800 = _apply_correction(shifted, corrections["800nm"])
    corrected_850 = _apply_correction(shifted, corrections["850nm"])
    pair_before = cv2.phaseCorrelate(shifted, shifted)[0]
    pair_after = cv2.phaseCorrelate(
        np.nan_to_num(corrected_800, nan=0.0),
        np.nan_to_num(corrected_850, nan=0.0),
    )[0]
    assert float(np.hypot(*pair_before)) < 0.3
    assert float(np.hypot(*pair_after)) < 0.6
    after_ref = cv2.phaseCorrelate(ref, np.nan_to_num(corrected_850, nan=0.0))[0]
    assert float(np.hypot(*after_ref)) < 0.8


def test_remaining_correction_does_not_move_one_aligned_neighbor_alone():
    ref = _texture(seed=23)
    shifted = _shift_image(ref, 0, 2)
    corrections = estimate_remaining_correction(
        ref,
        {"550nm": ref, "750nm": shifted, "800nm": shifted.copy(), "850nm": shifted.copy()},
        "550nm",
        (ref.shape[1], ref.shape[0]),
    )
    assert {"750nm", "800nm", "850nm"} <= set(corrections)
    only_850 = estimate_remaining_correction(
        ref,
        {"550nm": ref, "800nm": shifted, "850nm": shifted.copy()},
        "550nm",
        (ref.shape[1], ref.shape[0]),
    )
    # 850 与 800 已经对齐时，不能只拉动其中一带。
    assert not ({"850nm"} == set(only_850) or {"800nm"} == set(only_850))


def cv2_shift(a, b):
    import cv2

    shift = cv2.phaseCorrelate(np.nan_to_num(a, nan=0.0), np.nan_to_num(b, nan=0.0))[0]
    return float(np.hypot(*shift))


def test_remaining_correction_bridges_cluster_to_aligned_neighbor():
    import cv2

    ref = _texture(seed=31)
    neighbor = ref.copy()
    shifted = _shift_image(ref, 0, 2)
    corrections = estimate_remaining_correction(
        ref,
        {
            "550nm": ref,
            "720nm": neighbor,
            "750nm": shifted,
            "800nm": shifted.copy(),
            "850nm": shifted.copy(),
        },
        "550nm",
        (ref.shape[1], ref.shape[0]),
    )
    assert {"750nm", "800nm", "850nm"} <= set(corrections)
    corrected = {
        band: _apply_correction(shifted, corrections[band])
        for band in ("750nm", "800nm", "850nm")
    }
    after_neighbor = cv2.phaseCorrelate(neighbor, np.nan_to_num(corrected["750nm"], nan=0.0))[0]
    pair_after = cv2.phaseCorrelate(
        np.nan_to_num(corrected["750nm"], nan=0.0),
        np.nan_to_num(corrected["800nm"], nan=0.0),
    )[0]
    assert float(np.hypot(*after_neighbor)) < 0.8
    assert float(np.hypot(*pair_after)) < 0.6


def test_residual_chain_keeps_sequential_geometry():
    image = _texture(size=256, seed=41)
    yy, xx = np.mgrid[0:8, 0:8]
    first = {
        "dx": (0.4 * xx).astype(np.float32),
        "dy": np.zeros((8, 8), np.float32),
        "max_shift": 3.0,
    }
    second = {
        "dx": np.zeros((8, 8), np.float32),
        "dy": (0.35 * yy).astype(np.float32),
        "max_shift": 3.0,
    }
    sequential = apply_residual(apply_residual(image, first), second)
    chained = apply_residual_chain(image, [first, second])
    composed = apply_residual(image, compose_residual(first, second))
    np.testing.assert_allclose(chained, sequential, equal_nan=True)
    finite = np.isfinite(sequential) & np.isfinite(composed)
    # 空间变化的第二步残差作用在第一步之后的像方，位移场直接相加会偏。
    assert float(np.nanmax(np.abs(sequential[finite] - composed[finite]))) > 1.0


def test_remaining_correction_returns_sequential_steps():
    ref = _texture(seed=31)
    neighbor = ref.copy()
    shifted = _shift_image(ref, 0, 2)
    corrections = estimate_remaining_correction(
        ref,
        {
            "550nm": ref,
            "720nm": neighbor,
            "750nm": shifted,
            "800nm": shifted.copy(),
            "850nm": shifted.copy(),
        },
        "550nm",
        (ref.shape[1], ref.shape[0]),
    )
    assert corrections
    assert all(isinstance(steps, list) and steps for steps in corrections.values())
    corrected = _apply_correction(shifted, corrections["750nm"])
    after = cv2_shift(neighbor, corrected)
    assert after < 0.8


def test_remaining_correction_moves_aligned_cluster_with_near_band():
    ref = _texture(seed=51)
    shifted = _shift_image(ref, 1, 0)
    corrections = estimate_remaining_correction(
        ref,
        {
            "550nm": ref,
            "720nm": shifted,
            "750nm": shifted.copy(),
            "800nm": shifted.copy(),
            "850nm": shifted.copy(),
        },
        "550nm",
        (ref.shape[1], ref.shape[0]),
    )
    assert {"720nm", "750nm", "800nm", "850nm"} <= set(corrections)
    corrected = {band: _apply_correction(shifted, corrections[band]) for band in ("720nm", "750nm", "800nm", "850nm")}
    for band in corrected:
        assert cv2_shift(ref, corrected[band]) < 0.6
    assert cv2_shift(corrected["720nm"], corrected["750nm"]) < 0.6
    assert cv2_shift(corrected["800nm"], corrected["850nm"]) < 0.6


def _shift_image_f(image: np.ndarray, dy: float, dx: float) -> np.ndarray:
    import cv2

    matrix = np.array([[1.0, 0.0, dx], [0.0, 1.0, dy]], np.float32)
    return cv2.warpAffine(
        image,
        matrix,
        (image.shape[1], image.shape[0]),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0,
    )


def test_official_band_grid_recovers_subpixel_shift():
    ref = _texture(size=1024, seed=61)
    shifted = _shift_image_f(ref, 0.0, 0.7)
    size = (ref.shape[1], ref.shape[0])
    before = _phase_pair_p95(ref, shifted, size)
    grid = _official_band_grid(ref, shifted, size)
    assert before is not None and before > 0.5
    assert grid is not None
    corrected = apply_residual(shifted, grid)
    after = _phase_pair_p95(ref, corrected, size)
    assert after is not None and after < 0.35


def test_remaining_correction_closes_official_window_gap():
    ref = _texture(size=1024, seed=62)
    shifted = _shift_image_f(ref, 0.0, 0.8)
    size = (ref.shape[1], ref.shape[0])
    corrections = estimate_remaining_correction(
        ref,
        {
            "550nm": ref,
            "800nm": shifted,
            "850nm": shifted.copy(),
        },
        "550nm",
        size,
    )
    assert {"800nm", "850nm"} <= set(corrections)
    corrected = {band: _apply_correction(shifted, corrections[band]) for band in ("800nm", "850nm")}
    assert _phase_pair_p95(ref, corrected["800nm"], size) <= 0.50
    assert _phase_pair_p95(ref, corrected["850nm"], size) <= 0.50
    assert _phase_pair_p95(corrected["800nm"], corrected["850nm"], size) <= 0.50


def test_sample_residual_matches_applied_resize():
    import cv2

    size = (64, 48)
    grid = {
        "dx": np.array(
            [
                [0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0],
                [0.5, 1.5, 2.5, 3.5, 4.5, 5.5, 6.5, 7.5],
                [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0],
                [1.5, 2.5, 3.5, 4.5, 5.5, 6.5, 7.5, 8.5],
            ],
            np.float32,
        ),
        "dy": np.zeros((4, 8), np.float32),
        "max_shift": 10.0,
    }
    applied = cv2.resize(grid["dx"], (size[0], size[1]), interpolation=cv2.INTER_LINEAR)
    points = np.array([[0.0, 0.0], [63.0, 47.0], [20.0, 10.0]], np.float32)
    sampled = sample_residual(points, grid, size)
    for (x, y), got in zip(points, sampled):
        assert got[0] == pytest.approx(float(applied[int(y), int(x)]), abs=1e-4)


def test_cluster_residual_recovers_six_pixel_agreeing_shift():
    import cv2

    ref = _texture(seed=71)
    shifted = _shift_image(ref, 0, 6)
    grid, members = estimate_cluster_residual(
        ref,
        {"550nm": ref, "750nm": shifted, "800nm": shifted.copy(), "850nm": shifted.copy()},
        "550nm",
        (ref.shape[1], ref.shape[0]),
    )
    assert grid is not None
    assert set(members) == {"750nm", "800nm", "850nm"}
    corrected = apply_residual(shifted, grid)
    after = cv2.phaseCorrelate(ref, np.nan_to_num(corrected, nan=0.0))[0]
    assert float(np.hypot(*after)) < 1.5


def test_remaining_correction_fixes_local_shift_when_official_p95_is_low():
    import cv2

    ref = _texture(size=1024, seed=72)
    shifted = ref.copy()
    # 只有局部错开 6 像素。384 窗口 P95 可能仍低于 0.5，但 128 窗口应抓住并纠正。
    shifted[640:896, 640:896] = ref[640:896, 634:890]
    size = (ref.shape[1], ref.shape[0])
    before_p95 = _phase_pair_p95(ref, shifted, size)
    corrections = estimate_remaining_correction(
        ref,
        {"450nm": shifted, "550nm": ref, "650nm": ref.copy()},
        "550nm",
        size,
    )
    assert "450nm" in corrections
    corrected = _apply_correction(shifted, corrections["450nm"])
    patch = (slice(680, 860), slice(680, 860))
    before = cv2.phaseCorrelate(ref[patch], shifted[patch])[0]
    after = cv2.phaseCorrelate(ref[patch], np.nan_to_num(corrected[patch], nan=0.0))[0]
    assert float(np.hypot(*before)) > 4.0
    assert float(np.hypot(*after)) < 2.0
    # 局部 6 像素错位仍可能把 384 窗口 P95 抬高；这里只要求局部被纠正。
    assert before_p95 is None or before_p95 > 0.5


def test_color_local_residual_recovers_shift_left_by_weak_global_grid():
    import cv2

    from ms_mosaic.band_refinement import refine_color_local_residual

    color = _texture(size=768, seed=73)
    warped = color.copy()
    warped[384:640, 384:640] = color[384:640, 372:628]
    size = (color.shape[1], color.shape[0])
    weak = {
        "dx": np.zeros((8, 8), np.float32),
        "dy": np.zeros((8, 8), np.float32),
        "max_shift": 10.0,
    }
    grid = refine_color_local_residual(color, warped, weak, size)
    assert grid is not None
    corrected = _apply_correction(warped, grid)
    patch = (slice(420, 600), slice(420, 600))
    before = cv2.phaseCorrelate(color[patch], warped[patch])[0]
    after = cv2.phaseCorrelate(color[patch], np.nan_to_num(corrected[patch], nan=0.0))[0]
    assert float(np.hypot(*before)) > 8.0
    assert float(np.hypot(*after)) < 2.5
    from ms_mosaic.band_refinement import _small_window_report

    before_report = _small_window_report(color, warped, size)
    after_report = _small_window_report(color, corrected, size)
    assert after_report["confirmed_over_2px"] < before_report["confirmed_over_2px"]
    assert after_report["confirmed_over_2px"] == 0


def test_residual_chain_flattens_nested_color_and_cluster_steps():
    image = _texture(size=256, seed=75)
    first = {"dx": np.full((6, 6), 1.0, np.float32), "dy": np.zeros((6, 6), np.float32), "max_shift": 3.0}
    second = {"dx": np.zeros((6, 6), np.float32), "dy": np.full((6, 6), 0.5, np.float32), "max_shift": 3.0}
    nested = apply_residual_chain(image, [first, [second]])
    sequential = apply_residual_chain(image, [first, second])
    np.testing.assert_allclose(nested, sequential, equal_nan=True)


def test_compose_residual_chain_matches_sequential_on_constant_shift():
    from ms_mosaic.band_refinement import compose_residual_chain

    image = _texture(size=256, seed=74)
    first = {"dx": np.full((6, 6), 1.0, np.float32), "dy": np.zeros((6, 6), np.float32), "max_shift": 3.0}
    second = {"dx": np.zeros((6, 6), np.float32), "dy": np.full((6, 6), 0.5, np.float32), "max_shift": 3.0}
    sequential = apply_residual_chain(image, [first, second])
    composed = apply_residual(image, compose_residual_chain([first, second]))
    finite = np.isfinite(sequential) & np.isfinite(composed)
    assert float(np.nanmax(np.abs(sequential[finite] - composed[finite]))) < 1.5


def test_compose_residual_adds_two_grids():
    base = {"dx": np.full((4, 4), 1.0, np.float32), "dy": np.zeros((4, 4), np.float32), "max_shift": 10.0}
    extra = {"dx": np.full((2, 2), 0.5, np.float32), "dy": np.full((2, 2), -0.25, np.float32), "max_shift": 3.0}
    merged = compose_residual(base, extra)
    assert merged is not None
    assert merged["dx"].shape == (4, 4)
    assert abs(float(np.median(merged["dx"])) - 1.5) < 0.05
    assert abs(float(np.median(merged["dy"])) + 0.25) < 0.05


def test_source_windows_use_denser_step_than_mosaic_qa():
    from ms_mosaic.band_alignment_qa import _window_origins
    from ms_mosaic.band_refinement import LOCAL_WINDOW_STEP, _small_window_report

    half = _window_origins(512, 512, 128)
    dense = _window_origins(512, 512, 128, LOCAL_WINDOW_STEP)
    assert (32, 0) in dense
    assert (32, 0) not in half
    assert len(dense) > len(half)
    ref = _texture(size=512, seed=80)
    report = _small_window_report(ref, ref, (512, 512))
    assert report["count"] > len(half)


def test_color_local_correction_starts_when_only_reverse_windows_confirm(monkeypatch):
    from ms_mosaic import band_refinement as br

    color = np.ones((32, 32), np.float32)
    src = np.ones((32, 32), np.float32)

    def fake_report(reference, image, size):
        if reference is color:
            return {"confirmed_over_2px": 0, "max_confirmed_px": 0.0, "count": 4, "p95": 0.2}
        return {"confirmed_over_2px": 1, "max_confirmed_px": 8.0, "count": 4, "p95": 0.2}

    monkeypatch.setattr(br, "_small_window_report", fake_report)
    assert br._needs_local_correction(color, src, (32, 32)) is False
    assert br._needs_local_correction(color, src, (32, 32), either_direction=True) is True


def test_local_residual_rejects_shift_that_only_hides_confirmed_windows():
    from ms_mosaic.band_refinement import _report_improved

    before = {"confirmed_over_2px": 2, "max_confirmed_px": 12.0}
    after = {"confirmed_over_2px": 0, "max_confirmed_px": 0.0}
    assert _report_improved(before, after, before_track=12.0, after_track=18.0) is False
    assert _report_improved(before, after, before_track=12.0, after_track=1.2) is True


def test_low_response_confirmed_window_is_counted_and_sampled(monkeypatch):
    from ms_mosaic.band_alignment_qa import _phase_shift
    from ms_mosaic.band_refinement import _small_window_report, _window_shift_sample

    ref = _texture(size=256, seed=81)
    shifted = np.roll(ref, 8, axis=1)
    real_phase = _phase_shift

    def low_response_phase(a, b):
        dx, dy, _response = real_phase(a, b)
        return dx, dy, 0.16

    monkeypatch.setattr("ms_mosaic.band_alignment_qa._phase_shift", low_response_phase)
    report = _small_window_report(ref, shifted, (256, 256))
    assert report["confirmed_over_2px"] >= 1
    sample = _window_shift_sample(ref[32:160, 32:160], shifted[32:160, 32:160])
    assert sample is not None
    assert abs(sample[0]) > 2.0


def test_adjacent_local_shift_is_corrected_when_reference_windows_are_unconfirmed(monkeypatch):
    """相对参考的 128 窗口没有确认时，仍要收回邻对上已经确认的局部错位。"""
    import cv2

    from ms_mosaic import band_refinement as br

    ref = _texture(size=1024, seed=95)
    band750 = ref.copy()
    band800 = ref.copy()
    band800[700:860, 700:860] = ref[700:860, 697:857]
    size = (1024, 1024)
    real_needs = br._needs_local_correction

    def only_adjacent(reference, image, size, either_direction=False):
        if reference is ref or image is ref:
            return False
        return real_needs(reference, image, size, either_direction=either_direction)

    monkeypatch.setattr(br, "_needs_local_correction", only_adjacent)
    corrections = estimate_remaining_correction(
        ref,
        {"550nm": ref, "750nm": band750, "800nm": band800},
        "550nm",
        size,
    )
    assert "800nm" in corrections
    corrected = _apply_correction(band800, corrections["800nm"])
    before = _pair_window_report(band750, band800, size)
    after = _pair_window_report(band750, corrected, size)
    assert before["confirmed_over_2px"] > 0
    assert after["confirmed_over_2px"] == 0
    patch = (slice(720, 840), slice(720, 840))
    shift = cv2.phaseCorrelate(band750[patch], np.nan_to_num(corrected[patch], nan=0.0))[0]
    assert float(np.hypot(*shift)) < 1.5

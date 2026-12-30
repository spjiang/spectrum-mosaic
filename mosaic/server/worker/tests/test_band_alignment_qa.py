"""通道对齐质量检查：没有可靠证据时不能判为通过。"""

from pathlib import Path

import numpy as np
import pytest

rasterio = pytest.importorskip("rasterio")
from rasterio.transform import from_origin

from ms_mosaic.band_alignment_qa import (
    _window_origins,
    check_channel_alignment,
    compare_source_maps,
    is_confirmed_shift,
    plan_comparisons,
)


def _texture(seed: int, size: int = 512) -> np.ndarray:
    import cv2

    rng = np.random.default_rng(seed)
    image = rng.random((size, size)).astype(np.float32)
    image = cv2.GaussianBlur(image, (0, 0), 1.6)
    for _ in range(80):
        x, y = rng.integers(0, size, size=2)
        cv2.circle(image, (int(x), int(y)), int(rng.integers(4, 16)), float(rng.random()), -1)
    return (image * 40000 + 1000).astype(np.uint16)


def _write(path: Path, data: np.ndarray, *, count: int = 1) -> None:
    transform = from_origin(500000.0, 4000000.0, 0.05, 0.05)
    profile = {
        "driver": "GTiff",
        "height": data.shape[-2],
        "width": data.shape[-1],
        "count": count,
        "dtype": data.dtype,
        "crs": "EPSG:32650",
        "transform": transform,
    }
    with rasterio.open(path, "w", **profile) as ds:
        if count == 1:
            ds.write(data, 1)
        else:
            ds.write(data)


def test_plan_comparisons_connects_every_band_without_550nm():
    pairs = plan_comparisons(["Color", "560nm", "840nm"])
    names = {f"{a} vs {b}" for a, b in pairs}
    assert "840nm vs 560nm" in names or "560nm vs 840nm" in names
    assert any(item[0] == "Color" for item in pairs)


def test_plan_comparisons_covers_isolated_nir_pair():
    pairs = plan_comparisons(["550nm", "800nm", "850nm"])
    covered = {band for pair in pairs for band in pair}
    assert {"550nm", "800nm", "850nm"} <= covered
    assert ("800nm", "550nm") in pairs or ("550nm", "800nm") in pairs
    assert ("850nm", "550nm") in pairs or ("550nm", "850nm") in pairs


def test_missing_550nm_is_not_skipped(tmp_path):
    base = _texture(1)
    _write(tmp_path / "a.tif", base)
    _write(tmp_path / "b.tif", base)
    report = check_channel_alignment({"560nm": tmp_path / "a.tif", "840nm": tmp_path / "b.tif"})
    assert report["status"] != "skipped"
    assert report["comparisons"]


def test_no_comparison_cannot_pass(tmp_path):
    _write(tmp_path / "only.tif", _texture(2))
    report = check_channel_alignment({"550nm": tmp_path / "only.tif"})
    assert report["status"] in {"insufficient_evidence", "not_applicable"}
    assert report["status"] != "passed"


def test_zero_measurable_windows_cannot_pass(tmp_path):
    blank = np.zeros((512, 512), np.uint16)
    _write(tmp_path / "a.tif", blank)
    _write(tmp_path / "b.tif", blank)
    report = check_channel_alignment({"550nm": tmp_path / "a.tif", "650nm": tmp_path / "b.tif"})
    assert report["status"] != "passed"
    assert report["status"] == "insufficient_evidence"


def test_aligned_bands_can_pass(tmp_path):
    base = _texture(3)
    _write(tmp_path / "ref.tif", base)
    _write(tmp_path / "band.tif", base)
    report = check_channel_alignment({"550nm": tmp_path / "ref.tif", "650nm": tmp_path / "band.tif"})
    assert report["status"] == "passed"
    stats = next(iter(report["comparisons"].values()))
    assert stats["count"] > 0
    assert stats["p95"] is not None and stats["p95"] <= 0.5


def test_shifted_band_fails(tmp_path):
    base = _texture(4)
    shifted = np.roll(base, 4, axis=1)
    _write(tmp_path / "ref.tif", base)
    _write(tmp_path / "band.tif", shifted)
    report = check_channel_alignment({"550nm": tmp_path / "ref.tif", "650nm": tmp_path / "band.tif"})
    assert report["status"] == "failed"


def test_color_only_is_not_applicable(tmp_path):
    rgb = np.dstack([_texture(5)] * 3).transpose(2, 0, 1).astype(np.uint8)
    _write(tmp_path / "color.tif", rgb, count=3)
    report = check_channel_alignment({"Color": tmp_path / "color.tif"})
    assert report["status"] == "not_applicable"


def test_saturated_windows_do_not_create_false_failure(tmp_path):
    base = np.full((512, 512), 65000, np.uint16)
    base[::17, ::19] = 64000
    shifted = np.roll(base, 6, axis=1)
    _write(tmp_path / "ref.tif", base)
    _write(tmp_path / "band.tif", shifted)
    report = check_channel_alignment({"550nm": tmp_path / "ref.tif", "750nm": tmp_path / "band.tif"})
    assert report["status"] != "failed"


def test_color_misalignment_is_included_in_status(tmp_path):
    base = _texture(6)
    rgb = np.dstack([base] * 3).transpose(2, 0, 1)
    rgb = np.clip(rgb / 256, 0, 255).astype(np.uint8)
    shifted = np.roll(rgb, 5, axis=2)
    _write(tmp_path / "ms.tif", base)
    _write(tmp_path / "color.tif", shifted, count=3)
    report = check_channel_alignment({"550nm": tmp_path / "ms.tif", "Color": tmp_path / "color.tif"})
    assert report["status"] == "failed"
    color = report["comparisons"]["Color vs 550nm"]
    assert color["included_in_status"] is True


def test_feature_agreement_confirms_large_shift_when_ncc_score_is_moderate():
    item = {
        "phase_shift_px": 7.7,
        "phase_dx": 5.8,
        "phase_dy": -5.0,
        "ncc_shift_px": 7.81,
        "ncc_dx": 6.0,
        "ncc_dy": -5.0,
        "ncc_score": 0.366,
        "feature_shift_px": 7.6,
        "feature_matches": 630,
    }
    assert is_confirmed_shift(item) is True


def test_small_window_confirmed_shift_fails_status(tmp_path):
    base = _texture(7, size=512)
    shifted = base.copy()
    # 只在局部错开，384 窗口平均后可能看不出来，128 窗口应抓住
    shifted[40:168, 40:168] = np.roll(base[40:168, 40:168], 4, axis=1)
    _write(tmp_path / "ref.tif", base)
    _write(tmp_path / "band.tif", shifted)
    report = check_channel_alignment({"550nm": tmp_path / "ref.tif", "650nm": tmp_path / "band.tif"})
    assert report["status"] == "failed"
    assert report.get("small_window_px") == 128


def test_low_measurable_ratio_cannot_pass(tmp_path):
    blank = np.zeros((512, 512), np.uint16)
    textured = _texture(8)
    mixed = blank.copy()
    mixed[:180, :180] = textured[:180, :180]
    _write(tmp_path / "ref.tif", mixed)
    _write(tmp_path / "band.tif", mixed)
    report = check_channel_alignment({"550nm": tmp_path / "ref.tif", "750nm": tmp_path / "band.tif"})
    assert report["status"] != "passed"


def test_source_maps_report_mismatch_ratio():
    ref = np.array([[1, 1, 2], [2, -1, 3]], np.int32)
    same = ref.copy()
    stats = compare_source_maps(ref, same)
    assert stats["compared_pixels"] == 5
    assert stats["mismatch_pixels"] == 0
    assert stats["mismatch_ratio"] == 0.0
    other = ref.copy()
    other[0, 0] = 9
    other[1, 0] = 8
    stats = compare_source_maps(ref, other)
    assert stats["mismatch_pixels"] == 2
    assert stats["mismatch_ratio"] == 0.4


def test_insufficient_coverage_windows_are_reported_not_counted_as_pass(tmp_path):
    base = _texture(9, size=512)
    edge = base.copy()
    edge[:220, :] = 0
    _write(tmp_path / "ref.tif", base)
    _write(tmp_path / "band.tif", edge)
    report = check_channel_alignment({"550nm": tmp_path / "ref.tif", "650nm": tmp_path / "band.tif"})
    stats = report["comparisons"]["650nm vs 550nm"]
    assert stats["insufficient_coverage_windows"] > 0
    assert report.get("insufficient_coverage_reported") is True


def test_channel_fringe_check_is_included(tmp_path):
    base = _texture(10, size=512)
    shifted = np.roll(base, 3, axis=1)
    _write(tmp_path / "ref.tif", base)
    _write(tmp_path / "band.tif", shifted)
    report = check_channel_alignment({"550nm": tmp_path / "ref.tif", "650nm": tmp_path / "band.tif"})
    assert "fringe" in report
    assert report["fringe"]["650nm vs 550nm"]["edge_shift_px"] > 1.0
    assert report["status"] == "failed"


def test_small_window_engineering_limits_are_enforced(tmp_path):
    base = _texture(11, size=512)
    shifted = np.roll(base, 1, axis=1)
    _write(tmp_path / "ref.tif", base)
    _write(tmp_path / "band.tif", shifted)
    report = check_channel_alignment({"550nm": tmp_path / "ref.tif", "650nm": tmp_path / "band.tif"})
    small = report["small_comparisons"]["650nm vs 550nm"]
    assert small["p95"] is not None and small["p95"] > 0.5
    assert report["status"] in {"failed", "warning"}
    assert any("小窗口超过工程门槛" in item for item in (report.get("warning_comparisons") or []) + (report.get("failed_comparisons") or []))


def test_mosaic_qa_windows_keep_half_window_step():
    origins = _window_origins(512, 512, 128)
    assert (0, 0) in origins
    assert (64, 0) in origins
    assert (32, 0) not in origins


def test_mosaic_small_windows_use_source_step(tmp_path, monkeypatch):
    """成果 128 小窗口必须与源片检查一样用步长 32，不能漏掉半步上的确认错位。"""
    seen = []
    real = _window_origins

    def spy(height, width, size, step=None):
        seen.append((size, step))
        return real(height, width, size, step)

    monkeypatch.setattr("ms_mosaic.band_alignment_qa._window_origins", spy)
    base = _texture(62, size=512)
    _write(tmp_path / "ref.tif", base)
    _write(tmp_path / "band.tif", base)
    check_channel_alignment({"550nm": tmp_path / "ref.tif", "650nm": tmp_path / "band.tif"})
    assert (128, 32) in seen


def test_large_shift_requires_feature_magnitude_agreement():
    item = {
        "phase_shift_px": 26.8,
        "phase_dx": 0.0,
        "phase_dy": 26.8,
        "ncc_shift_px": 27.46,
        "ncc_dx": 0.0,
        "ncc_dy": 27.0,
        "ncc_score": 0.49,
        "feature_shift_px": 2.64,
        "feature_matches": 102,
    }
    assert is_confirmed_shift(item) is False


def test_low_phase_response_can_still_confirm_when_ncc_and_features_agree():
    item = {
        "phase_shift_px": 10.58,
        "phase_dx": 8.0,
        "phase_dy": 6.9,
        "ncc_shift_px": 11.0,
        "ncc_dx": 8.0,
        "ncc_dy": 7.5,
        "ncc_score": 0.57,
        "feature_shift_px": 10.8,
        "feature_matches": 59,
        "phase_response": 0.168,
    }
    assert is_confirmed_shift(item) is True


def test_low_ncc_score_without_feature_agreement_is_not_confirmed():
    item = {
        "phase_shift_px": 8.0,
        "phase_dx": 0.0,
        "phase_dy": 8.0,
        "ncc_shift_px": 1.0,
        "ncc_dx": 0.0,
        "ncc_dy": 1.0,
        "ncc_score": 0.36,
        "feature_shift_px": 0.4,
        "feature_matches": 80,
    }
    assert is_confirmed_shift(item) is False


def test_reversed_contrast_is_annotated_without_changing_confirmation(tmp_path):
    """反差翻转只做标注。确认数量和质检结论仍按原规则，不因标注放宽。"""
    import cv2
    import rasterio
    from rasterio.transform import from_origin

    from ms_mosaic.band_alignment_qa import check_channel_alignment

    rng = np.random.default_rng(5)
    base = cv2.GaussianBlur(rng.random((512, 512)).astype(np.float32), (0, 0), 1.6)
    for _ in range(80):
        x, y = rng.integers(0, 512, size=2)
        cv2.circle(base, (int(x), int(y)), int(rng.integers(4, 16)), float(rng.random()), -1)
    images = {
        "550nm": base * 40000 + 1000,
        "650nm": np.roll(base, 4, axis=1) * 40000 + 1000,
        "850nm": 42000 - (np.roll(base, 4, axis=1) * 40000 + 1000),
    }
    files = {}
    for band, image in images.items():
        files[band] = tmp_path / f"{band}.tif"
        with rasterio.open(files[band], "w", driver="GTiff", width=512, height=512, count=1, dtype="uint16", crs="EPSG:32650", transform=from_origin(0, 0, 1, 1)) as ds:
            ds.write(np.clip(image, 1, 65535).astype(np.uint16), 1)
    report = check_channel_alignment(files)
    same = report["small_comparisons"]["650nm vs 550nm"]
    flipped = report["small_comparisons"]["850nm vs 550nm"]
    assert report["status"] == "failed"
    assert flipped["confirmed_over_2px"] > 0
    assert flipped["confirmed_contrast_reversed"] == flipped["confirmed_over_2px"]
    assert same["confirmed_over_2px"] > 0
    assert same["confirmed_contrast_reversed"] == 0
    assert "850nm vs 550nm 小窗口确认超过 2 px" in report["failed_comparisons"]


def _r8_window(band: str, col: int, row: int, size: int = 128) -> np.ndarray:
    from ms_mosaic.band_alignment_qa import _read_window

    group = {"Color": 0, "550nm": 2, "650nm": 3, "720nm": 4, "800nm": 6, "850nm": 7}[band]
    path = Path("/data/output/runs/s810_quality_fix_20261227_r8/拼图结果") / f"Orthomosaic_pix_surf_group{group}.tif"
    if not path.is_file():
        pytest.skip("缺少 r8 成果窗口")
    with rasterio.open(path) as ds:
        return _read_window(ds, col, row, size)


def test_partial_saturation_windows_are_not_confirmed_when_unsaturated_pixels_align(tmp_path):
    """局部饱和不能把已经对齐的未饱和像元报成确认错位。门槛仍是 2 px。"""
    cases = [
        ("850nm", "550nm", 7872, 1920),
        ("720nm", "650nm", 6976, 8064),
    ]
    files = {}
    for band, ref, col, row in cases:
        band_img = _r8_window(band, col, row)
        ref_img = _r8_window(ref, col, row)
        sat = float(((band_img >= 65534) | (ref_img >= 65534)).mean())
        assert sat > 0.30
        _write(tmp_path / f"{ref}.tif", ref_img.astype(np.uint16))
        _write(tmp_path / f"{band}.tif", band_img.astype(np.uint16))
        report = check_channel_alignment({ref: tmp_path / f"{ref}.tif", band: tmp_path / f"{band}.tif"})
        stats = report["comparisons"][f"{band} vs {ref}"]
        assert stats["confirmed_over_2px"] == 0


def test_partial_saturation_does_not_hide_real_shift(tmp_path):
    base = _texture(21)
    shifted = np.roll(base, 4, axis=1)
    sat = shifted >= np.quantile(shifted, 0.90)
    shifted = shifted.copy()
    shifted[sat] = 65535
    _write(tmp_path / "ref.tif", base)
    _write(tmp_path / "band.tif", shifted)
    report = check_channel_alignment({"550nm": tmp_path / "ref.tif", "650nm": tmp_path / "band.tif"})
    assert report["status"] == "failed"
    assert report["comparisons"]["650nm vs 550nm"]["confirmed_over_2px"] > 0


def test_near_half_unsaturated_windows_still_detect_real_shift(tmp_path):
    """未饱和像元略低于一半时，仍要测出真实错位。桥面近红外窗口实测约 0.47。"""
    base = _texture(41)
    shifted = np.roll(base, 3, axis=1)
    sat = shifted >= np.quantile(shifted, 0.48)
    shifted = shifted.copy()
    shifted[sat] = 65535
    unsat = float((shifted < 65534).mean())
    assert 0.40 <= unsat < 0.50
    _write(tmp_path / "ref.tif", base)
    _write(tmp_path / "band.tif", shifted)
    report = check_channel_alignment({"550nm": tmp_path / "ref.tif", "750nm": tmp_path / "band.tif"})
    stats = report["comparisons"]["750nm vs 550nm"]
    assert stats["confirmed_over_2px"] > 0
    assert report["status"] == "failed"


def test_majority_saturated_windows_are_insufficient_not_alignment_evidence(tmp_path):
    """未饱和像元明显不足时，窗口不能作为通道对齐证据。"""
    base = _texture(31)
    sat = base >= np.quantile(base, 0.30)
    washed = base.copy()
    washed[sat] = 65535
    _write(tmp_path / "ref.tif", washed)
    _write(tmp_path / "band.tif", washed)
    report = check_channel_alignment({"550nm": tmp_path / "ref.tif", "750nm": tmp_path / "band.tif"})
    stats = report["comparisons"]["750nm vs 550nm"]
    assert stats["confirmed_over_2px"] == 0
    assert stats["insufficient_coverage_windows"] > 0
    assert stats["count"] == 0


def _r8_color_rgb(col: int, row: int, size: int = 128) -> np.ndarray:
    from rasterio.windows import Window

    path = Path("/data/output/runs/s810_quality_fix_20261227_r8/拼图结果/Orthomosaic_pix_surf_group0.tif")
    if not path.is_file():
        pytest.skip("缺少 r8 成果窗口")
    with rasterio.open(path) as ds:
        return ds.read(window=Window(col, row, size, size))


def test_color_windows_are_not_confirmed_when_zero_shift_correlates_better(tmp_path):
    """梯度峰超过 2 px、但带符号相关在零位移更好时，不能记为确认错位。门槛仍是 2 px。"""
    cases = [(4096, 5696), (3840, 11008), (3904, 11008), (3520, 11136)]
    for col, row in cases:
        color = _r8_color_rgb(col, row)
        ref = _r8_window("550nm", col, row)
        _write(tmp_path / "ref.tif", ref.astype(np.uint16))
        _write(tmp_path / "color.tif", color, count=color.shape[0])
        report = check_channel_alignment({"550nm": tmp_path / "ref.tif", "Color": tmp_path / "color.tif"})
        stats = report["comparisons"]["Color vs 550nm"]
        assert stats["confirmed_over_2px"] == 0


def test_real_shift_still_confirms_when_signed_correlation_improves(tmp_path):
    base = _texture(41)
    shifted = np.roll(base, 4, axis=1)
    _write(tmp_path / "ref.tif", base)
    _write(tmp_path / "band.tif", shifted)
    report = check_channel_alignment({"550nm": tmp_path / "ref.tif", "650nm": tmp_path / "band.tif"})
    assert report["status"] == "failed"
    assert report["comparisons"]["650nm vs 550nm"]["confirmed_over_2px"] > 0


def test_low_response_windows_can_still_confirm_large_shift(tmp_path, monkeypatch):
    """成果质检不能因为相位响应低于 0.25 就丢掉互相关和特征点已经确认的大偏差。"""
    from ms_mosaic.band_alignment_qa import _phase_shift

    base = _texture(51)
    shifted = np.roll(base, 4, axis=1)
    real_phase = _phase_shift

    def low_response_phase(a, b):
        dx, dy, _response = real_phase(a, b)
        return dx, dy, 0.16

    monkeypatch.setattr("ms_mosaic.band_alignment_qa._phase_shift", low_response_phase)
    _write(tmp_path / "ref.tif", base)
    _write(tmp_path / "band.tif", shifted)
    report = check_channel_alignment({"550nm": tmp_path / "ref.tif", "650nm": tmp_path / "band.tif"})
    stats = report["comparisons"]["650nm vs 550nm"]
    assert stats["confirmed_over_2px"] > 0
    assert report["status"] == "failed"


def test_small_window_qa_detects_shift_between_half_window_origins(tmp_path):
    """局部错位如果只落在步长 64 的空档里，步长 32 的成果质检仍要抓住。"""
    base = _texture(61, size=512)
    shifted = base.copy()
    shifted[160:288, 160:288] = base[160:288, 156:284]
    _write(tmp_path / "ref.tif", base)
    _write(tmp_path / "band.tif", shifted)
    report = check_channel_alignment({"550nm": tmp_path / "ref.tif", "650nm": tmp_path / "band.tif"})
    small = report["small_comparisons"]["650nm vs 550nm"]
    confirmed = {(item["col"], item["row"]) for item in small.get("review_windows") or [] if item.get("confirmed")}
    assert small["confirmed_over_2px"] > 0
    assert any(col % 64 == 32 or row % 64 == 32 for col, row in confirmed)


def test_partial_coverage_edge_window_with_real_shift_is_measured(tmp_path):
    """边缘窗口有效像元在一半到八成之间时，仍要抓住真实错位，不能直接跳过。"""
    base = _texture(71, size=128)
    shifted = np.roll(base, 4, axis=1)
    base[:40, :] = 0
    shifted[:40, :] = 0
    _write(tmp_path / "ref.tif", base)
    _write(tmp_path / "band.tif", shifted)
    report = check_channel_alignment({"550nm": tmp_path / "ref.tif", "650nm": tmp_path / "band.tif"})
    small = report["small_comparisons"]["650nm vs 550nm"]
    assert small["insufficient_coverage_windows"] == 0
    assert small["confirmed_over_2px"] > 0
    assert report["status"] == "failed"


def _shot19_bridge_pair() -> tuple[np.ndarray, np.ndarray]:
    root = Path("/data/output/runs/s810_replay/fixtures")
    ref_path = root / "shot19_720nm_1808_1196.npy"
    band_path = root / "shot19_750nm_1808_1196.npy"
    if not ref_path.is_file() or not band_path.is_file():
        pytest.skip("缺少曝光 19 桥面源片窗口")
    return np.load(ref_path), np.load(band_path)


def test_saturated_bridge_window_still_confirms_real_shift(tmp_path):
    """桥面饱和不能把未饱和栏杆上的真实约 5 px 错位藏住。确认规则和 2 px 门槛不变。"""
    from ms_mosaic.band_alignment_qa import unsaturated_pair_fraction

    ref, band = _shot19_bridge_pair()
    unsat = unsaturated_pair_fraction(band, ref)
    assert 0.40 <= unsat < 0.50
    _write(tmp_path / "720nm.tif", np.clip(ref, 0, 65535).astype(np.uint16))
    _write(tmp_path / "750nm.tif", np.clip(band, 0, 65535).astype(np.uint16))
    report = check_channel_alignment({"720nm": tmp_path / "720nm.tif", "750nm": tmp_path / "750nm.tif"})
    stats = report["comparisons"]["750nm vs 720nm"]
    assert stats["confirmed_over_2px"] > 0
    assert report["status"] == "failed"

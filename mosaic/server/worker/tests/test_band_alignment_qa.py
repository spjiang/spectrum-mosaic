"""通道对齐质量检查：没有可靠证据时不能判为通过。"""

from pathlib import Path

import numpy as np
import pytest

rasterio = pytest.importorskip("rasterio")
from rasterio.transform import from_origin

from ms_mosaic.band_alignment_qa import check_channel_alignment, is_confirmed_shift, plan_comparisons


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

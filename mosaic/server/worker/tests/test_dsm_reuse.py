"""DSM 复用：可信成果应原样读取，不能再次去尖或改写高程。"""

import numpy as np

from ms_mosaic.dsm import Dsm, complete_dsm_coverage, load_reused_dsm, write_geotiff
from ms_mosaic.grid import Grid


def _grid(n: int = 40, gsd: float = 1.0) -> Grid:
    from rasterio.transform import from_origin

    return Grid(from_origin(0.0, float(n), gsd, gsd), n, n, "EPSG:32650")


def test_trusted_reuse_keeps_original_elevations(tmp_path):
    grid = _grid()
    z = np.full(grid.shape, 1760.0, np.float32)
    z[10, 10] = 1788.0  # 已交付成果中的局部高点，复用时不得再次剔除
    z[0, 0] = np.nan
    path = write_geotiff(Dsm(grid, z, {"reused": "source"}), tmp_path / "DSM.tif")
    loaded, quality = load_reused_dsm(path, trusted=True)
    assert loaded.grid.width == grid.width
    assert loaded.grid.height == grid.height
    assert str(loaded.grid.crs) == str(grid.crs)
    np.testing.assert_allclose(loaded.z[10, 10], 1788.0, atol=1e-4)
    assert np.isnan(loaded.z[0, 0])
    finite_src = np.isfinite(z)
    finite_dst = np.isfinite(loaded.z)
    assert np.array_equal(finite_src, finite_dst)
    assert quality["mode"] == "trusted"
    assert quality["changed_valid_pixels"] == 0
    assert quality["mask_changed_pixels"] == 0


def test_trusted_reuse_is_idempotent(tmp_path):
    grid = _grid()
    z = np.linspace(1700.0, 1800.0, grid.shape[0] * grid.shape[1], dtype=np.float32).reshape(grid.shape)
    z[5:8, 5:8] = np.nan
    path = write_geotiff(Dsm(grid, z, {}), tmp_path / "DSM.tif")
    first, _ = load_reused_dsm(path, trusted=True)
    again_path = write_geotiff(first, tmp_path / "DSM_again.tif")
    second, quality = load_reused_dsm(again_path, trusted=True)
    np.testing.assert_allclose(second.z, first.z, equal_nan=True, atol=1e-4)
    assert quality["changed_valid_pixels"] == 0


def test_external_reuse_does_not_modify_source(tmp_path):
    grid = _grid()
    z = np.full(grid.shape, 1760.0, np.float32)
    z[20, 20] = 1795.0
    path = write_geotiff(Dsm(grid, z, {}), tmp_path / "external.tif")
    before = path.read_bytes()
    coverage = np.ones(grid.shape, bool)
    loaded, quality = load_reused_dsm(
        path,
        trusted=False,
        coverage=coverage,
        ref_z=np.full(20, 1760.0),
    )
    assert path.read_bytes() == before
    assert quality["mode"] == "external"
    # 外部 DSM 的修复只发生在计算副本上。
    assert loaded.z.shape == z.shape
    processed = complete_dsm_coverage(z.astype(np.float64), grid, coverage, ref_z=np.full(20, 1760.0))
    assert processed.shape == z.shape

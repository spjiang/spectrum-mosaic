"""正射流式出图：落盘累加 + 条带写出，必须与整幅内存路径结果一致。

任务 #18 在 Color 正射 1510/1517 块被系统杀掉（exit -9）：2.1 亿像元的整幅累加与
归一化峰值约 13 GB。这里锁住「改成流式后成品不变」。
"""

from pathlib import Path

import numpy as np
import rasterio
from scipy.ndimage import distance_transform_edt

from ms_mosaic.compose import (
    BandRaster,
    TileRowRelease,
    _sweep_stale_scratch,
    choose_scratch_base,
    ms_parent_reserve_mb,
    write_band_product,
)
from ms_mosaic.dense import _sample_bilinear
from ms_mosaic.grid import Grid
from ms_mosaic.products import RGB_BAND, apply_coverage_mask, group_name, quantize, rgb_with_alpha

CRS = "EPSG:32650"


def _grid(h: int, w: int, gsd: float = 0.05) -> Grid:
    return Grid.from_bounds((674000.0, 2620000.0, 674000.0 + w * gsd, 2620000.0 + h * gsd), gsd, CRS)


def _rgb_mosaic(h: int, w: int, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    m = rng.uniform(1, 250, (3, h, w)).astype(np.float32)
    m[:, :5, :] = np.nan  # 外侧无数据
    m[:, 20:24, 10:13] = np.nan  # 内部小孔，应被最近像元补上
    m[:, 40:42, 30:31] = 0.0  # RGB 全 0 当未知
    m[:, -3:, -6:] = np.nan
    return m


def _old_path(mosaic: np.ndarray, band: str) -> np.ndarray:
    quantized, valid = quantize(mosaic, band)
    quantized, valid = apply_coverage_mask(quantized, valid, trim_m=0.0, gsd=0.05)
    if band == RGB_BAND:
        return rgb_with_alpha(quantized, valid)
    return quantized[:1]


def test_shared_fill_uses_the_same_source_pixel_for_every_band(tmp_path: Path):
    from ms_mosaic.compose import shared_fill_masks

    h, w = 32, 32
    grid = _grid(h, w)
    a = np.arange(h * w, dtype=np.float32).reshape(1, h, w) + 1.0
    b = a + 1000.0
    a[:, 10:14, 10:14] = np.nan
    b[:, 12:16, 12:16] = np.nan
    known, take = shared_fill_masks({"450nm": a, "550nm": b}, grid)
    assert not known[11, 11]
    assert not known[13, 13]
    assert take[11, 11] and take[13, 13]
    path_a = tmp_path / "a.tif"
    path_b = tmp_path / "b.tif"
    write_band_product(a, grid, "450nm", path_a, known_mask=known, take_mask=take)
    write_band_product(b, grid, "550nm", path_b, known_mask=known, take_mask=take)
    with rasterio.open(path_a) as ds:
        got_a = ds.read(1)
    with rasterio.open(path_b) as ds:
        got_b = ds.read(1)
    # 共同空洞里，两个波段必须从同一个邻近像元取值，不能各自找最近有效点
    assert got_a[11, 11] > 0 and got_b[11, 11] > 0
    src_a = int(got_a[11, 11]) - 1
    src_b = int(got_b[11, 11]) - 1001
    assert src_a == src_b


def test_shared_fill_includes_color_with_multispectral_bands(tmp_path: Path):
    from ms_mosaic.compose import shared_fill_masks

    h, w = 24, 24
    grid = _grid(h, w)
    ms = np.full((1, h, w), 10.0, np.float32)
    color = np.full((3, h, w), 20.0, np.float32)
    ms[:, 4:8, 4:8] = np.nan
    color[:, 6:10, 6:10] = np.nan
    known, take = shared_fill_masks({"550nm": ms, "Color": color}, grid)
    assert not known[5, 5]
    assert not known[8, 8]
    assert take[5, 5] and take[8, 8]


def test_stream_write_matches_whole_array_single_strip(tmp_path: Path):
    h, w = 64, 48
    grid = _grid(h, w)
    mosaic = _rgb_mosaic(h, w)
    path = tmp_path / group_name(RGB_BAND)
    write_band_product(mosaic, grid, RGB_BAND, path, strip_rows=h)
    with rasterio.open(path) as ds:
        got = ds.read()
    np.testing.assert_array_equal(got, _old_path(mosaic, RGB_BAND))


def test_stream_write_small_strips_same_mask_and_nearest_distance(tmp_path: Path, monkeypatch):
    """条带很小、补洞跨条带时：掩膜逐格一致，补进来的值来自全局最近的已知像元。"""
    monkeypatch.setattr("ms_mosaic.compose.INPAINT_MARGIN_ROWS", 1)
    h, w = 60, 50
    grid = _grid(h, w)
    # 多光谱：每格值唯一，可由填充值反推来源像元
    mosaic = (np.arange(h * w, dtype=np.float32).reshape(1, h, w) + 1.0)
    mosaic[:, 25:33, 10:30] = np.nan  # 跨好几个条带的内部空洞
    band = "450nm"
    path = tmp_path / group_name(band)
    write_band_product(mosaic, grid, band, path, strip_rows=4)
    with rasterio.open(path) as ds:
        got = ds.read(1).astype(np.int64)
    ref = _old_path(mosaic, band)[0].astype(np.int64)
    np.testing.assert_array_equal(got > 0, ref > 0)
    known = np.isfinite(mosaic[0])
    dist = distance_transform_edt(~known)
    hole = ~known & (ref > 0)
    src = got[hole] - 1
    sr, sc = src // w, src % w
    hr, hc = np.nonzero(hole)
    np.testing.assert_allclose(np.hypot(sr - hr, sc - hc), dist[hole])
    np.testing.assert_array_equal(got[known], ref[known])


def test_band_raster_matches_in_memory_accumulation(tmp_path: Path):
    h, w = 40, 30
    grid = _grid(h, w)
    rng = np.random.default_rng(3)
    raster = BandRaster(grid, 3, scratch_root=tmp_path)
    acc = np.zeros((3, h, w), np.float32)
    wsum = np.zeros((h, w), np.float32)
    for window in [(0, 0, 25, 20), (15, 10, 25, 20)]:
        r0, c0, rr, cc = window
        tile = rng.uniform(0, 255, (3, rr, cc)).astype(np.float32)
        tile[:, :2, :2] = np.nan
        wr = rng.uniform(0.1, 1.0, (rr, cc)).astype(np.float32)
        raster.add_tile(window, tile, np.zeros((rr, cc), np.int16), [7, 9], wr)
        finite = np.isfinite(tile).all(axis=0)
        wt = np.where(finite, wr, 0.0).astype(np.float32)
        acc[:, r0 : r0 + rr, c0 : c0 + cc] += np.nan_to_num(tile) * wt
        wsum[r0 : r0 + rr, c0 : c0 + cc] += wt
    want = np.where(wsum > 1e-6, acc / np.maximum(wsum, 1e-6), np.nan)
    np.testing.assert_allclose(raster.to_array(), want, rtol=1e-6, equal_nan=True)
    np.testing.assert_allclose(raster.strip(10, 20), want[:, 10:20], rtol=1e-6, equal_nan=True)
    assert raster.views == [7, 9]
    assert raster.labels.min() == -1 and raster.labels.max() == 0


def test_release_window_keeps_overlap_and_labels(tmp_path: Path):
    """退回已写的页之后，下一块重叠区仍按权重累加，标号也不丢。"""
    grid = _grid(48, 40)
    kept = BandRaster(grid, 1, scratch_root=tmp_path)
    dropped = BandRaster(grid, 1, scratch_root=tmp_path)
    rng = np.random.default_rng(5)
    windows = [(0, 0, 30, 24), (18, 12, 30, 24), (0, 16, 20, 24)]
    try:
        for i, window in enumerate(windows):
            _r0, _c0, rows, cols = window
            tile = rng.uniform(1, 200, (1, rows, cols)).astype(np.float32)
            labels = np.full((rows, cols), i, np.int16)
            weight = rng.uniform(0.2, 1.0, (rows, cols)).astype(np.float32)
            views = [10 + i, 30 + i]
            kept.add_tile(window, tile, labels, views, weight)
            dropped.add_tile(window, tile, labels, views, weight)
            dropped.release_window(window)
        np.testing.assert_allclose(dropped.to_array(), kept.to_array(), rtol=1e-6, equal_nan=True)
        assert np.array_equal(dropped.labels, kept.labels)
        assert dropped.views == kept.views
    finally:
        kept.close()
        dropped.close()


def test_parent_reserve_is_open_rows_when_pages_drop(monkeypatch):
    """能退页时只留几行块，不按 7 幅整图预留；退不了页时按整幅计。"""
    grid = _grid(8000, 8000)
    monkeypatch.setattr("ms_mosaic.compose._pages_can_be_dropped", lambda: True)
    hot = ms_parent_reserve_mb(grid, 7)
    assert hot < 2000
    monkeypatch.setattr("ms_mosaic.compose._pages_can_be_dropped", lambda: False)
    whole = ms_parent_reserve_mb(grid, 7)
    assert whole > 5000
    assert hot < whole


def test_tile_row_release_waits_for_the_whole_row():
    """同一行没交齐不退页；交齐后只退不再被相邻行改写的行。"""
    rel = TileRowRelease(100, 80, 40, 10)
    assert rel.add(0) == []
    assert rel.add(1) == [(0, 30)]
    assert rel.add(5) == []
    assert rel.add(4) == [(90, 100)]
    assert rel.add(2) == []
    assert rel.add(3) == [(30, 90)]


def test_row_release_matches_keeping_pages(tmp_path: Path):
    """按行退回后，乱序累加的结果与一直留在内存里相同。"""
    grid = _grid(100, 80)
    kept = BandRaster(grid, 1, scratch_root=tmp_path)
    dropped = BandRaster(grid, 1, scratch_root=tmp_path)
    rel = TileRowRelease(grid.height, grid.width, 40, 10)
    windows = list(grid.tiles(40, overlap=10))
    rng = np.random.default_rng(6)
    order = [4, 5, 0, 2, 1, 3]
    try:
        for index in order:
            window = windows[index]
            _r0, _c0, rows, cols = window
            tile = rng.uniform(1, 50, (1, rows, cols)).astype(np.float32)
            labels = np.full((rows, cols), index, np.int16)
            weight = rng.uniform(0.2, 1.0, (rows, cols)).astype(np.float32)
            views = [10 + index]
            kept.add_tile(window, tile, labels, views, weight)
            dropped.add_tile(window, tile, labels, views, weight)
            for row0, row1 in rel.add(index):
                dropped.release_rows(row0, row1)
        np.testing.assert_allclose(dropped.to_array(), kept.to_array(), rtol=1e-5, equal_nan=True)
        assert np.array_equal(dropped.labels, kept.labels)
    finally:
        kept.close()
        dropped.close()


def test_scratch_base_leaves_a_full_root(tmp_path: Path):
    tmp = tmp_path / "tmp"
    home = tmp_path / "home"
    assert choose_scratch_base(
        tmp, home, tmp_free=10 * 2**30, home_free=200 * 2**30, home_ok=True
    ) == home / "ms-scratch"
    assert choose_scratch_base(
        tmp, home, tmp_free=80 * 2**30, home_free=200 * 2**30, home_ok=True
    ) == tmp
    assert choose_scratch_base(
        tmp, home, tmp_free=10 * 2**30, home_free=20 * 2**30, home_ok=True
    ) == tmp


def test_tile_labels_are_global_view_indices(tmp_path: Path):
    """两块的局部第 0 张不是同一张影像，整幅标号必须记成 views 里的同一位置。"""
    grid = _grid(10, 20)
    raster = BandRaster(grid, 1, scratch_root=tmp_path)
    tile = np.ones((1, 10, 10), np.float32)
    wr = np.ones((10, 10), np.float32)
    raster.add_tile((0, 0, 10, 10), tile, np.ones((10, 10), np.int16), [7, 9], wr)
    raster.add_tile((0, 10, 10, 10), tile, np.zeros((10, 10), np.int16), [9, 11], wr)
    lab = raster.labels
    assert raster.views == [7, 9, 11]
    assert np.all(lab[:, :10] == 1)
    assert np.all(lab[:, 10:] == 1)
    raster.close()
    d = raster.dir
    raster.close()
    assert not d.exists()


def test_sweep_stale_scratch_removes_dead_pid_dirs(tmp_path: Path):
    dead = tmp_path / "999999_abc"
    dead.mkdir()
    alive = tmp_path / f"{1}_keep"  # pid 1 总是存在
    alive.mkdir()
    _sweep_stale_scratch(tmp_path)
    assert not dead.exists()
    assert alive.exists()


def test_native_dtype_sampling_matches_float32():
    """影像缓存不再转 float32：uint8/uint16 采样结果必须逐位相同。"""
    rng = np.random.default_rng(1)
    img8 = rng.integers(0, 256, (30, 40), dtype=np.uint8)
    img16 = rng.integers(0, 65536, (30, 40), dtype=np.uint16)
    u = rng.uniform(-1, 41, 500)
    v = rng.uniform(-1, 31, 500)
    for img in (img8, img16):
        a = _sample_bilinear(img, u, v)
        b = _sample_bilinear(img.astype(np.float32), u, v)
        assert a.dtype == b.dtype
        np.testing.assert_array_equal(a, b)

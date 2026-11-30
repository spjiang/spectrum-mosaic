"""显示用接缝过渡：立方体仍取离中线最近的航带，预览只在接缝附近混合亮度。"""

from __future__ import annotations

import numpy as np

from pb_mosaic.geom.footprint import StripGeometry
from pb_mosaic.geom.grid import OutputGrid
from pb_mosaic.geom.sensor import Sensor
from pb_mosaic.geom.strips import Strip
from pb_mosaic.mosaic.merge import DISPLAY_FEATHER_M, feather_rgb, select_coverage, strip_boxes


def test_feather_blends_only_near_the_seam() -> None:
    winner = np.full((1, 3, 4), 100, dtype=np.uint16)
    runner = np.full((1, 3, 4), 200, dtype=np.uint16)
    # 第 0 列正好在接缝上，第 1 列离开一半，第 2 列已经出了过渡带，第 3 列没有第二条航带
    gap = np.array([[0.0, DISPLAY_FEATHER_M / 2, DISPLAY_FEATHER_M, np.inf]], dtype=np.float32)
    out = feather_rgb(winner, runner, gap)
    assert out[0, 0, 0] == 150
    assert out[0, 0, 1] == 125
    assert out[0, 0, 2] == 100
    assert out[0, 0, 3] == 100


def test_feather_skips_nodata() -> None:
    winner = np.zeros((1, 3, 2), dtype=np.uint16)
    winner[0, :, 1] = 80
    runner = np.full((1, 3, 2), 40, dtype=np.uint16)
    runner[0, :, 1] = 0
    gap = np.zeros((1, 2), dtype=np.float32)
    out = feather_rgb(winner, runner, gap)
    # 胜者是空洞时不拿邻带去填；邻带是空洞时保持胜者
    assert out[0, 0, 0] == 0
    assert out[0, 0, 1] == 80


def _northbound(index: int, east_m: float, n: int = 30) -> StripGeometry:
    py = np.arange(n, dtype=np.float64)
    px = np.full(n, east_m)
    sensor = Sensor(samples=21, gsd_cross_m=1.0, center_px=10.0, sign=1, along_offset_m=0.0)
    strip = Strip(index, 0, n, 0.0, float(n - 1), 1.0, float(n))
    return StripGeometry(
        strip=strip,
        sensor=sensor,
        px=px,
        py=py,
        hx=np.zeros(n),
        hy=np.ones(n),
        step=np.ones(n),
    )


def test_second_strip_is_kept_beside_the_seam() -> None:
    # 两条北飞航带中线相距 8 米，幅宽约 21 米，接缝在东向 4 米
    geoms = [_northbound(0, 0.0), _northbound(1, 8.0)]
    grid = OutputGrid(epsg=32649, x0=-12.0, y0=30.0, gsd=1.0, width=32, height=30)
    cov = select_coverage(strip_boxes(geoms, grid), grid, 0, grid.height)
    # 列中心：x0 + (col + 0.5)。东向 4.5 米是第 16 列，更靠近东边那条航带
    col = 16
    row = 15
    assert cov.strip_id[row, col] == 1
    assert cov.line2[row, col] >= 0
    assert 0.5 < cov.gap_m[row, col] < DISPLAY_FEATHER_M
    # 再往东 3 米，第二条航带已经远到过渡带之外
    assert cov.gap_m[row, col + 3] >= DISPLAY_FEATHER_M
    # 只被西边航带盖住的地方不保留第二名
    only = 4
    assert cov.strip_id[row, only] == 0
    assert cov.line2[row, only] < 0

"""多光谱拼接线：参考波段图割一次，其余波段按曝光号沿用。影像相同则接缝逐格相同。"""

import numpy as np

from ms_mosaic.compose import (
    _seam_reference_index,
    labels_from_shot_map,
    mask_shared_saturation,
    raster_shot_map,
    transfer_seam_labels,
)
from ms_mosaic.ortho import WarpedStack
from ms_mosaic.seamline import optimal_labels


def _stack(views, pixels, scores):
    h, w = pixels.shape[-2:]
    return WarpedStack((0, 0, h, w), list(views), pixels, scores)


def test_transfer_keeps_the_same_shot_and_fills_holes():
    ref_labels = np.array([[0, 1], [-1, 0]], np.int16)
    ref_views = [10, 11]
    ref_shot = {10: 1, 11: 2}
    scores = np.array(
        [
            [[5.0, 1.0], [4.0, 0.2]],
            [[0.1, 3.0], [0.1, 0.1]],
        ],
        np.float32,
    )
    pixels = np.zeros((2, 1, 2, 2), np.float32)
    dst = _stack([20, 21], pixels, scores)
    out = transfer_seam_labels(ref_labels, ref_views, ref_shot, dst, {20: 1, 21: 2})
    # (0,0) 曝光 1 → 视角 0；(0,1) 曝光 2 → 视角 1
    # 参考没有来源的 (1,0) 用本波段最高分，仍是视角 0
    assert out.tolist() == [[0, 1], [0, 0]]


def test_missing_shot_uses_the_best_available_view():
    ref_labels = np.array([[0]], np.int16)
    scores = np.array([[[0.2]], [[4.0]]], np.float32)
    dst = _stack([30, 31], np.zeros((2, 1, 1, 1), np.float32), scores)
    out = transfer_seam_labels(ref_labels, [10], {10: 7}, dst, {30: 8, 31: 9})
    assert out.tolist() == [[1]]


def test_unmapped_shots_refuse_transfer():
    dst = _stack([20], np.zeros((1, 1, 1, 1), np.float32), np.ones((1, 1, 1), np.float32))
    assert transfer_seam_labels(np.zeros((1, 1), np.int16), [10], {}, dst, {20: 1}) is None


def test_reference_band_keeps_edited_550nm():
    dummy = _stack([1], np.zeros((1, 1, 1, 1), np.float32), np.ones((1, 1, 1), np.float32))
    prepared = [
        ("450nm", {}, [], dummy),
        ("550nm", {}, ["edited"], dummy),
        ("650nm", {}, [], dummy),
    ]
    # 人工圈定作用在参考拼接线，不能因为圈定就改选别的波段、让全图各自图割
    assert _seam_reference_index(prepared) == 1
    prepared[1] = ("550nm", {}, [], dummy)
    assert _seam_reference_index(prepared) == 1


def test_reference_band_without_550nm_uses_nearest_visible():
    dummy = _stack([1], np.zeros((1, 1, 1, 1), np.float32), np.ones((1, 1, 1), np.float32))
    prepared = [
        ("475nm", {}, [], dummy),
        ("560nm", {}, [], dummy),
        ("840nm", {}, [], dummy),
    ]
    assert _seam_reference_index(prepared) == 1


def _overlap_stack(views):
    """左视角盖住左侧，右视角盖住右侧，重叠带两边灰度一致，接缝应落在重叠带。"""
    h, w = 48, 64
    pixels = np.full((2, 1, h, w), np.nan, np.float32)
    scores = np.full((2, h, w), np.nan, np.float32)
    pixels[0, 0, :, :40] = 40
    pixels[1, 0, :, 24:] = 180
    pixels[0, 0, :, 24:40] = 90
    pixels[1, 0, :, 24:40] = 90
    scores[0, :, :40] = 1.0
    scores[1, :, 24:] = 0.8
    return _stack(views, pixels, scores)


def test_identical_images_keep_the_same_shot_seam():
    ref = _overlap_stack([10, 11])
    dst = _overlap_stack([20, 21])
    ref_labels = optimal_labels(ref)
    own = optimal_labels(dst)
    moved = transfer_seam_labels(ref_labels, ref.views, {10: 1, 11: 2}, dst, {20: 1, 21: 2})
    assert moved is not None
    ref_shot = np.array([1, 2], np.int16)[ref_labels]
    own_shot = np.array([1, 2], np.int16)[own]
    moved_shot = np.array([1, 2], np.int16)[moved]
    assert np.array_equal(moved_shot, ref_shot)
    assert np.array_equal(moved_shot, own_shot)
    assert (moved >= 0).all()


def test_labels_from_shot_map_keeps_the_same_shot():
    shot_map = np.array([[1, 2], [2, 1]], np.int32)
    scores = np.array(
        [
            [[5.0, 1.0], [4.0, 0.2]],
            [[0.1, 3.0], [0.1, 0.1]],
        ],
        np.float32,
    )
    stack = _stack([20, 21], np.zeros((2, 1, 2, 2), np.float32), scores)
    out = labels_from_shot_map(shot_map, stack, {20: 1, 21: 2})
    assert out.tolist() == [[0, 1], [1, 0]]


def test_transfer_does_not_keep_an_invalid_mapped_view():
    ref_labels = np.array([[0]], np.int16)
    scores = np.array([[[np.nan]], [[4.0]]], np.float32)
    pixels = np.array([[[[np.nan]]], [[[12.0]]]], np.float32)
    dst = _stack([20, 21], pixels, scores)
    out = transfer_seam_labels(ref_labels, [10], {10: 1}, dst, {20: 1, 21: 2})
    # 曝光 1 在本波段该像元无效，不能继续占用这个标号
    assert out.tolist() == [[1]]


def test_labels_from_shot_map_fills_missing_shot_with_best_view():
    shot_map = np.array([[7]], np.int32)
    scores = np.array([[[0.2]], [[4.0]]], np.float32)
    stack = _stack([30, 31], np.zeros((2, 1, 1, 1), np.float32), scores)
    out = labels_from_shot_map(shot_map, stack, {30: 8, 31: 9})
    assert out.tolist() == [[1]]


def test_raster_shot_map_converts_view_labels():
    class Raster:
        views = [10, 11]
        labels = np.array([[0, 1], [-1, 0]], np.int16)

    out = raster_shot_map(Raster(), {10: 3, 11: 8})
    assert out.tolist() == [[3, 8], [-1, 3]]


def test_shared_source_avoids_shot_saturated_on_another_band():
    """近红外饱和不能单独换源。参考波段未饱和时，整组改用各波段都未饱和的曝光。"""
    ref_pixels = np.array([[[[80.0, 80.0], [80.0, 80.0]]], [[[40.0, 40.0], [40.0, 40.0]]]], np.float32)
    ref_scores = np.array([[[5.0, 5.0], [5.0, 5.0]], [[1.0, 1.0], [1.0, 1.0]]], np.float32)
    nir_pixels = np.array([[[[65535.0, 65535.0], [65535.0, 65535.0]]], [[[1200.0, 1200.0], [1200.0, 1200.0]]]], np.float32)
    nir_scores = np.array([[[5.0, 5.0], [5.0, 5.0]], [[1.0, 1.0], [1.0, 1.0]]], np.float32)
    prepared = [
        ("550nm", {"shot_of": {10: 1, 11: 2}}, [], _stack([10, 11], ref_pixels, ref_scores)),
        ("750nm", {"shot_of": {20: 1, 21: 2}}, [], _stack([20, 21], nir_pixels, nir_scores)),
    ]
    masked = mask_shared_saturation(prepared)
    ref_labels = optimal_labels(masked[0][3])
    nir_labels = transfer_seam_labels(
        ref_labels,
        list(masked[0][3].views),
        {10: 1, 11: 2},
        masked[1][3],
        {20: 1, 21: 2},
    )
    assert ref_labels.tolist() == [[1, 1], [1, 1]]
    assert nir_labels.tolist() == [[1, 1], [1, 1]]
    # 所有曝光都饱和时，仍保留原来的有效视角，避免出洞。
    both_sat = np.array([[[[65535.0]]], [[[65535.0]]]], np.float32)
    fallback = mask_shared_saturation(
        [
            ("550nm", {"shot_of": {10: 1, 11: 2}}, [], _stack([10, 11], ref_pixels[:, :, :1, :1], ref_scores[:, :1, :1])),
            ("750nm", {"shot_of": {20: 1, 21: 2}}, [], _stack([20, 21], both_sat, nir_scores[:, :1, :1])),
        ]
    )
    assert np.isfinite(fallback[0][3].scores).all()
    assert np.isfinite(fallback[1][3].scores).all()


def test_shared_source_avoids_shot_invalid_on_another_band():
    """近红外无效不能单独换源。参考波段有效时，整组改用各波段都有效的曝光。"""
    ref_pixels = np.array([[[[80.0, 80.0], [80.0, 80.0]]], [[[40.0, 40.0], [40.0, 40.0]]]], np.float32)
    ref_scores = np.array([[[5.0, 5.0], [5.0, 5.0]], [[1.0, 1.0], [1.0, 1.0]]], np.float32)
    nir_pixels = np.array([[[[np.nan, np.nan], [np.nan, np.nan]]], [[[1200.0, 1200.0], [1200.0, 1200.0]]]], np.float32)
    nir_scores = np.array([[[np.nan, np.nan], [np.nan, np.nan]], [[1.0, 1.0], [1.0, 1.0]]], np.float32)
    prepared = [
        ("550nm", {"shot_of": {10: 1, 11: 2}}, [], _stack([10, 11], ref_pixels, ref_scores)),
        ("850nm", {"shot_of": {20: 1, 21: 2}}, [], _stack([20, 21], nir_pixels, nir_scores)),
    ]
    masked = mask_shared_saturation(prepared)
    ref_labels = optimal_labels(masked[0][3])
    nir_labels = transfer_seam_labels(
        ref_labels,
        list(masked[0][3].views),
        {10: 1, 11: 2},
        masked[1][3],
        {20: 1, 21: 2},
    )
    assert ref_labels.tolist() == [[1, 1], [1, 1]]
    assert nir_labels.tolist() == [[1, 1], [1, 1]]
    # 所有曝光在近红外都无效时，仍保留参考波段原来的有效视角，避免出洞。
    both_invalid = np.array([[[[np.nan]]], [[[np.nan]]]], np.float32)
    both_invalid_scores = np.array([[[np.nan]], [[np.nan]]], np.float32)
    fallback = mask_shared_saturation(
        [
            ("550nm", {"shot_of": {10: 1, 11: 2}}, [], _stack([10, 11], ref_pixels[:, :, :1, :1], ref_scores[:, :1, :1])),
            ("850nm", {"shot_of": {20: 1, 21: 2}}, [], _stack([20, 21], both_invalid, both_invalid_scores)),
        ]
    )
    assert np.isfinite(fallback[0][3].scores).all()


def test_shared_source_avoids_shot_missing_from_another_band():
    """某波段根本没有这次曝光时，参考波段也不能选它，否则该波段只能单独换源。"""
    ref_pixels = np.full((2, 1, 2, 2), 80.0, np.float32)
    ref_scores = np.stack([np.full((2, 2), 5.0), np.full((2, 2), 1.0)]).astype(np.float32)
    prepared = [
        ("550nm", {"shot_of": {10: 1, 11: 2}}, [], _stack([10, 11], ref_pixels, ref_scores)),
        ("850nm", {"shot_of": {21: 2}}, [], _stack([21], ref_pixels[1:], ref_scores[1:])),
    ]
    masked = mask_shared_saturation(prepared)
    assert optimal_labels(masked[0][3]).tolist() == [[1, 1], [1, 1]]
    # 没有其他共同曝光时保留原选择，不能出洞。
    only = [prepared[0], ("850nm", {"shot_of": {23: 3}}, [], _stack([23], ref_pixels[1:], ref_scores[1:]))]
    assert np.isfinite(mask_shared_saturation(only)[0][3].scores).all()


def test_seam_follows_the_band_where_exposures_differ():
    """550nm 看不出差异、近红外明显不同的地方不能下刀，否则合成图会出现整块伪彩。"""
    from ms_mosaic.compose import _shared_seam_companions

    h, w = 32, 64
    scores = np.stack([np.linspace(1.0, 0.0, w), np.linspace(0.0, 1.0, w)]).astype(np.float32)
    scores = np.repeat(scores[:, None, :], h, axis=1)
    ref = _stack([10, 11], np.full((2, 1, h, w), 3000.0, np.float32), scores)
    nir_pixels = np.full((2, 1, h, w), 2000.0, np.float32)
    nir_pixels[1] += 600.0
    nir_pixels[1, 0, :, 44:48] = 2000.0
    # 视角顺序与参考波段不同，必须按曝光号对齐。
    nir = _stack([21, 20], nir_pixels[::-1].copy(), scores[::-1].copy())
    prepared = [
        ("550nm", {"shot_of": {10: 1, 11: 2}}, [], ref),
        ("850nm", {"shot_of": {20: 1, 21: 2}}, [], nir),
    ]

    def cut(labels):
        return [int(np.flatnonzero(np.diff(row))[0]) for row in labels]

    assert all(28 <= c <= 35 for c in cut(optimal_labels(ref)))
    joint = optimal_labels(ref, companions=_shared_seam_companions(prepared, 0))
    assert all(43 <= c <= 47 for c in cut(joint))


def test_seam_without_companions_is_unchanged():
    ref = _overlap_stack([10, 11])
    assert np.array_equal(optimal_labels(ref), optimal_labels(ref, companions=[]))
    same = [ref.pixels[:, 0]]
    assert np.array_equal(optimal_labels(ref), optimal_labels(ref, companions=same))


def test_shared_source_avoids_moving_target_when_another_exposure_covers():
    """源片上各波段确认不一致的位置（行驶车辆）改用别的曝光；没有别的曝光时保留，不出洞。"""
    from ms_mosaic.compose import _avoid_masks

    pixels = np.full((2, 1, 2, 2), 80.0, np.float32)
    scores = np.stack([np.full((2, 2), 5.0), np.full((2, 2), 1.0)]).astype(np.float32)
    prepared = [
        ("550nm", {"shot_of": {10: 1, 11: 2}}, [], _stack([10, 11], pixels, scores)),
        ("850nm", {"shot_of": {20: 1, 21: 2}}, [], _stack([20, 21], pixels, scores)),
    ]
    # 曝光 1 的 4 个格网投到源片 x=10、200、10、200；(0,0)-(128,128) 被标为不一致。
    u = np.array([10.0, 200.0, 10.0, 200.0])
    v = np.array([10.0, 10.0, 20.0, 20.0])
    geom = {(1, 640, 480, b""): (u, v, np.arange(4), np.ones(4)), (2, 640, 480, b""): None}
    avoid = _avoid_masks(geom, {1: [(0, 0, 128, 128)], 3: [(0, 0, 9, 9)]}, (2, 2))
    assert avoid[1].tolist() == [[True, False], [True, False]]
    assert set(avoid) == {1}
    masked = mask_shared_saturation(prepared, avoid)
    assert optimal_labels(masked[0][3]).tolist() == [[1, 0], [1, 0]]
    single = [(b, s, e, _stack(st.views[:1], st.pixels[:1], st.scores[:1])) for b, s, e, st in prepared]
    assert np.isfinite(mask_shared_saturation(single, avoid)[0][3].scores).all()

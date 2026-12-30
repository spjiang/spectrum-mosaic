"""多光谱波段配准到 Color 像方：固定视轴差 + 逐曝光的 Color 时差都要消掉。"""

import numpy as np
import pytest

from ms_mosaic.band_align import _log_pool_progress, estimate_alignment, plausible, warp_to_color
from ms_mosaic.camera import Camera, Pose
from ms_mosaic.ortho import NativeImageCache
from ms_mosaic.scene import Block, ImageRef, transfer_band

W, H = 640, 480


def _scene(seed: int) -> np.ndarray:
    import cv2

    rng = np.random.default_rng(seed)
    big = rng.random((H + 200, W + 200)).astype(np.float32)
    big = cv2.GaussianBlur(big, (0, 0), 2.0)
    for _ in range(120):
        x, y = rng.integers(0, W + 200), rng.integers(0, H + 200)
        cv2.circle(big, (int(x), int(y)), int(rng.integers(3, 14)), float(rng.random()), -1)
    return big


def _shift(img: np.ndarray, dx: float, dy: float) -> np.ndarray:
    """取以 (100+dx, 100+dy) 为左上角的 W×H 窗口：同一地物在该影像里位于 (u-dx, v-dy)。"""
    import cv2

    M = np.float32([[1, 0, -100 - dx], [0, 1, -100 - dy]])
    return cv2.warpAffine(img, M, (W, H), flags=cv2.INTER_LINEAR)


RIG = {"450nm": (9.0, -1.5), "550nm": (0.0, 0.0), "850nm": (-12.0, 7.0)}
COLOR = {0: (30.0, 20.0), 1: (-25.0, 45.0)}


def _write_shots(tmp_path):
    import cv2
    import tifffile

    shots, index = {}, {}
    k = 0
    for shot, (cx, cy) in COLOR.items():
        scene = _scene(shot)
        paths = {}
        col = (_shift(scene, cx, cy) * 255).clip(0, 255).astype(np.uint8)
        p = tmp_path / f"s{shot}_Color.jpg"
        cv2.imwrite(str(p), np.dstack([col] * 3), [cv2.IMWRITE_JPEG_QUALITY, 98])
        paths["Color"] = str(p)
        index[(shot, "Color")] = k
        k += 1
        for band, (dx, dy) in RIG.items():
            img = (_shift(scene, dx, dy) * 60000).clip(0, 65535).astype(np.uint16)
            p = tmp_path / f"s{shot}_{band}.tif"
            tifffile.imwrite(p, img)
            paths[band] = str(p)
            index[(shot, band)] = k
            k += 1
        shots[shot] = paths
    return shots, index


def test_alignment_maps_each_band_onto_color_of_same_shot(tmp_path):
    shots, index = _write_shots(tmp_path)
    al = estimate_alignment(shots, index, (W, H), workers=1, cache_path=tmp_path / "align.json")
    assert al is not None
    assert al.ref_band == "550nm"
    assert not al.borrowed
    centre = np.array([W / 2.0, H / 2.0, 1.0])
    for shot, (cx, cy) in COLOR.items():
        for band, (dx, dy) in RIG.items():
            Hm = al.homographies[index[(shot, band)]]
            p = Hm @ centre
            # 波段像素 (u,v) 是地物 (u+dx, v+dy)，在 Color 里位于 (u+dx-cx, v+dy-cy)
            np.testing.assert_allclose(p[:2] / p[2], centre[:2] + [dx - cx, dy - cy], atol=0.5)
    again = estimate_alignment(shots, index, (W, H), workers=1, cache_path=tmp_path / "align.json")
    for k, Hm in al.homographies.items():
        np.testing.assert_allclose(again.homographies[k], Hm)
    warps = al.for_band(al.homographies)
    assert set(warps) == set(al.homographies)
    for k, item in warps.items():
        Hm, size = item[0], item[1]
        assert size == (W, H)
        np.testing.assert_allclose(Hm, al.homographies[k])


def test_large_but_reliable_shift_is_kept_after_review(tmp_path):
    """偏离全测区中位关系超过 15 像素、但匹配可靠的曝光，应保留自己的单应。"""
    import cv2
    import tifffile

    shots, index = {}, {}
    k = 0
    offsets = {0: (9.0, -1.5), 1: (9.0, -1.5), 2: (9.0, -1.5), 3: (30.0, -18.0)}
    for shot, (dx, dy) in offsets.items():
        scene = _scene(10 + shot)
        paths = {}
        col = (_shift(scene, 20.0, 15.0) * 255).clip(0, 255).astype(np.uint8)
        p = tmp_path / f"s{shot}_Color.jpg"
        cv2.imwrite(str(p), np.dstack([col] * 3), [cv2.IMWRITE_JPEG_QUALITY, 98])
        paths["Color"] = str(p)
        index[(shot, "Color")] = k
        k += 1
        for band, shift in {"450nm": (dx, dy), "550nm": (0.0, 0.0)}.items():
            img = (_shift(scene, *shift) * 60000).clip(0, 65535).astype(np.uint16)
            p = tmp_path / f"s{shot}_{band}.tif"
            tifffile.imwrite(p, img)
            paths[band] = str(p)
            index[(shot, band)] = k
            k += 1
        shots[shot] = paths
    al = estimate_alignment(shots, index, (W, H), workers=1, cache_path=tmp_path / "align.json")
    assert al is not None
    decision = al.decisions["3|450nm"]
    assert decision["gap_to_median_px"] > 15
    assert decision["choice"] == "direct_reviewed"
    centre = np.array([W / 2.0, H / 2.0, 1.0])
    p = al.homographies[index[(3, "450nm")]] @ centre
    np.testing.assert_allclose(p[:2] / p[2], centre[:2] + [30.0 - 20.0, -18.0 - 15.0], atol=0.6)
    assert (tmp_path / "band_align_quality.json").is_file()


def test_weak_color_match_keeps_this_shot_homography_not_neighbor(tmp_path):
    """本曝光 Color 单应几何可用时，即使复核偏弱，也不能改用邻近曝光。"""
    import json

    from ms_mosaic.band_align import _cache_key

    shots, index = _write_shots(tmp_path)
    cache_path = tmp_path / "align.json"
    first = estimate_alignment(shots, index, (W, H), workers=1, cache_path=cache_path)
    assert first is not None
    payload = json.loads(cache_path.read_text(encoding="utf-8"))
    usable = {s: p for s, p in shots.items() if "Color" in p and "550nm" in p}
    assert payload["key"] == _cache_key(usable, "550nm", None)
    quality = payload["shots"]["0"].setdefault("quality", {}).setdefault("Color", {})
    quality["holdout_n"] = 40
    quality["holdout_p90"] = 3.4
    quality.setdefault("cells", 12)
    quality.setdefault("hull", 0.8)
    quality.setdefault("unique_dst", 0.99)
    quality.setdefault("forward_backward", 0.0)
    cache_path.write_text(json.dumps(payload), encoding="utf-8")

    again = estimate_alignment(shots, index, (W, H), workers=1, cache_path=cache_path)
    assert again is not None
    assert 0 not in again.borrowed
    centre = np.array([W / 2.0, H / 2.0, 1.0])
    Hm = again.homographies[index[(0, "550nm")]]
    p = Hm @ centre
    cx, cy = COLOR[0]
    np.testing.assert_allclose(p[:2] / p[2], centre[:2] + [-cx, -cy], atol=0.6)


def test_color_match_keeps_own_homography_when_holdout_is_slightly_over_ms_limit():
    from ms_mosaic.band_align import _color_accept_ok

    size = (2048, 1536)
    H = np.array([[1.0, 0.0, 12.0], [0.0, 1.0, -8.0], [0.0, 0.0, 1.0]])
    quality = {
        "unique_dst": 0.99,
        "forward_backward": 0.0,
        "cells": 12,
        "hull": 0.8,
        "holdout_n": 160,
        "holdout_p90": 2.6,
    }
    assert _color_accept_ok(H, 400, quality, size)
    quality["holdout_p90"] = 3.4
    assert not _color_accept_ok(H, 400, quality, size)


def test_direct_match_near_median_still_needs_spread_review():
    from ms_mosaic.band_align import _direct_accept_ok

    size = (2048, 1536)
    H = np.array([[1.0, 0.0, 5.0], [0.0, 1.0, -3.0], [0.0, 0.0, 1.0]])
    weak = {
        "unique_dst": 0.99,
        "forward_backward": 0.0,
        "cells": 2,
        "hull": 0.05,
        "ratio": 0.9,
        "p90": 1.0,
        "holdout_n": 40,
        "holdout_p90": 1.0,
    }
    assert not _direct_accept_ok(H, 80, weak, size)
    strong = dict(weak, cells=12, hull=0.8)
    assert _direct_accept_ok(H, 80, strong, size)


def test_degenerate_match_is_not_treated_as_reliable():
    from ms_mosaic.band_align import _geometry_ok

    size = (2048, 1536)
    collapsed = np.array([[0.248, -0.130, 1082.0], [0.326, -0.171, 1419.0], [2.3e-4, -1.2e-4, 1.0]])
    assert not _geometry_ok(collapsed, {"unique_dst": 0.01, "forward_backward": 1000.0}, size)
    good = np.array([[1.0, 0.0, 5.0], [0.0, 1.0, -3.0], [0.0, 0.0, 1.0]])
    assert _geometry_ok(good, {"unique_dst": 0.99, "forward_backward": 0.0}, size)


def test_bridge_uses_reliable_adjacent_anchor():
    from ms_mosaic.band_align import _bridge_candidates, _choose_bridge

    size = (2048, 1536)
    quality = {
        "matches": 2000,
        "inliers": 1800,
        "ratio": 0.9,
        "cells": 12,
        "hull": 0.9,
        "p90": 1.2,
        "holdout_n": 400,
        "holdout_p90": 1.4,
        "unique_dst": 0.99,
        "forward_backward": 0.0,
    }
    link = np.array([[1.0, 0.0, 4.0], [0.0, 1.0, 3.0], [0.0, 0.0, 1.0]])
    anchor = np.array([[1.0, 0.0, 8.0], [0.0, 1.0, -2.0], [0.0, 0.0, 1.0]])
    entry = {
        "ref": "550nm",
        "bands": {},
        "quality": {},
        "pairs": {"750nm>800nm": {"H": np.linalg.inv(link).tolist(), "n": 1800, "quality": quality}},
    }
    chosen = {
        "550nm": (np.eye(3), "reference", {"reliable": True}),
        "750nm": (anchor, "bridge", {"reliable": True}),
    }
    candidates = _bridge_candidates("800nm", entry, chosen, "550nm", size)
    picked = _choose_bridge(candidates, size)
    assert picked is not None
    H, used, *_ = picked
    assert used == "750nm"
    expected = anchor @ link
    np.testing.assert_allclose(H, expected / expected[2, 2], atol=1e-6)


def test_adjacent_check_replaces_direct_match_with_small_median_but_bad_tail(monkeypatch, tmp_path):
    """中位残差小于 1 像素、但局部偏差较大的近红外直接匹配，应改用更好的相邻波段桥接。"""
    import ms_mosaic.band_align as ba

    size = (2048, 1536)
    quality = {
        "matches": 2400,
        "inliers": 2200,
        "ratio": 0.9,
        "cells": 12,
        "hull": 0.9,
        "p90": 1.1,
        "holdout_n": 400,
        "holdout_p90": 1.2,
        "unique_dst": 0.99,
        "forward_backward": 0.0,
    }
    link = np.array([[1.0, 0.0, 2.0], [0.0, 1.0, 1.0], [0.0, 0.0, 1.0]])
    anchor = np.eye(3)
    # 直接关系在边角与相邻关系相差数像素
    direct = np.array([[1.004, 0.0, -2.0], [0.0, 1.004, -2.0], [0.0, 0.0, 1.0]])
    entry = {
        "ref": "550nm",
        "pairs": {"800nm>750nm": {"H": link.tolist(), "n": 2200, "quality": quality}},
    }
    chosen = {"750nm": (anchor, "direct", {"reliable": True})}
    src = tmp_path / "800.tif"
    dst = tmp_path / "750.tif"
    src.write_bytes(b"x")
    dst.write_bytes(b"y")
    usable = {121: {"800nm": str(src), "750nm": str(dst)}}
    monkeypatch.setattr(ba, "_read_cached_gray", lambda path: np.zeros((8, 8), np.float32))

    def fake_alignment(a, b, H):
        if np.allclose(H, link):
            return {"windows": 12, "good": 12, "median": 0.10, "p90": 0.32, "response": 0.8}
        return {"windows": 12, "good": 12, "median": 0.69, "p90": 2.04, "response": 0.8}

    monkeypatch.setattr(ba, "image_alignment", fake_alignment)
    assert ba._corner_gap(direct, anchor @ link, size) > 0.7
    result = ba._prefer_adjacent_bridge(121, "800nm", direct, {}, entry, chosen, usable, size, "550nm")
    assert result is not None
    bridge, used, _, _ = result
    assert used == "750nm"
    np.testing.assert_allclose(bridge, link, atol=1e-6)

    def worse_bridge(a, b, H):
        if np.allclose(H, link):
            return {"windows": 12, "good": 12, "median": 0.90, "p90": 1.80, "response": 0.8}
        return {"windows": 12, "good": 12, "median": 0.30, "p90": 0.60, "response": 0.8}

    monkeypatch.setattr(ba, "image_alignment", worse_bridge)
    assert ba._prefer_adjacent_bridge(121, "800nm", direct, {}, entry, chosen, usable, size, "550nm") is None


def test_plausible_rejects_wild_homographies():
    size = (2048, 1536)
    assert plausible(np.array([[1, 0, 30.0], [0, 1, -50.0], [0, 0, 1]]), size)
    c, s = np.cos(np.radians(6)), np.sin(np.radians(6))
    assert plausible(np.array([[c, -s, 80.0], [s, c, -80.0], [0, 0, 1]]), size)
    assert not plausible(np.array([[1.3, 0, 0], [0, 1.3, 0], [0, 0, 1]]), size)
    assert not plausible(np.array([[1, 0, 900.0], [0, 1, 0], [0, 0, 1]]), size)
    c, s = np.cos(np.radians(40)), np.sin(np.radians(40))
    assert not plausible(np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]]), size)


def test_warp_applies_residual_chain_in_order():
    from ms_mosaic.band_refinement import apply_residual

    arr = np.zeros((1, 32, 32), np.float32)
    arr[0, 16, 10] = 100.0
    H = np.eye(3)
    first = {"dx": np.full((6, 6), 2.0, np.float32), "dy": np.zeros((6, 6), np.float32), "max_shift": 4.0}
    second = {"dx": np.zeros((6, 6), np.float32), "dy": np.full((6, 6), 3.0, np.float32), "max_shift": 4.0}
    chained = warp_to_color(arr, H, (32, 32), [first, second])
    sequential = apply_residual(apply_residual(arr[0], first), second)
    both = np.isfinite(sequential)
    np.testing.assert_allclose(chained[0][both], sequential[both])
    # 直接对照真值：整像元平移后有效区逐像元相等，像幅外全为 nan，边缘不再被每一步多吃掉一圈。
    np.testing.assert_allclose(chained[0, 3:, 2:], arr[0, :-3, :-2])
    assert np.isnan(chained[0, :3]).all() and np.isnan(chained[0, :, :2]).all()
    assert float(np.nanmax(chained[0, 19, 12])) > 50.0


def test_warp_marks_outside_as_nan():
    arr = np.arange(12, dtype=np.uint16).reshape(1, 3, 4) + 100
    out = warp_to_color(arr, np.array([[1, 0, 1.0], [0, 1, 0], [0, 0, 1]]), (4, 3))
    assert out.dtype == np.float32
    assert np.isnan(out[0, :, 0]).all()
    # 双线性在源像幅最外一行/列会碰到像幅外的 nan，只比内部
    np.testing.assert_allclose(out[0, :-1, 1:-1], arr[0, :-1, :2])


def test_native_cache_applies_warp(tmp_path):
    import tifffile

    p = tmp_path / "b.tif"
    img = (np.arange(20 * 30, dtype=np.uint16).reshape(20, 30) * 3)
    tifffile.imwrite(p, img)
    Hm = np.array([[1, 0, 2.0], [0, 1, 0], [0, 0, 1]])
    cache = NativeImageCache({5: p}, warps={5: (Hm, (30, 20))})
    out = cache[5]
    assert out.shape == (1, 20, 30)
    assert np.isnan(out[0, :, :2]).all()
    np.testing.assert_allclose(out[0, :-1, 2:-1], img[:-1, :27])


def test_cycle_check_counts_inconsistent_bridge():
    from ms_mosaic.band_align import _accumulate_cycle

    identity = np.eye(3)
    shift = np.array([[1.0, 0.0, 4.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]])
    entry = {
        "ref": "550nm",
        "pairs": {
            "650nm>720nm": {
                "H": identity.tolist(),
                "n": 80,
                "quality": {"unique_dst": 1.0, "forward_backward": 0.0},
            }
        },
    }
    chosen = {
        "550nm": (identity, "reference", {"reliable": True}),
        "650nm": (identity, "direct", {"reliable": True}),
        "720nm": (shift, "direct", {"reliable": True}),
    }
    checked, over, max_gap, interior_over, interior_max = _accumulate_cycle(
        entry, chosen, "550nm", (640, 480), 0, 0, 0.0, 0, 0.0
    )
    assert checked == 1
    assert over == 1
    assert max_gap > 3.0
    assert interior_over == 1
    assert interior_max > 3.0


def test_pool_progress_logs_first_every_ten_and_last():
    lines = []
    for done in range(1, 26):
        _log_pool_progress(lines.append, "波段配准：局部残差", done, 25)
    assert lines == [
        "波段配准：局部残差 1/25",
        "波段配准：局部残差 10/25",
        "波段配准：局部残差 20/25",
        "波段配准：局部残差 25/25",
    ]


def test_source_film_small_window_report_flags_local_shift():
    import cv2

    from ms_mosaic.band_align import inspect_source_alignment

    rng = np.random.default_rng(4)
    ref = rng.random((512, 512)).astype(np.float32)
    ref = cv2.GaussianBlur(ref, (0, 0), 1.6)
    for _ in range(80):
        x, y = rng.integers(0, 512, size=2)
        cv2.circle(ref, (int(x), int(y)), int(rng.integers(4, 16)), float(rng.random()), -1)
    ref = ref * 40000 + 1000
    shifted = ref.copy()
    shifted[128:320, 128:320] = np.roll(ref[128:320, 128:320], 6, axis=1)
    report = inspect_source_alignment(
        {"550nm": ref, "650nm": shifted, "Color": np.dstack([ref, ref, ref])},
        "550nm",
        "Color",
    )
    assert report["650nm"]["confirmed_over_2px"] >= 1
    assert report["650nm"]["max_confirmed_px"] > 2.0


def test_residual_skip_reason_is_recorded_when_color_texture_is_missing():
    from ms_mosaic.band_align import residual_skip_reason

    reason = residual_skip_reason(None, None, used=False)
    assert reason
    assert "残差" in reason or "纹理" in reason or "跳过" in reason


def test_transfer_band_aligned_uses_color_camera():
    block = Block(crs="EPSG:32647")
    block.cameras = {
        "Color": Camera.initial("Color", 2048, 1536, kind="rgb"),
        "550nm": Camera.initial("550nm", 2048, 1536, kind="ms"),
    }
    block.images = [
        ImageRef(index=0, shot_index=1, band="Color", path="c.jpg", group=0),
        ImageRef(index=1, shot_index=1, band="550nm", path="g.tif", group=2),
    ]
    pose = Pose.from_ypr(np.array([0.0, 0.0, 100.0]), 0.0, -90.0, 0.0)
    cam = block.cameras["Color"].with_vector(
        np.array([1800.0, 1030.0, 770.0, -0.1, 0.05, 0.0, 0.0, 0.0, 0.0, 0.0])
    )
    cams, poses, _ = transfer_band(block, {"Color": cam}, {0: pose}, "550nm", aligned=True)
    assert cams[1] is cam
    np.testing.assert_allclose(poses[1].center, pose.center)
    cams_old, _, _ = transfer_band(block, {"Color": cam}, {0: pose}, "550nm")
    assert cams_old[1].key == "550nm"
    assert cams_old[1].f != pytest.approx(cam.f)


def test_source_report_lists_windows_that_stay_misaligned():
    """残差之后仍确认错开的窗口要给出位置，供正射避让；对齐的波段不产生位置。"""
    import cv2

    from ms_mosaic.band_align import inspect_source_alignment, unstable_boxes

    rng = np.random.default_rng(17)
    ref = cv2.GaussianBlur(rng.random((640, 640)).astype(np.float32), (0, 0), 1.6)
    for _ in range(120):
        x, y = rng.integers(0, 640, size=2)
        cv2.circle(ref, (int(x), int(y)), int(rng.integers(4, 16)), float(rng.random()), -1)
    ref = ref * 40000 + 1000
    moving = ref.copy()
    moving[256:448, 256:448] = ref[256:448, 236:428]
    report = inspect_source_alignment({"550nm": ref, "650nm": ref.copy(), "850nm": moving}, "550nm", "Color")
    assert report["650nm"]["confirmed_windows"] == []
    assert report["850nm"]["confirmed_windows"]
    boxes = unstable_boxes(report, (640, 640))
    inside = np.zeros((640, 640), bool)
    for x0, y0, x1, y1 in boxes:
        assert 0 <= x0 < x1 <= 640 and 0 <= y0 < y1 <= 640
        inside[y0:y1, x0:x1] = True
    assert inside[300:400, 300:400].all()
    assert not inside[:96, :96].any()
    assert unstable_boxes({}, (640, 640)) == []


def test_warp_to_color_resamples_once_with_same_geometry_as_stepwise():
    """单应与各步残差合成一次插值：取样位置与逐步施加一致，细节不因步数增加而变糊。"""
    import cv2

    from ms_mosaic.band_align import warp_to_color
    from ms_mosaic.band_refinement import apply_residual_chain

    size = (320, 256)
    w, h = size
    H = np.array([[1.002, 0.003, 4.3], [-0.002, 0.999, -3.6], [1e-7, -2e-7, 1.0]])
    ys, xs = np.mgrid[0:16, 0:20].astype(np.float32)
    first = {"dx": 1.4 * np.sin(xs / 4), "dy": 0.9 * np.cos(ys / 5), "max_shift": 10.0}
    second = {"dx": 0.6 * np.cos(ys / 4), "dy": -0.8 * np.sin(xs / 6), "max_shift": 10.0}
    gx, gy = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
    coords = np.stack([gx, gy])
    inner = (slice(None), slice(16, -16), slice(16, -16))
    stepwise = apply_residual_chain(warp_to_color(coords, H, size), [first, second])
    once = warp_to_color(coords, H, size, [first, second])
    assert np.abs(once[inner] - stepwise[inner]).max() < 0.02

    noise = cv2.GaussianBlur(np.random.default_rng(3).random((h, w)).astype(np.float32), (0, 0), 0.7)[None] * 1000 + 500

    def _detail(img):
        return float(cv2.Laplacian(img[0][16:-16, 16:-16], cv2.CV_32F).var())

    sharp = _detail(warp_to_color(noise, H, size, [first, second]))
    assert sharp > 1.3 * _detail(apply_residual_chain(warp_to_color(noise, H, size), [first, second]))
    # 像幅之外仍为 nan，不得用边缘像元填充。
    assert np.isnan(warp_to_color(noise, H, size, [first, second])[0][-1, 0])

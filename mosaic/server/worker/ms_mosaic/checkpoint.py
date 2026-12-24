"""空三结果落盘，续跑不再重做特征匹配与平差。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

import numpy as np

from ms_mosaic.at import ATResult
from ms_mosaic.camera import Camera, Pose
from ms_mosaic.progress import stage_index
from ms_mosaic.runner import PairStat, SparseResult, TrackSummary
from ms_mosaic.scene import Block

_CAM_FIELDS = ("key", "width", "height", "f", "cx", "cy", "k1", "k2", "k3", "p1", "p2", "b1", "b2", "model")
AT_RESULT_NAME = "at_result.npz"


def _json_default(value: Any):
    if isinstance(value, (np.floating, np.integer)):
        return value.item()
    if isinstance(value, np.ndarray):
        return value.tolist()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def checkpoint_path(cache_dir: Path | str) -> Path:
    cache_dir = Path(cache_dir)
    parent = cache_dir.parent if cache_dir.name == "features" else cache_dir
    return parent / AT_RESULT_NAME


def should_reuse_at(start_stage: str | None, path: Path) -> bool:
    start = start_stage or "S0_io"
    try:
        after_at = stage_index(start) > stage_index("S2_at")
    except ValueError:
        after_at = False
    try:
        exists = path.is_file() and path.stat().st_size > 0
    except OSError:
        exists = False
    return after_at and exists


def _cam_dict(cam: Camera) -> dict[str, Any]:
    return {name: getattr(cam, name) for name in _CAM_FIELDS}


def _cam_from_dict(data: dict[str, Any]) -> Camera:
    return Camera(**{name: data[name] for name in _CAM_FIELDS})


def _gps_xy(sparse: SparseResult, pose_ids: list[int]) -> np.ndarray:
    """与 pose_ids 对齐的 GNSS 平面坐标（与外方位同一投影）。没有的位置记 nan。"""
    gps = getattr(getattr(sparse, "block", None), "gps", None) or {}
    rows = []
    for idx in pose_ids:
        raw = gps.get(idx)
        if raw is None:
            rows.append((np.nan, np.nan))
            continue
        arr = np.asarray(raw, float).reshape(-1)
        if arr.size < 2 or not np.isfinite(arr[0]) or not np.isfinite(arr[1]):
            rows.append((np.nan, np.nan))
        else:
            rows.append((float(arr[0]), float(arr[1])))
    return np.asarray(rows, float).reshape(-1, 2)


def save_sparse(
    path: Path,
    sparse: SparseResult,
    *,
    max_index: int | None = None,
    max_frames: int | None = None,
) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    pose_ids = [int(i) for i in sorted(sparse.poses)]
    if pose_ids:
        pose_r = np.stack([np.asarray(sparse.poses[i].rotation, float) for i in pose_ids])
        pose_c = np.stack([np.asarray(sparse.poses[i].center, float) for i in pose_ids])
    else:
        pose_r = np.zeros((0, 3, 3), float)
        pose_c = np.zeros((0, 3), float)
    cameras = [_cam_dict(cam) for cam in sparse.at.cameras.values()] or [_cam_dict(sparse.camera)]
    image_ids = [int(i) for i in sorted(sparse.image_paths)]
    meta = {
        "schema": 1,
        "max_index": max_index,
        "max_frames": max_frames,
        "crs": sparse.block.crs,
        "ground_z": sparse.block.ground_z,
        "stats": sparse.at.stats,
        "timings": sparse.timings,
        "counts": sparse.counts,
        "cameras": cameras,
        "image_ids": image_ids,
        "image_paths": [str(sparse.image_paths[i]) for i in image_ids],
        "camera_key": sparse.camera.key,
    }
    meta["n_tracks"] = int(len(sparse.tracks))
    at = sparse.at
    if not at.obs_counts:
        at.summarize_observations()
    tmp = path.with_name(path.stem + ".tmp.npz")
    np.savez_compressed(
        tmp,
        meta=np.frombuffer(json.dumps(meta, ensure_ascii=False, default=_json_default).encode("utf-8"), dtype=np.uint8),
        points=np.asarray(at.points, float),
        residuals=np.asarray(at.residuals_px, float),
        pose_R=pose_r,
        pose_C=pose_c,
        pose_ids=np.asarray(pose_ids, np.int64),
        gps_xy=_gps_xy(sparse, pose_ids),
        image_ids=np.asarray(image_ids, np.int64),
        # 质量报告用的摘要：续跑时不再有完整匹配/轨迹/观测，靠这些保持统计一致
        pair_stats=np.asarray(
            [(int(pm.i), int(pm.j), int(len(pm))) for pm in sparse.matches], np.int64
        ).reshape(-1, 3),
        keypoint_counts=_int_map_array(sparse.keypoint_counts),
        track_counts=_int_map_array(sparse.tracks.per_image_counts()),
        obs_counts=_int_map_array(at.obs_counts),
        obs_sq_residual=np.asarray(
            [(float(k), float(v)) for k, v in sorted(at.obs_sq_residual.items())], float
        ).reshape(-1, 2),
    )
    tmp.replace(path)
    return path


def _int_map_array(mapping: dict[int, int]) -> np.ndarray:
    return np.asarray(
        [(int(k), int(v)) for k, v in sorted((mapping or {}).items())], np.int64
    ).reshape(-1, 2)


def _int_map(data, name: str) -> dict[int, int]:
    if name not in data.files:
        return {}
    return {int(k): int(v) for k, v in np.asarray(data[name]).reshape(-1, 2)}


def load_at_payload(path: Path) -> dict[str, Any]:
    with np.load(Path(path), allow_pickle=False) as data:
        meta = json.loads(bytes(data["meta"]).decode("utf-8"))
        pose_ids = [int(i) for i in data["pose_ids"]]
        pose_r = np.asarray(data["pose_R"], float)
        pose_c = np.asarray(data["pose_C"], float)
        poses = {
            idx: Pose(rotation=pose_r[k], center=pose_c[k]) for k, idx in enumerate(pose_ids)
        }
        cameras = {_cam_from_dict(item).key: _cam_from_dict(item) for item in meta.get("cameras") or []}
        image_ids = [int(i) for i in (data["image_ids"] if "image_ids" in data.files else meta.get("image_ids") or [])]
        paths = meta.get("image_paths") or []
        image_paths = {idx: Path(p) for idx, p in zip(image_ids, paths)}
        pair_stats = (
            np.asarray(data["pair_stats"], np.int64).reshape(-1, 3)
            if "pair_stats" in data.files
            else np.zeros((0, 3), np.int64)
        )
        obs_sq = (
            {int(k): float(v) for k, v in np.asarray(data["obs_sq_residual"]).reshape(-1, 2)}
            if "obs_sq_residual" in data.files
            else {}
        )
        return {
            **meta,
            "points": np.asarray(data["points"], float),
            "residuals_px": np.asarray(data["residuals"], float) if "residuals" in data.files else np.zeros(0),
            "poses": poses,
            "camera_objs": cameras,
            "image_path_map": image_paths,
            "pair_stats": pair_stats,
            "keypoint_count_map": _int_map(data, "keypoint_counts"),
            "track_count_map": _int_map(data, "track_counts"),
            "obs_count_map": _int_map(data, "obs_counts"),
            "obs_sq_map": obs_sq,
        }


def apply_payload(block: Block, payload: dict[str, Any]) -> SparseResult:
    # block.cameras / block.poses 保持编目初值（Camera.initial、POS）。
    # 平差结果只进 ATResult。写回 block 会让 transfer_band 把已平差的焦距再乘一次
    # 主波段比例，续跑的多光谱正射和当次新跑对不上，几何共用也会被判成不一致。
    cameras = dict(payload.get("camera_objs") or {})
    poses = dict(payload.get("poses") or {})
    if payload.get("crs"):
        block.crs = str(payload["crs"])
    if payload.get("ground_z") is not None:
        block.ground_z = float(payload["ground_z"])
    primary_key = payload.get("camera_key") or next(iter(cameras), "Color")
    primary = cameras.get(primary_key) or next(iter(cameras.values()))
    residuals = payload.get("residuals_px")
    if residuals is None:
        residuals = []
    at = ATResult(
        cameras=cameras,
        poses=poses,
        points=np.asarray(payload["points"], float),
        observations=[],
        residuals_px=np.asarray(residuals, float),
        stats=dict(payload.get("stats") or {}),
        obs_counts=dict(payload.get("obs_count_map") or {}),
        obs_sq_residual=dict(payload.get("obs_sq_map") or {}),
    )
    image_paths = dict(payload.get("image_path_map") or {})
    if not image_paths:
        # 全波段空三检查点应带齐各波段路径；旧检查点无路径时按 block 全影像回填
        image_paths = {im.index: Path(im.path) for im in block.images}
    counts = dict(payload.get("counts") or {})
    track_counts = dict(payload.get("track_count_map") or {})
    n_tracks = payload.get("n_tracks", counts.get("n_tracks", 0))
    pair_stats = np.asarray(payload.get("pair_stats", np.zeros((0, 3))), np.int64).reshape(-1, 3)
    return SparseResult(
        block=block,
        at=at,
        tracks=TrackSummary(track_counts, int(n_tracks or 0)),
        image_paths=image_paths,
        poses=poses,
        camera=primary,
        timings=dict(payload.get("timings") or {}),
        counts=counts,
        matches=[PairStat(int(i), int(j), int(n)) for i, j, n in pair_stats],
        keypoint_counts=dict(payload.get("keypoint_count_map") or {}),
    )


def rebuild_block(
    input_dir: Path,
    *,
    max_index: int | None = None,
    max_frames: int | None = None,
    min_agl_m: float | None = None,
    max_tilt_deg: float | None = None,
    drop_white_panel: bool = True,
    require_pos: bool = True,
    excluded_shot_indexes=None,
    camera_source: str | None = None,
    pixel_size_um: float | None = None,
) -> Block:
    from ms_mosaic.scene import MIN_AGL_M, MAX_TILT_DEG, apply_manual_exclude, build_block, usable_shots
    from ms_mosaic.sources import scan_input

    shots = scan_input(
        Path(input_dir),
        max_index=max_index,
        camera_source=camera_source,
        pixel_size_um=pixel_size_um,
    ).shots
    keep, _ = usable_shots(
        shots,
        min_agl_m=MIN_AGL_M if min_agl_m is None else float(min_agl_m),
        max_tilt_deg=MAX_TILT_DEG if max_tilt_deg is None else float(max_tilt_deg),
        drop_white_panel=drop_white_panel,
        require_pos=require_pos,
    )
    keep, _ = apply_manual_exclude(keep, excluded_shot_indexes)
    if not keep:
        raise ValueError("全部曝光都被标成不用，或被自动规则去掉")
    if max_frames is not None:
        keys = sorted(keep)[: int(max_frames)]
        keep = {k: keep[k] for k in keys}
    return build_block(keep)


def resolve_sparse(
    input_dir: Path,
    cache_dir: Path,
    *,
    start_stage: str | None = None,
    max_index: int | None = None,
    max_frames: int | None = None,
    workers: int | None = None,
    memory_gb: float | None = None,
    max_features: int | None = None,
    min_agl_m: float | None = None,
    max_tilt_deg: float | None = None,
    drop_white_panel: bool = True,
    require_pos: bool = True,
    excluded_shot_indexes=None,
    sigma_xy_m: float | None = None,
    sigma_z_m: float | None = None,
    sigma_attitude_deg: float | None = None,
    outlier_threshold_px: float | None = None,
    calibrate_intrinsics: bool = True,
    ba_stage3: bool = True,
    at_bands=None,
    camera_source: str | None = None,
    pixel_size_um: float | None = None,
    log: Callable[[str], None] | None = print,
    run_sparse_fn=None,
    rebuild_fn: Callable[..., Block] | None = None,
    on_catalog_done: Callable[[float], None] | None = None,
) -> SparseResult:
    from ms_mosaic.runner import run_sparse as default_run

    run_sparse_fn = run_sparse_fn or default_run
    path = checkpoint_path(cache_dir)
    if should_reuse_at(start_stage, path):
        if log:
            log(f"复用空三检查点 {path}")
        payload = load_at_payload(path)
        mi = max_index if max_index is not None else payload.get("max_index")
        mf = max_frames if max_frames is not None else payload.get("max_frames")
        builder = rebuild_fn or rebuild_block
        t_cat = time.perf_counter()
        block = builder(
            input_dir,
            max_index=mi,
            max_frames=mf,
            min_agl_m=min_agl_m,
            max_tilt_deg=max_tilt_deg,
            drop_white_panel=drop_white_panel,
            require_pos=require_pos,
            excluded_shot_indexes=excluded_shot_indexes,
            camera_source=camera_source,
            pixel_size_um=pixel_size_um,
        )
        if on_catalog_done is not None:
            on_catalog_done(max(0.0, time.perf_counter() - t_cat))
        return apply_payload(block, payload)
    sparse_kw: dict[str, Any] = {
        "max_index": max_index,
        "max_frames": max_frames,
        "workers": workers or 10,
        "memory_gb": memory_gb,
        "max_features": 8192 if max_features is None else int(max_features),
        "drop_white_panel": drop_white_panel,
        "require_pos": require_pos,
        "excluded_shot_indexes": excluded_shot_indexes,
        "calibrate_intrinsics": calibrate_intrinsics,
        "ba_stage3": ba_stage3,
        "at_bands": at_bands,
        "camera_source": camera_source,
        "pixel_size_um": pixel_size_um,
        "log": log,
    }
    if min_agl_m is not None:
        sparse_kw["min_agl_m"] = min_agl_m
    if max_tilt_deg is not None:
        sparse_kw["max_tilt_deg"] = max_tilt_deg
    if sigma_xy_m is not None:
        sparse_kw["sigma_xy_m"] = sigma_xy_m
    if sigma_z_m is not None:
        sparse_kw["sigma_z_m"] = sigma_z_m
    if sigma_attitude_deg is not None:
        sparse_kw["sigma_attitude_deg"] = sigma_attitude_deg
    if outlier_threshold_px is not None:
        sparse_kw["outlier_threshold_px"] = outlier_threshold_px
    if on_catalog_done is not None:
        sparse_kw["on_catalog_done"] = on_catalog_done
    sparse = run_sparse_fn(input_dir, cache_dir, **sparse_kw)
    save_sparse(path, sparse, max_index=max_index, max_frames=max_frames)
    if log:
        log(f"已写入空三检查点 {path}")
    return sparse

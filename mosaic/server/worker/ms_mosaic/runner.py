"""稀疏重建的编排层：扫描 → 像对 → 特征 → 匹配 → 构网 → 空三。

单独成模块是因为特征提取和匹配要跑多进程，工作函数必须能被 pickle，
不能是闭包或局部函数。脚本与正式管线都调这里，避免两份实现走偏。
"""

from __future__ import annotations

import multiprocessing
import os
import time
from collections import OrderedDict
from concurrent.futures import (
    FIRST_COMPLETED,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    as_completed,
    wait,
)
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from ms_mosaic.at import ATResult, run_at
from ms_mosaic.camera import Camera, Pose
from ms_mosaic.sources import AUTO as CAMERA_AUTO, scan_input
from ms_mosaic.features import extract_file, load_keypoints
from ms_mosaic.matching import MIN_INLIERS, DescriptorIndex, PairMatches, geometric_verify, match_pair
from ms_mosaic.cpu import cpu_cap, host_reserve, job_cpus
from ms_mosaic.memory import release_heap, resolve_memory_budget, visible_limit_bytes
from ms_mosaic.pairs import select_pairs
from ms_mosaic.at import calibration_stages
from ms_mosaic.scene import (
    MIN_AGL_M,
    MAX_TILT_DEG,
    SIGMA_ATTITUDE_DEG,
    SIGMA_XY_M,
    SIGMA_Z_M,
    Block,
    apply_manual_exclude,
    build_block,
    select_at_bands,
    usable_shots,
)
from ms_mosaic.tracks import Tracks, build_tracks

_SHARED: dict = {}

# 单进程 SIFT 实测约 300MB，估计取 450，再留四分之一。按估满开进程会把内存撑死。
_AT_WORKER_MB = (450 * 5 + 3) // 4
_AT_RESERVE_MB = 1024


def _cpu_count() -> int:
    return os.cpu_count() or 1


def _available_memory_bytes() -> int | None:
    cgroup_max = Path("/sys/fs/cgroup/memory.max")
    cgroup_cur = Path("/sys/fs/cgroup/memory.current")
    try:
        raw = cgroup_max.read_text(encoding="utf-8").strip()
        if raw not in {"", "max"}:
            limit = int(raw)
            used = int(cgroup_cur.read_text(encoding="utf-8").strip()) if cgroup_cur.is_file() else 0
            return max(0, limit - used)
    except (OSError, ValueError):
        pass
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError):
        return None
    return None


def at_worker_target(cpu_budget: int | None, visible_cap: int) -> int:
    """空三进程数按这次任务设置的核数算，不看方案里的并行度。

    没设核数时用节点可见核数。内存够不够由 cap_at_workers 再往下压。
    """
    try:
        budget = int(cpu_budget) if cpu_budget is not None else 0
    except (TypeError, ValueError):
        budget = 0
    if budget > 0:
        return budget
    return max(1, int(visible_cap or 1))


def cap_at_workers(
    requested: int,
    *,
    per_worker_mb: int = _AT_WORKER_MB,
    reserve_mb: int = _AT_RESERVE_MB,
    budget_bytes: int | None = None,
) -> int:
    """按 CPU 和内存预算把空三进程数压到安全范围。

    budget_bytes：任务上手动指定的内存（例如 36GB）。有预算时不再看容器当前 MemAvailable。
    """
    n = max(1, int(requested or 1))
    budget = job_cpus()
    if budget is not None and budget > 0:
        cpu_limit = cpu_cap()
    else:
        cpus = _cpu_count()
        cpu_limit = max(1, cpus - host_reserve(cpus))
        if budget_bytes is None:
            cpu_limit = min(cpu_limit, 8)
    if budget_bytes is None:
        avail = _available_memory_bytes()
    else:
        avail = max(0, int(budget_bytes))
    if avail is None:
        mem_cap = cpu_limit
    else:
        usable = max(0, avail - reserve_mb * 1024 * 1024)
        mem_cap = max(1, usable // (per_worker_mb * 1024 * 1024))
    return max(1, min(n, cpu_limit, mem_cap))


def _limit_blas_threads() -> None:
    for var in (
        "OMP_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "MKL_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS",
        "NUMEXPR_NUM_THREADS",
    ):
        os.environ.setdefault(var, "1")


def _limit_cv2_threads() -> None:
    """OpenCV 自带线程池默认开满可见核数，不受 OMP_NUM_THREADS 约束。

    多进程提取/匹配时每进程再开满核会严重超订，吞吐反而下降。
    """
    try:
        import cv2
    except ImportError:
        return
    cv2.setNumThreads(1)


def _extract_init() -> None:
    from ms_mosaic.parallel import prefer_oom_kill

    _limit_blas_threads()
    _limit_cv2_threads()
    prefer_oom_kill()


@dataclass(frozen=True)
class PairStat:
    """像对匹配摘要。质量报告只要 (i, j, 内点数)，不必留着内点下标数组。"""

    i: int
    j: int
    n: int

    def __len__(self) -> int:
        return int(self.n)


@dataclass
class TrackSummary:
    """连接点摘要：每张影像上的连接点数与总条数，检查点续跑时代替完整轨迹。"""

    counts: dict[int, int]
    n_tracks: int

    def __len__(self) -> int:
        return int(self.n_tracks)

    def per_image_counts(self) -> dict[int, int]:
        return dict(self.counts)


def summarize_matches(matches) -> list[PairStat]:
    return [PairStat(int(pm.i), int(pm.j), int(len(pm))) for pm in matches]


@dataclass
class SparseResult:
    block: Block
    at: ATResult
    tracks: Tracks | TrackSummary
    image_paths: dict[int, Path]
    poses: dict[int, Pose]
    camera: Camera
    timings: dict[str, float] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    matches: list[PairStat] = field(default_factory=list)
    keypoint_counts: dict[int, int] = field(default_factory=dict)

    @property
    def points(self) -> np.ndarray:
        return self.at.points


def _extract_worker(job):
    index, path, cache_dir, max_features = job
    extract_file(Path(path), cache_dir=Path(cache_dir), max_features=max_features)
    return index


# 一张影像大约十几对。主人加这些对手留在进程里，树不必每对重建。
_MATCH_CACHE_LIMIT = 48


class _IndexCache:
    """进程内按路径记住特征和它的 FLANN 树。"""

    def __init__(self, cache_dir: Path, limit: int, max_features: int, device) -> None:
        self.cache_dir = Path(cache_dir)
        self.limit = int(limit)
        self.max_features = int(max_features)
        self.device = device
        self._data: OrderedDict[str, tuple] = OrderedDict()

    def get(self, path) -> tuple:
        key = str(path)
        hit = self._data.get(key)
        if hit is not None:
            self._data.move_to_end(key)
            return hit
        feats = extract_file(
            Path(path),
            cache_dir=self.cache_dir,
            max_features=self.max_features,
            device=self.device,
        )
        packed = (feats, DescriptorIndex(feats.descriptors))
        self._data[key] = packed
        while len(self._data) > self.limit:
            self._data.popitem(last=False)
        return packed


def group_match_jobs(pair_jobs: list) -> list[list[tuple[int, tuple]]]:
    """把像对分给重叠次数更多的那张影像。

    一组交给同一个进程，这张影像的搜索树只建一次。组与组之间不共享一对，
    全部组并起来仍是原来的像对，顺序用原下标还原。
    """
    from collections import Counter, defaultdict

    degree: Counter = Counter()
    for job in pair_jobs:
        degree[job[0]] += 1
        degree[job[1]] += 1
    # 不能标成 dict。客户镜像用 Cython 编译本模块，dict 注解会拒绝 defaultdict。
    buckets = defaultdict(list)
    for orig, job in enumerate(pair_jobs):
        i, j = job[0], job[1]
        if (degree[i], -i) >= (degree[j], -j):
            owner = i
        else:
            owner = j
        buckets[owner].append((orig, job))
    return [buckets[owner] for owner in sorted(buckets, key=lambda o: (-len(buckets[o]), o))]


def _match_init(cache_dir, cameras_by_band: dict, device=None, max_features: int = 8192):
    from ms_mosaic.parallel import prefer_oom_kill

    _limit_blas_threads()
    _limit_cv2_threads()
    prefer_oom_kill()
    _SHARED["cameras"] = cameras_by_band
    _SHARED["cache_dir"] = str(cache_dir)
    _SHARED["feature_device"] = device
    _SHARED["max_features"] = int(max_features)
    _SHARED["index_cache"] = _IndexCache(
        Path(cache_dir), _MATCH_CACHE_LIMIT, int(max_features), device
    )


def _match_one(job, cache: _IndexCache):
    i, j, path_i, path_j, band = job
    cam = _SHARED["cameras"][band]
    fi, index_i = cache.get(path_i)
    fj, index_j = cache.get(path_j)
    pm = match_pair(i, j, fi, fj, cam, cam, index_a=index_i, index_b=index_j)
    if pm is None:
        return None
    return (pm.i, pm.j, pm.indices, pm.model)


def _match_worker(job):
    return _match_one(job, _SHARED["index_cache"])


def _match_group(indexed_jobs):
    cache = _SHARED["index_cache"]
    out = []
    for orig, job in indexed_jobs:
        out.append((orig, _match_one(job, cache)))
    return out


def _bands_for_pairs(block: Block, bands) -> tuple[str, ...]:
    if bands is None:
        return block.band_order()
    have = set(block.band_order())
    return tuple(str(band) for band in bands if str(band) in have)


def _band_pair_candidates_sequential(block: Block, ground_z: float, bands=None) -> list:
    """按波段组内选像对，对齐 LiMapper「关联影像序列」按组连通的做法。"""
    from ms_mosaic.pairs import PairCandidate

    seen: set[tuple[int, int]] = set()
    out: list[PairCandidate] = []
    for band in _bands_for_pairs(block, bands):
        band_ims = block.by_band(band)
        if len(band_ims) < 2 or band not in block.cameras:
            continue
        cam = block.cameras[band]
        cameras = {im.index: cam for im in band_ims}
        poses = {im.index: block.poses[im.index] for im in band_ims}
        for cand in select_pairs(cameras, poses, ground_z):
            key = (cand.i, cand.j)
            if key in seen:
                continue
            seen.add(key)
            out.append(cand)
    out.sort(key=lambda p: -p.overlap)
    return out


def _band_pair_candidates(block: Block, ground_z: float, bands=None) -> list:
    """多波段时各组足迹重叠并行算，再合并排序。方程与顺序无关。"""
    from concurrent.futures import ThreadPoolExecutor

    jobs: list[tuple] = []
    for band in _bands_for_pairs(block, bands):
        band_ims = block.by_band(band)
        if len(band_ims) < 2 or band not in block.cameras:
            continue
        cam = block.cameras[band]
        cameras = {im.index: cam for im in band_ims}
        poses = {im.index: block.poses[im.index] for im in band_ims}
        jobs.append((cameras, poses))

    if len(jobs) <= 1:
        return _band_pair_candidates_sequential(block, ground_z, bands)

    seen: set[tuple[int, int]] = set()
    out = []
    with ThreadPoolExecutor(max_workers=min(len(jobs), 8)) as pool:
        for part in pool.map(lambda item: select_pairs(item[0], item[1], ground_z), jobs):
            for cand in part:
                key = (cand.i, cand.j)
                if key in seen:
                    continue
                seen.add(key)
                out.append(cand)
    out.sort(key=lambda p: -p.overlap)
    return out


def run_sparse(
    input_dir: Path,
    cache_dir: Path,
    *,
    max_index: int | None = None,
    max_frames: int | None = None,
    max_features: int = 8192,
    workers: int = 10,
    memory_gb: float | None = None,
    min_agl_m: float = MIN_AGL_M,
    max_tilt_deg: float = MAX_TILT_DEG,
    drop_white_panel: bool = True,
    require_pos: bool = True,
    excluded_shot_indexes=None,
    sigma_xy_m: float = SIGMA_XY_M,
    sigma_z_m: float = SIGMA_Z_M,
    sigma_attitude_deg: float = SIGMA_ATTITUDE_DEG,
    outlier_threshold_px: float | None = None,
    calibrate_intrinsics: bool = True,
    ba_stage3: bool = True,
    at_bands=None,
    camera_source: str | None = CAMERA_AUTO,
    pixel_size_um: float | None = None,
    log=lambda *_: None,
    on_catalog_done=None,
) -> SparseResult:
    """稀疏重建（特征/匹配/空三）。默认只解 Color；at_bands 可改成别的子集。输入目录只读。"""
    timings: dict[str, float] = {}
    t0 = time.perf_counter()

    scan = scan_input(
        input_dir,
        max_index=max_index,
        camera_source=camera_source,
        pixel_size_um=pixel_size_um,
    )
    shots = scan.shots
    log(f"相机类型：{scan.label}（{'自动识别' if scan.detected else '处理方案指定'}）")
    for note in scan.notes:
        log(note)
    keep, reasons = usable_shots(
        shots,
        min_agl_m=min_agl_m,
        max_tilt_deg=max_tilt_deg,
        drop_white_panel=drop_white_panel,
        require_pos=require_pos,
    )
    keep, n_manual = apply_manual_exclude(keep, excluded_shot_indexes)
    reasons["manual_exclude"] = n_manual
    if not keep:
        raise ValueError("全部曝光都被标成不用，或被自动规则去掉")
    if max_frames is not None:
        keys = sorted(keep)[: int(max_frames)]
        keep = {k: keep[k] for k in keys}
    block = build_block(keep)
    catalog_images = list(block.images)
    primary = block.primary()
    log(f"曝光 {len(shots)} → 可用 {len(keep)}（过滤 {reasons}），影像 {len(catalog_images)} 张（含各波段）")
    at_order = select_at_bands(at_bands, block.band_order())
    at_set = set(at_order)
    images = [im for im in catalog_images if im.band in at_set]
    if tuple(at_order) != block.band_order():
        log(
            f"空三只解 {'/'.join(at_order)}，{len(images)} 张。"
            f"未列入的波段不做特征、匹配和平差，正射外方位从 {block.primary_band()} 迁出"
        )
    else:
        log(f"空三波段 {len(at_order)} 个：{'/'.join(at_order)}")
    timings["catalog"] = time.perf_counter() - t0
    if on_catalog_done is not None:
        on_catalog_done(timings["catalog"])

    poses = {im.index: block.poses[im.index] for im in images}
    candidates = _band_pair_candidates(block, block.ground_z, at_order)
    n_full = len(images) * (len(images) - 1) // 2
    log(
        f"候选像对 {len(candidates)} 对（按 {len(at_order)} 个波段组内选对；"
        f"若全影像两两组合为 {n_full}）"
    )

    cache_dir.mkdir(parents=True, exist_ok=True)
    indices = [im.index for im in images]
    paths = [str(im.path) for im in images]
    band_by = {im.index: im.band for im in images}
    budget_bytes = resolve_memory_budget(memory_gb)
    try:
        gb = float(memory_gb) if memory_gb is not None else 0.0
    except (TypeError, ValueError):
        gb = 0.0
    if budget_bytes is not None:
        limit = visible_limit_bytes()
        if limit is not None and gb > 0 and int(gb * 1024**3) > limit:
            log(
                f"任务内存 {gb:g} GB 超过 Docker 引擎上限 {limit / 1024**3:.1f} GB，"
                "已按引擎上限封顶。配高不会多分到内存。"
            )
        elif gb > 0:
            log(f"任务内存预算 {gb:g} GB")
        else:
            log(f"任务内存按引擎上限 {budget_bytes / 1024**3:.1f} GB")
    cpu_budget = job_cpus()
    if cpu_budget:
        log(f"任务 CPU 预算 {cpu_budget} 核（引擎可见 {cpu_cap()}）")
    target = at_worker_target(cpu_budget, cpu_cap())
    workers = cap_at_workers(target, budget_bytes=budget_bytes)
    if workers < target:
        bits = []
        if gb > 0:
            bits.append(f"内存 {gb:g} GB")
        if cpu_budget:
            bits.append(f"CPU {cpu_budget} 核")
        why = "、".join(bits) if bits else "可用内存/CPU"
        note = f"（任务 {target} 核，按{why}只开 {workers} 路。匹配用这些进程；提点若在一张显卡上仍是串行）"
    elif cpu_budget:
        note = "（按这次任务设置的核数。匹配用这些进程；提点若在一张显卡上仍是串行）"
    else:
        note = "（按节点可见核数。匹配用这些进程；提点若在一张显卡上仍是串行）"
    log(f"空三并行 {workers} 进程{note}")
    if int(max_features) < 1:
        raise ValueError(f"每张影像特征点上限必须是正整数，当前 {max_features}")
    max_features = int(max_features)
    log(f"每张影像特征点上限 {max_features}")
    t = time.time()
    jobs = [(i, p, str(cache_dir), max_features) for i, p in zip(indices, paths)]
    path_by = dict(zip(indices, paths))
    pair_jobs = [
        (c.i, c.j, path_by[c.i], path_by[c.j], band_by[c.i]) for c in candidates
    ]
    feature_device = _choose_feature_device(log)
    if feature_device is None:
        # 像对、FLANN 比例、几何校验不变。墙钟接近较慢的那一段，两段时间不要相加。
        matches, feat_s = _overlap_extract_match(
            jobs,
            pair_jobs,
            workers,
            cache_dir,
            dict(block.cameras),
            max_features=max_features,
            log=log,
        )
        timings["features"] = feat_s
        timings["matching"] = time.time() - t
        log(f"特征提取 {len(jobs)} 张，{timings['features']:.1f}s（与匹配重叠）")
    else:
        _extract_all_gpu(jobs, feature_device, workers, log=log)
        timings["features"] = time.time() - t
        log(f"特征提取 {len(jobs)} 张，{timings['features']:.1f}s")
        t = time.time()
        matches = _match_all(
            pair_jobs,
            workers,
            cache_dir,
            dict(block.cameras),
            feature_device=feature_device,
            max_features=max_features,
            log=log,
        )
        timings["matching"] = time.time() - t
    log(f"匹配 {len(matches)}/{len(candidates)} 对成功，{timings['matching']:.1f}s")

    tracks = build_tracks(matches)
    # 内点下标数组交完轨即可丢；报告只要每对的 (i, j, 内点数)。
    match_stats = summarize_matches(matches)
    del matches
    release_heap()
    log(
        f"连接点 {len(tracks)} 条，观测 {tracks.total_observations()}，"
        f"平均轨迹长 {tracks.lengths.mean():.2f}"
    )

    # 交会只要关键点。不加载描述子，峰值大约少 8 GB（1992×8192×128 float32）。
    keypoints = {
        i: load_keypoints(Path(p), cache_dir=cache_dir, max_features=max_features)
        for i, p in zip(indices, paths)
    }
    # run_at 交会后会清空 keypoints，点数必须先记下。
    keypoint_counts = {i: int(len(kp)) for i, kp in keypoints.items()}
    image_camera = {im.index: im.band for im in images}
    gps = {im.index: block.gps[im.index] for im in images}
    att = {im.index: block.poses[im.index].rotation for im in images}

    # 轨迹条数和每张影像的连接点数要在 run_at 释放轨迹之前记下。
    track_stats = TrackSummary(tracks.per_image_counts(), len(tracks))
    t = time.time()
    if calibrate_intrinsics and not ba_stage3:
        log("平差阶段3已关闭，停在阶段2（焦距、主点、k1、k2）")
    at_stages = calibration_stages(ba_stage3) if calibrate_intrinsics else ((),)
    at = run_at(
        {band: block.cameras[band] for band in at_order if band in block.cameras},
        poses,
        tracks,
        keypoints,
        image_camera,
        gps,
        att,
        sigma_xyz=(sigma_xy_m, sigma_xy_m, sigma_z_m),
        sigma_attitude_deg=sigma_attitude_deg,
        stages=at_stages,
        outlier_threshold_px=outlier_threshold_px if outlier_threshold_px is not None else 6.0,
        log=log,
    )
    del keypoints
    # 逐条观测后面只用于报告计数。轨迹已在交会后释放，这里再丢掉空壳。
    at.summarize_observations(drop=True)
    del tracks
    release_heap()
    timings["at"] = time.time() - t
    timings["total"] = time.perf_counter() - t0
    log(f"空三 {timings['at']:.1f}s，稀疏重建合计 {timings['total']:.1f}s")

    # 密集/GSD 仍取主波段内参；缺 Color 时退回任一已解相机
    primary_cam = at.cameras.get(block.primary_band()) or next(iter(at.cameras.values()))
    return SparseResult(
        block=block,
        at=at,
        tracks=track_stats,
        image_paths={im.index: im.path for im in images},
        poses=at.poses,
        camera=primary_cam,
        timings=timings,
        counts={
            "n_shots": len(shots),
            "n_usable": len(keep),
            "n_primary": len(primary),
            "n_images": len(images),
            "n_candidates": len(candidates),
            "n_matched_pairs": len(match_stats),
            "n_tracks": len(track_stats),
            "n_keypoints": int(sum(keypoint_counts.values())),
        },
        matches=match_stats,
        keypoint_counts=keypoint_counts,
    )


def _run_chunk(fn, chunk):
    """一段任务在同一个进程里顺次算完。必须是模块级函数，子进程才能反序列化。"""
    return [fn(job) for job in chunk]


def _map_progress(pool, fn, jobs, *, log, label: str, unit: str, chunksize: int = 1, every_s: float = 15.0):
    """并行跑完 jobs，返回值按提交顺序排列。

    大约每 15 秒写一行已完成数量。完成顺序和 pool.map 一样按原下标排好，
    不改变后面构轨、平差读到的像对顺序。
    """
    total = len(jobs)
    if total == 0:
        return []
    size = max(1, int(chunksize))
    chunks = [jobs[i : i + size] for i in range(0, total, size)]
    futures = {pool.submit(_run_chunk, fn, chunk): i for i, chunk in enumerate(chunks)}
    parts: list = [None] * len(chunks)
    done = 0
    t0 = time.time()
    last = t0
    for fut in as_completed(futures):
        idx = futures[fut]
        parts[idx] = fut.result()
        done += len(parts[idx])
        now = time.time()
        if done == total or now - last >= every_s:
            log(f"已{label} {done}/{total} {unit}，用时 {now - t0:.0f} 秒")
            last = now
    flat = []
    for part in parts:
        flat.extend(part)
    return flat


def _extract_all(jobs: list, workers: int, log=lambda *_: None) -> None:
    ctx = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=workers, mp_context=ctx, initializer=_extract_init) as pool:
        _map_progress(pool, _extract_worker, jobs, log=log, label="提取", unit="张")


def _extract_gpu_worker(job):
    index, path, cache_dir, max_features, device = job
    extract_file(Path(path), cache_dir=Path(cache_dir), max_features=max_features, device=device)
    return index


def _extract_all_gpu(jobs: list, device: int, workers: int, log=lambda *_: None) -> None:
    """读图用多线程，提点在一张卡上串行。多进程各建一个 CUDA 上下文会把 T4 挤满。"""
    from ms_mosaic.features import extract_time_totals
    from ms_mosaic.features import reset_extract_time

    threads = max(1, min(int(workers), 16))
    packed = [(*job, int(device)) for job in jobs]
    total = len(packed)
    if total == 0:
        return
    reset_extract_time()
    log(f"特征提取：读图 {threads} 线程，提点在 GPU {device} 上串行")
    done = 0
    t0 = time.time()
    last = t0
    with ThreadPoolExecutor(max_workers=threads) as pool:
        futures = [pool.submit(_extract_gpu_worker, job) for job in packed]
        for fut in as_completed(futures):
            fut.result()
            done += 1
            now = time.time()
            if done == total or now - last >= 15.0:
                read_s, gpu_s = extract_time_totals()
                log(
                    f"已提取 {done}/{total} 张，用时 {now - t0:.0f} 秒，"
                    f"读图累计 {read_s:.0f} 秒，GPU {device} 提点累计（含送入显卡）{gpu_s:.0f} 秒"
                )
                last = now


def _choose_feature_device(log=lambda *_: None) -> int | None:
    """按任务 GPU 设置决定提特征的设备。CPU 返回 None。"""
    from ms_mosaic.gpu import GpuChoice
    from ms_mosaic.gpu import describe as describe_gpu
    from ms_mosaic.gpu import select as select_gpu
    from ms_mosaic.sift_gpu import GpuSiftUnavailable
    from ms_mosaic.sift_gpu import prepare as prepare_gpu_sift

    choice = select_gpu("S2_features")
    feature_device = None
    if choice.device is not None:
        try:
            prepare_gpu_sift(choice.device)
            feature_device = int(choice.device)
        except GpuSiftUnavailable as exc:
            choice = GpuChoice(device=None, budget_bytes=0, name="", reason=str(exc))
    log(describe_gpu("特征提取", choice))
    return feature_device


def _extract_features(jobs: list, workers: int, log=lambda *_: None) -> int | None:
    """按任务 GPU 设置提特征。返回显卡号；走 CPU 时返回 None，供匹配沿用同一套缓存。"""
    feature_device = _choose_feature_device(log)
    if feature_device is None:
        _extract_all(jobs, workers, log=log)
        return None
    _extract_all_gpu(jobs, feature_device, workers, log=log)
    return feature_device


def _match_all(
    pair_jobs: list,
    workers: int,
    cache_dir: Path,
    cameras: dict,
    feature_device: int | None = None,
    *,
    max_features: int = 8192,
    log=lambda *_: None,
) -> list[PairMatches]:
    # S810 实测 GPU 精确 kNN 比 32 进程 FLANN 慢约 4.6×，匹配只走 CPU。
    log(f"匹配：CPU FLANN，{workers} 进程")
    log("同一张影像的搜索树只建一次")
    return _match_all_cpu(
        pair_jobs,
        workers,
        cache_dir,
        cameras,
        feature_device,
        max_features=max_features,
        log=log,
    )


def _match_all_cpu(
    pair_jobs: list,
    workers: int,
    cache_dir: Path,
    cameras: dict,
    feature_device: int | None = None,
    *,
    max_features: int = 8192,
    log=lambda *_: None,
) -> list[PairMatches]:
    groups = group_match_jobs(pair_jobs)
    ctx = multiprocessing.get_context("spawn")
    total = len(pair_jobs)
    slots: list = [None] * total
    with ProcessPoolExecutor(
        max_workers=workers,
        mp_context=ctx,
        initializer=_match_init,
        initargs=(str(cache_dir), cameras, feature_device, int(max_features)),
    ) as pool:
        futures = {pool.submit(_match_group, group): group for group in groups}
        done = 0
        t0 = time.time()
        last = t0
        for fut in as_completed(futures):
            for orig, result in fut.result():
                slots[orig] = result
                done += 1
            now = time.time()
            if done == total or now - last >= 15.0:
                log(f"已匹配 {done}/{total} 对，用时 {now - t0:.0f} 秒")
                last = now
    return [PairMatches(*r) for r in slots if r is not None]


def _feature_cached(job) -> bool:
    _idx, path, cache_dir, _max_features = job
    return (Path(cache_dir) / f"{Path(path).stem}.npz").is_file()


def _group_images_ready(group, pending: set[int]) -> bool:
    """一组里每张影像的 npz 都落盘后才能匹配，搜索树才读得到描述子。"""
    for _orig, job in group:
        if int(job[0]) in pending or int(job[1]) in pending:
            return False
    return True


def _overlap_extract_match(
    extract_jobs: list,
    pair_jobs: list,
    workers: int,
    cache_dir: Path,
    cameras: dict,
    *,
    max_features: int = 8192,
    log=lambda *_: None,
    pool_factory=None,
) -> tuple[list[PairMatches], float]:
    """一个进程池里匹配优先，提取只补空闲进程。

    像对仍按 group_match_jobs 分组，一组交给同一个进程，主人影像的搜索树只建一次。
    结果按原像对下标写回。显卡提特征时不走这里：批量 kNN 要等描述子齐。
    返回 (匹配, 特征墙钟)。特征墙钟停在最后一张提完，短于整段墙钟，两段重叠。
    """
    from collections import deque

    workers = max(1, int(workers))
    groups = group_match_jobs(pair_jobs)
    pending: set[int] = set()
    extract_left: deque = deque()
    for job in extract_jobs:
        if _feature_cached(job):
            continue
        pending.add(int(job[0]))
        extract_left.append(job)
    match_q: deque = deque()
    waiting: list = []
    for group in groups:
        if _group_images_ready(group, pending):
            match_q.append(group)
        else:
            waiting.append(group)

    log(f"匹配：CPU FLANN，{workers} 进程")
    log("同一张影像的搜索树只建一次")
    log("特征与匹配重叠调度：匹配优先，提取补空闲进程")

    n_extract = len(extract_jobs)
    total = len(pair_jobs)
    done_extract = n_extract - len(extract_left)
    done_match = 0
    slots: list = [None] * total
    t0 = time.time()
    last = t0
    feat_elapsed = 0.0 if done_extract == n_extract else None

    def _note(now: float) -> None:
        nonlocal last
        finished = done_match == total and done_extract == n_extract
        if finished or now - last >= 15.0:
            log(
                f"已提取 {done_extract}/{n_extract} 张，"
                f"已匹配 {done_match}/{total} 对，用时 {now - t0:.0f} 秒"
            )
            last = now

    if pool_factory is None:
        ctx = multiprocessing.get_context("spawn")
        pool_cm = ProcessPoolExecutor(
            max_workers=workers,
            mp_context=ctx,
            initializer=_match_init,
            initargs=(str(cache_dir), cameras, None, int(max_features)),
        )
    else:
        pool_cm = pool_factory(workers)
    with pool_cm as pool:
        inflight: dict = {}
        while True:
            while len(inflight) < workers and match_q:
                group = match_q.popleft()
                inflight[pool.submit(_match_group, group)] = ("match", group)
            while len(inflight) < workers and extract_left:
                job = extract_left.popleft()
                inflight[pool.submit(_extract_worker, job)] = ("extract", job)
            if not inflight:
                if waiting or extract_left or match_q:
                    raise RuntimeError("特征未完成，仍有像对不能匹配")
                break
            done_set, _pending = wait(set(inflight), return_when=FIRST_COMPLETED)
            now = time.time()
            for fut in done_set:
                kind, _payload = inflight.pop(fut)
                if kind == "match":
                    for orig, result in fut.result():
                        slots[orig] = result
                        done_match += 1
                else:
                    idx = int(fut.result())
                    pending.discard(idx)
                    done_extract += 1
                    if feat_elapsed is None and done_extract == n_extract:
                        feat_elapsed = now - t0
                    still = []
                    for group in waiting:
                        if _group_images_ready(group, pending):
                            match_q.append(group)
                        else:
                            still.append(group)
                    waiting = still
            _note(now)
    if feat_elapsed is None:
        feat_elapsed = time.time() - t0
    return [PairMatches(*r) for r in slots if r is not None], float(feat_elapsed)


class _FeatLRU:
    """像对按影像复用描述子，避免每对都重新解 npz。"""

    def __init__(self, cache_dir: Path, limit: int = 32, max_features: int = 8192):
        self.cache_dir = Path(cache_dir)
        self.limit = int(limit)
        self.max_features = int(max_features)
        self._data: OrderedDict[str, object] = OrderedDict()

    def get(self, path) -> object:
        key = str(path)
        if key in self._data:
            self._data.move_to_end(key)
            return self._data[key]
        feats = extract_file(Path(path), cache_dir=self.cache_dir, max_features=self.max_features)
        self._data[key] = feats
        if len(self._data) > self.limit:
            self._data.popitem(last=False)
        return feats


def _verify_init(cameras_by_band: dict) -> None:
    _limit_blas_threads()
    _limit_cv2_threads()
    _SHARED["cameras"] = cameras_by_band


def _verify_worker(job):
    i, j, idx, pts_a, pts_b, band = job
    cam = _SHARED["cameras"][band]
    inliers, model = geometric_verify(pts_a, pts_b, cam, cam)
    if int(inliers.sum()) < MIN_INLIERS:
        return None
    return (i, j, idx[inliers], model)


def _match_all_gpu(
    pair_jobs: list,
    workers: int,
    cache_dir: Path,
    cameras: dict,
    choice,
    *,
    max_features: int = 8192,
    log=lambda *_: None,
) -> list[PairMatches]:
    """单 CUDA 上下文精确 kNN；几何校验仍走 CPU MAGSAC。

    32 个进程各建一个 CUDA 上下文会把 T4 排队拖死。匹配应让一张卡吃满 GEMM。
    """
    from ms_mosaic.matching_gpu import cross_check as gpu_cross_check
    from ms_mosaic.ortho_gpu import limit_device_memory

    _limit_cv2_threads()
    limit_device_memory(choice.device, choice.budget_bytes)
    log(
        f"匹配走 GPU 精确 kNN（COLMAP exhaustive），1 个 CUDA 上下文；"
        f"几何校验 {workers} 进程 CPU MAGSAC"
    )
    cache = _FeatLRU(cache_dir, max_features=max_features)
    pending: list = []
    n_pairs = len(pair_jobs)
    t0 = time.time()
    for n, (i, j, path_i, path_j, band) in enumerate(pair_jobs, start=1):
        fi = cache.get(path_i)
        fj = cache.get(path_j)
        idx = gpu_cross_check(fi.descriptors, fj.descriptors, device=choice.device)
        if idx.shape[0] < MIN_INLIERS:
            continue
        pending.append(
            (i, j, idx, fi.keypoints[idx[:, 0], :2], fj.keypoints[idx[:, 1], :2], band)
        )
        if n % 500 == 0 or n == n_pairs:
            log(f"GPU kNN {n}/{n_pairs}，候选 {len(pending)} 对，{time.time() - t0:.1f}s")
    if not pending:
        return []
    ctx = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(
        max_workers=max(1, workers),
        mp_context=ctx,
        initializer=_verify_init,
        initargs=(cameras,),
    ) as pool:
        raw = list(pool.map(_verify_worker, pending, chunksize=8))
    return [PairMatches(*r) for r in raw if r is not None]

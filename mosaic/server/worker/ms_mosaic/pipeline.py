from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from ms_mosaic.band_graph import pick_reference
from ms_mosaic.compose import ms_worker_mb, raster_shot_map, render_band, render_ms_bands, write_band_product
from ms_mosaic.ortho import share_rectification
from ms_mosaic.memory import release_heap
from ms_mosaic.parallel import (
    ORTHO_BAND_WORKER_FACTOR,
    TILE_WORKER_MB,
    fit_concurrent,
    growth_since_now,
    headroom_mb,
    plan_ortho_band_pools,
    reserve_memory,
    resolve_workers,
    tile_worker_mb,
)

# 写出临时量：两张整幅布尔掩膜、补洞和条带量化。不含磁盘累加器被整幅读入后的页。
WRITE_BYTES_PER_CELL = 8


def band_write_mb(width: int, height: int, n_bands: int) -> int:
    """一个波段写出时会进常驻的估计（MB）。

    BandRaster 是磁盘 memmap。写出要逐条带读完整幅，页会进常驻：
    acc float32×通道 + wsum float32 + labels int16 + label_w float32，再加写出临时量。
    只按临时量预约会把 7 个波段一起放进 24 GB 引擎，主进程被系统杀掉。
    """
    per_cell = int(n_bands) * 4 + 10 + WRITE_BYTES_PER_CELL
    raw = max(1, int(width) * int(height) * per_cell >> 20)
    return headroom_mb(raw)


from ms_mosaic.dense import DenseConfig, compute_height_field
from ms_mosaic.dsm import (
    Dsm,
    MAX_FILL_GAP_M,
    aggregate_height_field,
    build_dsm,
    flatten_edge_z,
    load_reused_dsm,
    write_geotiff,
)
from ms_mosaic.grid import (
    ORTHO_OVER_DSM,
    Grid,
    coverage_from_footprints,
    delivery_match_factor,
    erode_coverage,
    estimate_dsm_gsd,
    estimate_native_gsd,
    estimate_z_margin_m,
    grid_from_footprints,
    ground_reference_z,
    smooth_coverage_mask,
)
from ms_mosaic.products import (
    EXTRAS_DIRNAME,
    PRODUCTS_DIRNAME,
    REPORT_PDF_NAME,
    RGB_BAND,
    group_name,
    match_lowfreq_to_reference,
    scale_mosaic_to_reference,
    seamline_geojson,
    write_kml,
    write_pseudocolor,
)
from ms_mosaic.qa import (
    band_rms_px,
    build_quality_payload,
    cameras_table,
    registered_image_ids,
    render_report_figures,
)
from ms_mosaic.report import write_report
from ms_mosaic.report_pdf import write_quality_pdf
from ms_mosaic.control import ControlState
from ms_mosaic.progress import NullReporter, ProgressReporter, global_percent_for, stage_index
from ms_mosaic.scene import resolve_wanted, transfer_band
from ms_mosaic.seamline import SeamConfig

COMMERCIAL_PRODUCTS = "拼图结果"
_log_lock = threading.Lock()


def _barrier(control: ControlState, reporter: ProgressReporter, stage: str) -> dict[str, Any] | None:
    flag = control.checkpoint_barrier(wait=False)
    if flag == "cancel":
        reporter.event("cancelled", stage_id=stage)
        return {"status": "cancelled", "completed_stage": stage}
    if flag == "pause":
        reporter.event("paused", stage_id=stage, message="已暂停，可继续运行")
        flag2 = control.checkpoint_barrier(wait=True)
        if flag2 == "cancel":
            reporter.event("cancelled", stage_id=stage)
            return {"status": "cancelled", "completed_stage": stage}
        reporter.event("running", stage_id=stage, message="已继续运行")
    return None


def _stop_here(stop_after: str | None, stage: str, payload: dict[str, Any], reporter: ProgressReporter) -> dict[str, Any] | None:
    if stop_after is None:
        return None
    if stage_index(stage) < stage_index(stop_after):
        return None
    reporter.event("awaiting_continue", stage_id=stage, message=f"{stage} 完成，等待继续")
    out = dict(payload)
    out["status"] = "awaiting_continue"
    out["completed_stage"] = stage
    return out


def _assert_out_outside_input(input_dir: Path, out_dir: Path) -> tuple[Path, Path]:
    """输入目录只读。成果必须写到输入目录之外。"""
    inp = input_dir.expanduser().resolve()
    out = out_dir.expanduser().resolve()
    if out == inp or inp in out.parents:
        raise ValueError(f"禁止写入输入目录 {inp}，请把 --output-dir 指到别处（例如 runs/）")
    return inp, out


def commercial_product_dir(input_dir: Path) -> Path | None:
    """查找输入目录上一级的「拼图结果」。主路径不自动调用，仅供显式对标。"""
    cand = Path(input_dir).expanduser().resolve().parent / COMMERCIAL_PRODUCTS
    return resolve_benchmark_dir(cand, required=False)


def pos_grid_views(block, dense_poses: dict) -> tuple[dict, dict]:
    """格网范围用 POS 外方位和块内初始内参，不用空三后的位姿/焦距。"""
    poses = {i: block.poses[i] for i in dense_poses if i in block.poses}
    band_of = {im.index: im.band for im in block.images}
    cameras = {}
    for i in poses:
        band = band_of.get(i)
        if band in block.cameras:
            cameras[i] = block.cameras[band]
    return cameras, poses


def resolve_grid_reference(path: Path | str | None) -> tuple[Path, Path | None] | None:
    """解析「锁定格网」的参考成果，返回 (DSM 路径, 正射路径或 None)。

    交付格网（GSD、原点、宽高）往往是任务书给定的规格，而不是由影像反推。
    给了参考成果就直接采用它的 transform，逐像元对比才有意义 —— 自动估计的
    GSD 与商业成品差 13%，原点也差半个像元，重采样后灰度相关系数只有 0.2，
    那个数字量的是格网错位而不是影像质量。

    只锁格网，不碰高程、覆盖与颜色；那些仍由本次影像自己算出来。
    """
    if path is None:
        return None
    cand = Path(path).expanduser().resolve()
    if cand.is_file():
        return cand, None
    dsm = cand / "DSM.tif"
    if not dsm.is_file():
        raise ValueError(f"锁定格网需要 DSM.tif：{cand}")
    ortho = cand / "Orthomosaic_pix_surf_group0.tif"
    return dsm, (ortho if ortho.is_file() else None)


def resolve_benchmark_dir(path: Path | str | None, *, required: bool = True) -> Path | None:
    """验收目录必须同时有 DSM.tif 和 RGB 正射。不传则走通用足迹格网。"""
    if path is None:
        return None
    cand = Path(path).expanduser().resolve()
    dsm = cand / "DSM.tif"
    rgb = cand / "Orthomosaic_pix_surf_group0.tif"
    if dsm.is_file() and rgb.is_file():
        return cand
    if required:
        raise ValueError(f"--benchmark-dir 缺少 DSM.tif 或 Orthomosaic_pix_surf_group0.tif：{cand}")
    return None


def _bind_job_memory(fn):
    """跑管线期间让分块并行读到这次任务的内存预算。"""
    from functools import wraps

    from ms_mosaic.memory import set_job_memory_gb

    @wraps(fn)
    def wrapper(*args, **kwargs):
        set_job_memory_gb(kwargs.get("memory_gb"))
        try:
            return fn(*args, **kwargs)
        finally:
            set_job_memory_gb(None)

    return wrapper


@_bind_job_memory
def run_mosaic(
    input_dir: Path,
    out_dir: Path,
    *,
    max_frames: int | None = None,
    max_index: int | None = None,
    dsm_gsd: float | None = None,
    ortho_scale: int | None = None,
    workers: int | None = None,
    workers_at: int | None = None,
    max_features: int | None = None,
    workers_dense: int | None = None,
    workers_ortho: int | None = None,
    memory_gb: float | None = None,
    bands: Sequence[str] | None = None,
    at_bands: Sequence[str] | None = None,
    cache_dir: Path | None = None,
    reuse_dsm: Path | None = None,
    benchmark_dir: Path | None = None,
    match_reference_color: bool = False,
    reporter: ProgressReporter | None = None,
    control: ControlState | None = None,
    start_stage: str | None = None,
    stop_after_stage: str | None = None,
    min_agl_m: float | None = None,
    max_tilt_deg: float | None = None,
    drop_white_panel: bool = True,
    require_pos: bool = True,
    excluded_shot_indexes=None,
    camera_source: str | None = None,
    pixel_size_um: float | None = None,
    sigma_xy_m: float | None = None,
    sigma_z_m: float | None = None,
    sigma_attitude_deg: float | None = None,
    outlier_threshold_px: float | None = None,
    calibrate_intrinsics: bool = True,
    ba_stage3: bool = True,
    n_layers: int | None = None,
    z_margin_m: float | None = None,
    spike_tolerance_m: float | None = None,
    max_fill_gap_m: float | None = None,
    color_correction: str | None = None,
    seamline_enabled: bool = True,
    write_pdf_report: bool = True,
    write_json_report: bool = True,
    products_dir_name: str | None = None,
    process_dir: Path | str | None = None,
    grid_reference: Path | str | None = None,
    terrain_margin_lo_m: float | None = None,
    terrain_margin_hi_m: float | None = None,
    terrain_min_half_span_m: float | None = None,
    radiometric_normalize: bool = False,
    edge_trim_m: float | None = None,
    flatten_edge_win_m: float | None = None,
    flatten_edge_band_m: float | None = None,
    seam_prefer_ids: tuple[int, ...] | None = None,
    seam_edit_path: Path | str | None = None,
) -> dict[str, Any]:
    """完整交付：空三 → DSM → 真正射 → 拼接线/融合 → 正射成果 + PDF 报告。

    出图只看输入航摄：GSD 由航高/焦距估计，覆盖取相片足迹。
    benchmark_dir 只写比对报告，不改格网、覆盖、颜色。
    match_reference_color 是调试套色，合格主路径不要开。
    """
    t0 = time.time()
    reporter = reporter or NullReporter()
    control = control or ControlState()
    start_stage = start_stage or "S0_io"
    input_dir, out_dir = _assert_out_outside_input(Path(input_dir), Path(out_dir))
    products_dir = out_dir / (products_dir_name or PRODUCTS_DIRNAME)
    extras_dir = Path(process_dir) if process_dir else out_dir / EXTRAS_DIRNAME
    at_workers = workers_at if workers_at is not None else (workers or 10)
    dense_workers = workers_dense if workers_dense is not None else workers
    ortho_workers = workers_ortho if workers_ortho is not None else workers
    fill_gap = MAX_FILL_GAP_M if max_fill_gap_m is None else float(max_fill_gap_m)
    rgb_gain = (color_correction or "off").strip().lower() not in ("off", "false", "0", "none")
    seam_cfg = SeamConfig(prefer_ids=tuple(int(i) for i in (seam_prefer_ids or ())))
    products_dir.mkdir(parents=True, exist_ok=True)
    extras_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = Path(cache_dir) if cache_dir is not None else out_dir / "cache" / "features"

    timings: dict[str, float] = {}

    # 当前阶段。日志行随事件写入数据库，刷屏的块进度不发。
    held_stage = {"id": None}

    def log(msg: str) -> None:
        with _log_lock:
            print(msg, flush=True)
        stage_id = held_stage["id"]
        if not stage_id or ("/" in msg and "块" in msg and "进程" not in msg):
            return
        try:
            reporter.event("stage_log", stage_id=stage_id, message=msg)
        except Exception:
            pass

    def enter(stage_id: str, message: str = "") -> None:
        held_stage["id"] = stage_id
        reporter.stage_start(stage_id, message)

    from ms_mosaic.checkpoint import checkpoint_path, resolve_sparse, should_reuse_at
    from ms_mosaic.memory import oom_backoff

    reuse_at = should_reuse_at(start_stage, checkpoint_path(cache_dir))
    report_catalog = stage_index(start_stage) <= stage_index("S1_catalog")
    catalog_elapsed = [0.0]
    if report_catalog:
        enter("S1_catalog", "影像编目与筛选")

    def finish_catalog(elapsed_s: float) -> None:
        catalog_elapsed[0] = max(0.0, elapsed_s)
        if report_catalog:
            reporter.stage_done("S1_catalog", catalog_elapsed[0])

    enter("S2_at", "复用空三检查点" if reuse_at else "空三 / 稀疏重建")
    backoff = oom_backoff()
    if backoff:
        log(f"上次计算因内存不足被系统结束，本次并发按内存预算的 1/{1 << backoff} 安排")
    t = time.perf_counter()
    sparse = resolve_sparse(
        input_dir,
        cache_dir,
        start_stage=start_stage,
        max_index=max_index,
        max_frames=max_frames,
        workers=at_workers,
        memory_gb=memory_gb,
        max_features=max_features,
        min_agl_m=min_agl_m,
        max_tilt_deg=max_tilt_deg,
        drop_white_panel=drop_white_panel,
        require_pos=require_pos,
        excluded_shot_indexes=excluded_shot_indexes,
        sigma_xy_m=sigma_xy_m,
        sigma_z_m=sigma_z_m,
        sigma_attitude_deg=sigma_attitude_deg,
        outlier_threshold_px=outlier_threshold_px,
        calibrate_intrinsics=calibrate_intrinsics,
        ba_stage3=ba_stage3,
        at_bands=at_bands,
        camera_source=camera_source,
        pixel_size_um=pixel_size_um,
        log=log,
        on_catalog_done=finish_catalog if report_catalog else None,
    )
    catalog_s = float(sparse.timings.get("catalog") or catalog_elapsed[0] or 0.0)
    if report_catalog:
        timings["catalog"] = catalog_s
    timings["at"] = 0.0 if reuse_at else max(0.0, time.perf_counter() - t - catalog_s)
    reporter.progress("S2_at", 100, global_percent_for("S2_at", 100), "空三完成")
    reporter.stage_done("S2_at", timings["at"])
    if not reuse_at:
        early = _barrier(control, reporter, "S2_at")
        if early:
            return early
        early = _stop_here(stop_after_stage, "S2_at", {"timings": timings, "n_shots": sparse.counts.get("n_usable")}, reporter)
        if early:
            return early
    block = sparse.block
    at = sparse.at
    discovered = block.band_order()
    wanted = resolve_wanted(bands, discovered)
    if not wanted:
        raise ValueError("数据里没有可正射的波段")
    log(f"波段 {len(discovered)} 个：{'/'.join(discovered)}")
    if wanted != discovered:
        log(f"本次正射 {len(wanted)} 个：{'/'.join(wanted)}")
    try:
        from ms_mosaic.band_registry import write_manifest

        manifest_path = write_manifest(extras_dir / "band_manifest.json", discovered)
        log(f"波段清单已写出 {manifest_path.name}，几何主波段 {block.primary_band()}")
    except OSError as exc:
        log(f"波段清单未写出：{exc}")
    # 空三可含全部波段影像；密集/足迹仍只用几何主波段，避免同曝光多镜头重复撑大范围
    primary_ids = {im.index for im in block.primary()}
    dense_poses = {i: p for i, p in sparse.poses.items() if i in primary_ids}
    dense_paths = {i: sparse.image_paths[i] for i in dense_poses if i in sparse.image_paths}
    if not dense_poses:
        dense_poses = dict(sparse.poses)
        dense_paths = dict(sparse.image_paths)

    t = time.perf_counter()
    pts = sparse.points
    # 参考面取覆盖区按面积加权的稳健地形面：稀疏点密度在纹理强的地方高出几十倍，
    # 直接取中位数会被那一小块区域拉走，估出的航高偏大、GSD 偏粗。
    ground_z = ground_reference_z(pts) if len(pts) else block.ground_z
    cams = {i: sparse.camera for i in dense_poses}
    ref_dir = resolve_benchmark_dir(benchmark_dir, required=benchmark_dir is not None)
    if match_reference_color and ref_dir is None:
        raise ValueError("--match-reference-color 需要同时指定 --benchmark-dir")
    if radiometric_normalize and ref_dir is None:
        raise ValueError("辐射归一化需要同时指定 benchmark_dir 作为档位参考")
    lock = resolve_grid_reference(grid_reference)
    ortho_grid = None
    if lock is not None:
        lock_dsm, lock_ortho = lock
        grid = Grid.from_raster(lock_dsm)
        dsm_gsd = grid.gsd
        if lock_ortho is not None:
            ortho_grid = Grid.from_raster(lock_ortho)
        log(
            f"锁定交付格网：GSD={grid.gsd:.15f} 宽高={grid.width}×{grid.height} "
            f"正射={'锁定' if ortho_grid is not None else '按 DSM 一半'}"
        )
    else:
        if dsm_gsd is None:
            # 只有相对航高的相机（Wayho）提交时不锁分辨率，空三后按实际离地高度和自标定焦距定
            dsm_gsd = estimate_dsm_gsd(sparse.camera, dense_poses, ground_z, ortho_scale)
            log(
                f"DSM GSD 由空三后离地高度/焦距估计为 {dsm_gsd:.6f} m"
                f"（{ortho_scale or 1} 倍原始分辨率，正射为其一半）"
            )
        # 范围用 POS 足迹和提交时参考面，与冻结 GSD 同一原则。空三后外方位
        # 微漂会让足迹并集差 1～6 个像元，比对报告就变成「范围/宽高未达标」。
        pos_cams, pos_poses = pos_grid_views(block, dense_poses)
        if pos_poses:
            grid = grid_from_footprints(pos_cams, pos_poses, block.ground_z, dsm_gsd, block.crs)
            log("格网范围按 POS 足迹锁定，不随空三外方位漂移")
        else:
            grid = grid_from_footprints(cams, dense_poses, ground_z, dsm_gsd, block.crs)
    native = estimate_native_gsd(sparse.camera, dense_poses, ground_z)
    log(
        f"处理记录：原始分辨率 {native:.6f} m/px，拼图分辨率 {float(dsm_gsd) * ORTHO_OVER_DSM:.6f} m/px，"
        f"DSM {float(dsm_gsd):.6f} m"
    )
    coverage = smooth_coverage_mask(
        coverage_from_footprints(grid, cams, dense_poses, ground_z), grid.gsd
    )
    trim = 0.0 if edge_trim_m is None else float(edge_trim_m)
    if trim > 0:
        coverage = erode_coverage(coverage, grid.gsd, trim)
        log(f"交付覆盖从足迹外缘往里收 {trim:.1f} m（裁掉单视斜视边）")
    if ref_dir is not None:
        log(f"验收参考仅用于比对：{ref_dir}")
    field = None
    if reuse_dsm is not None:
        enter("S3_dense", f"复用 DSM {reuse_dsm}")
        src = Path(reuse_dsm).expanduser().resolve()
        coverage = None
        dsm, reuse_quality = load_reused_dsm(src, trusted=None)
        grid = dsm.grid
        coverage = smooth_coverage_mask(
            coverage_from_footprints(grid, cams, dense_poses, ground_z), grid.gsd
        )
        if trim > 0:
            coverage = erode_coverage(coverage, grid.gsd, trim)
        if reuse_quality["mode"] != "trusted":
            dsm, reuse_quality = load_reused_dsm(
                src,
                trusted=False,
                coverage=coverage,
                ref_z=pts[:, 2],
                max_fill_gap_m=fill_gap,
                margin_lo_m=terrain_margin_lo_m,
                margin_hi_m=terrain_margin_hi_m,
                min_half_span_m=terrain_min_half_span_m,
            )
        extras_dir.mkdir(parents=True, exist_ok=True)
        reuse_path = extras_dir / "dsm_reuse_quality.json"
        try:
            import json

            reuse_path.write_text(json.dumps(reuse_quality, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
        timings["dense"] = 0.0
        if reuse_quality["mode"] == "trusted":
            log(
                f"复用 DSM {src}，按可信成果原样读取，有效 {dsm.stats['fill_ratio']:.3f}，"
                f"高程变化 {reuse_quality['changed_valid_pixels']}，掩膜变化 {reuse_quality['mask_changed_pixels']}"
            )
        else:
            log(f"复用外部 DSM {src}，仅在计算副本上处理，有效 {dsm.stats['fill_ratio']:.3f}")
        reporter.stage_done("S3_dense", 0.0)
    else:
        enter("S3_dense", "密集匹配")
        z_margin = float(z_margin_m) if z_margin_m is not None else estimate_z_margin_m(pts)
        if z_margin_m is None:
            log(f"高程搜索半宽 {z_margin:.1f} m（由稀疏点起伏估计）")
        else:
            log(f"高程搜索半宽 {z_margin:.1f} m（方案指定）")
        dense_cfg = DenseConfig(workers=dense_workers, z_margin_m=z_margin)
        if n_layers is not None:
            dense_cfg.n_layers = int(n_layers)
        if max_tilt_deg is not None:
            dense_cfg.max_tilt_deg = float(max_tilt_deg)
        match_gsd = 2.0 * float(native)
        factor = 1 if lock is not None else delivery_match_factor(float(grid.gsd), match_gsd)
        match_grid = grid if factor == 1 else grid.refine(1.0 / factor)
        if factor > 1:
            log(
                f"交付 DSM {grid.gsd:.4f} m 粗于匹配所需 {match_gsd:.4f} m，"
                f"密集匹配在 {match_grid.gsd:.4f} m（{match_grid.width}×{match_grid.height}）上做，"
                f"再按 {factor}×{factor} 块平均收成交付格网"
            )
        field = compute_height_field(
            match_grid,
            pts,
            {i: sparse.camera for i in dense_poses},
            dense_poses,
            dense_paths,
            cfg=dense_cfg,
            log=log,
            workers=dense_workers,
        )
        if factor > 1:
            fine_ratio = float(np.isfinite(field.z).mean()) if field.z.size else 0.0
            field = aggregate_height_field(field, grid, factor)
            log(
                f"交付格网有效 {float(np.isfinite(field.z).mean()):.1%}"
                f"（细格网 {fine_ratio:.1%}，无效值不参与块平均）"
            )
        timings["dense"] = time.perf_counter() - t
        reporter.stage_done("S3_dense", timings["dense"])
        early = _barrier(control, reporter, "S3_dense")
        if early:
            return early
        early = _stop_here(stop_after_stage, "S3_dense", {"timings": timings}, reporter)
        if early:
            return early
        dsm_kw: dict[str, Any] = {
            "coverage": coverage,
            "max_fill_gap_m": fill_gap,
            "clip_to_coverage": True,
            # 合理高程带必须用空三点定，不能用 DSM 自身的中值 ± MAD：本测区
            # 后者给出上限 1806 m，而地形最高 1830 m，山顶被整片裁成空洞再从
            # 低处补回来，最高一成地面因此偏低 23 m。空三点 p99+50 给出 1848 m。
            "ref_z": pts[:, 2],
            "margin_lo_m": terrain_margin_lo_m,
            "margin_hi_m": terrain_margin_hi_m,
            "min_half_span_m": terrain_min_half_span_m,
        }
        if spike_tolerance_m is not None:
            dsm_kw["tolerance_m"] = float(spike_tolerance_m)
        dsm = build_dsm(field, **dsm_kw)
        # 高程场已抄进 DSM。格网数组留到正射会占住常驻，计算进程就被系统回收。
        field.z = np.empty(0, np.float32)
        field.confidence = np.empty(0, np.float32)
        field.view_count = np.empty(0, np.int32)
        release_heap()

    t = time.perf_counter()
    enter("S4_dsm", "写出 DSM")
    dsm_path = write_geotiff(dsm, products_dir / "DSM.tif")
    timings["dsm"] = time.perf_counter() - t
    reporter.stage_done("S4_dsm", timings["dsm"])
    early = _barrier(control, reporter, "S4_dsm")
    if early:
        early.update({"files": {"dsm": str(dsm_path)}, "timings": timings})
        return early
    early = _stop_here(
        stop_after_stage,
        "S4_dsm",
        {"files": {"dsm": str(dsm_path)}, "timings": timings, "n_shots": sparse.counts.get("n_usable")},
        reporter,
    )
    if early:
        return early

    if stage_index(start_stage) > stage_index("S5_ortho"):
        pass

    if ortho_grid is None:
        ortho_grid = dsm.grid.refine(ORTHO_OVER_DSM)
    enter("S5_ortho", f"正射波段 {wanted}")
    files: dict[str, Any] = {"bands": {}, "dsm": str(dsm_path), "mosaic_dir": str(products_dir)}
    rgb_raster = None
    t_ortho = time.perf_counter()
    # 贴边采样面只跟 DSM 有关，各波段相同。算一次，避免每个波段各滤一遍同一张高程。
    ortho_z = flatten_edge_z(
        dsm.z,
        dsm.grid.gsd,
        win_m=40.0 if flatten_edge_win_m is None else float(flatten_edge_win_m),
        band_m=80.0 if flatten_edge_band_m is None else float(flatten_edge_band_m),
    )

    from ms_mosaic.seam_edit import load_seam_edits, translate_edits

    seam_edits = load_seam_edits(seam_edit_path, ortho_grid) if seam_edit_path else []
    if seam_edits:
        log(f"拼接线按图上圈定的 {len(seam_edits)} 块锁定来源影像，其余仍由图割决定")
    geometry_primary = block.primary_band()
    color_to_shot = {im.index: im.shot_index for im in block.by_band(geometry_primary)}

    def _edits_for(band: str):
        if not seam_edits or band == geometry_primary:
            return seam_edits
        shot_to_image = {im.shot_index: im.index for im in block.by_band(band)}
        return translate_edits(seam_edits, color_to_shot, shot_to_image)

    align = None
    if geometry_primary in block.cameras and any(b != geometry_primary for b in wanted):
        from ms_mosaic.band_align import align_block

        align = align_block(
            block,
            workers=at_workers,
            cache_path=cache_dir / "band_align.json",
            feature_cache_dir=cache_dir,
            max_features=max_features,
            log=log,
        )

    def _band_geometry(band: str):
        """该波段的内参、外方位、影像路径和到几何主波段像方的单应（未配准为 None）。"""
        aligned = align is not None and band != geometry_primary and band in align.rig
        cameras, poses, paths = transfer_band(block, at.cameras, at.poses, band, aligned=aligned)
        if not aligned:
            return cameras, poses, paths, None
        warps = align.for_band(poses)
        cameras = {i: c for i, c in cameras.items() if i in warps}
        poses = {i: p for i, p in poses.items() if i in warps}
        paths = {i: p for i, p in paths.items() if i in warps}
        return cameras, poses, paths, warps

    def _run_band(
        band: str,
        band_workers: int | None,
        per_worker_mb: int | None = None,
        shot_labels=None,
    ):
        cameras, poses, paths, warps = _band_geometry(band)
        if not poses:
            log(f"跳过 {band}：没有对应的空三外方位")
            return None
        log(f"=== 正射 {group_name(band, discovered)} ({band})  {len(poses)} 张 ===")
        shot_of = {im.index: im.shot_index for im in block.by_band(band) if im.index in poses}
        raster = render_band(
            ortho_grid,
            ortho_z,
            dsm.grid,
            cameras,
            poses,
            paths,
            band=band,
            workers=band_workers,
            gain=rgb_gain if band == RGB_BAND else False,
            log=log,
            seam_cfg=seam_cfg,
            seam_edits=_edits_for(band),
            bands_order=discovered,
            per_worker_mb=per_worker_mb,
            warps=warps,
            shot_of=shot_of,
            shot_labels=shot_labels,
        )
        if band == RGB_BAND and ref_dir is not None and (radiometric_normalize or match_reference_color):
            # 全局仿射辐射归一化：只改档位，不动纹理与局部对比。自研输出忠实于
            # 源 JPG（G 均值 114.3，源 107.4），商业是减掉暗电平后的档位
            # （G 91.1，饱和 0）。实测校正后分位残差 0.9–1.7 DN、饱和率 0%。
            # 验收套色要整幅统计，只在显式开启的调试路径整幅读入
            ref_rgb = ref_dir / "Orthomosaic_pix_surf_group0.tif"
            mosaic = scale_mosaic_to_reference(raster.to_array(), ortho_grid, ref_rgb)
            if match_reference_color:
                # 低频替换会把参考的低频底搬过来，属调试手段，不进交付主路径
                mosaic = match_lowfreq_to_reference(mosaic, ortho_grid, ref_rgb)
            return band, raster, mosaic
        return band, raster, None

    ms_fill = {"known": None, "take": None}

    def _write_band(band: str, raster, mosaic):
        """量化、补洞并写成 GeoTIFF。不改 files，可在别的线程里跑。"""
        import rasterio

        out_path = products_dir / group_name(band, discovered)
        # 整幅读累加器会把页打进常驻，预约按这个量，避免别的池在写出时再扩
        n_ch = int(raster.n_bands) if raster is not None and hasattr(raster, "n_bands") else 1
        write_mb = band_write_mb(ortho_grid.width, ortho_grid.height, n_ch)
        known_mask = ms_fill["known"]
        take_mask = ms_fill["take"]
        with reserve_memory(write_mb, growth_since_now()):
            # 每个文件一个 GDAL 数据集。Env 把错误栈留在本线程，不和别的波段串。
            with rasterio.Env():
                # 足迹已按 edge_trim_m 收过，这里只清 RGB 全 0，不再二次腐蚀
                write_band_product(
                    mosaic if mosaic is not None else raster,
                    ortho_grid,
                    band,
                    out_path,
                    trim_m=0,
                    known_mask=known_mask,
                    take_mask=take_mask,
                )
        return out_path

    def _publish_band(band: str, raster, out_path) -> None:
        files["bands"][band] = str(out_path)
        log(f"已写出 {out_path.name}（{band} 完成）")
        keep = band == RGB_BAND or band == geometry_primary
        if keep:
            files["rgb"] = str(out_path)
            nonlocal rgb_raster
            if rgb_raster is not None and rgb_raster is not raster:
                rgb_raster.close()
            rgb_raster = raster
        else:
            raster.close()

    def _commit_band(band: str, raster, mosaic) -> None:
        try:
            out_path = _write_band(band, raster, mosaic)
            _publish_band(band, raster, out_path)
        except BaseException:
            raster.close()
            raise

    rgb_bands = [b for b in wanted if b == RGB_BAND]
    ms_bands = [b for b in wanted if b != RGB_BAND]
    ms_cam = next((block.cameras[b] for b in ms_bands if b in block.cameras), None)
    # 配准过的多光谱在缓存里是 float32
    ms_px_bytes = 4 if align is not None else 2
    tile_n = resolve_workers(
        ortho_workers,
        per_worker_mb=tile_worker_mb(ms_cam.width * ms_cam.height * ms_px_bytes) if ms_cam is not None else None,
    )
    ms_specs = []
    ms_warps: dict[str, dict] = {}
    for band in ms_bands:
        cameras, poses, paths, warps = _band_geometry(band)
        if not poses:
            log(f"跳过 {band}：没有对应的空三外方位")
            continue
        shot_of = {im.index: im.shot_index for im in block.by_band(band) if im.index in poses}
        ms_specs.append((band, cameras, poses, paths, shot_of))
        if warps:
            ms_warps[band] = warps
    def _band_aligned(band: str) -> bool:
        if align is None:
            return True
        if band == getattr(align, "ref_band", None):
            return True
        return band in align.rig

    share_specs = [item for item in ms_specs if _band_aligned(item[0])]
    loose_specs = [item for item in ms_specs if not _band_aligned(item[0])]
    groups = [(c, p, s) for _, c, p, _, s in share_specs]
    # 几何共用与是否开 GPU 无关：GPU 正射没有 geom_cache，关掉共用会让每个波段
    # 各算一遍投影/遮挡。S810 的 7 个波段因此会从约 80 分钟回到数小时。
    share = len(share_specs) > 1 and share_rectification(groups)
    held_ms = None
    shot_labels = None
    source_consistency: dict[str, dict] = {}
    shot_of_by_band = {name: shot_of for name, *_rest, shot_of in ms_specs}
    # 人工圈定已经写进参考拼接线，Color 仍沿用同一来源曝光。
    color_follow = bool(rgb_bands)
    if loose_specs:
        log(
            "波段配准未进入共用几何："
            + "、".join(item[0] for item in loose_specs)
            + "。这些波段仍沿用参考来源曝光，并记为低置信"
        )
        if align is not None:
            align.low_confidence += len(loose_specs)

    def _ms_seam_reference(names: list[str]) -> str | None:
        if not names:
            return None
        try:
            return pick_reference(names)
        except ValueError:
            return names[len(names) // 2]

    def _capture_shot_labels(band: str, raster, shot_of: dict):
        nonlocal shot_labels
        if raster is None:
            return
        shot_labels = raster_shot_map(raster, shot_of)
        source_consistency[band] = {
            "role": "reference",
            "sourced_pixels": int((shot_labels >= 0).sum()),
        }
        if color_follow:
            log(f"Color 正射沿用 {band} 的来源曝光")
        else:
            log(f"多光谱正射沿用 {band} 的来源曝光")

    def _record_source_consistency(band: str, raster, shot_of: dict) -> None:
        if raster is None or shot_labels is None:
            return
        from ms_mosaic.band_alignment_qa import compare_source_maps

        current = raster_shot_map(raster, shot_of)
        stats = compare_source_maps(shot_labels, current)
        stats["role"] = "follow"
        source_consistency[band] = stats
        ratio = stats.get("mismatch_ratio")
        log(
            f"{band} 来源曝光相对参考：比较 {stats.get('compared_pixels')} 像元，"
            f"不一致 {stats.get('mismatch_pixels')}，"
            f"比例 {'—' if ratio is None else f'{ratio:.4f}'}"
        )

    if share:
        names = [name for name, *_ in share_specs]
        share_n = resolve_workers(
            ortho_workers,
            per_worker_mb=(
                ms_worker_mb(ms_cam.width * ms_cam.height * ms_px_bytes, len(ms_specs))
                if ms_cam is not None
                else None
            ),
        )
        log(
            f"多光谱正射几何共用 {'/'.join(names)}，{share_n} 进程。"
            f"拼接线在参考波段上图割一次，其余波段按同一曝光沿用"
        )
        # 与日志时间戳同一只钟。perf_counter 在 Docker 虚拟机里会偏慢，界面按起止入账。
        t_share = time.time()
        rasters = render_ms_bands(
            ortho_grid,
            ortho_z,
            dsm.grid,
            share_specs,
            workers=share_n,
            log=log,
            seam_cfg=seam_cfg,
            seam_edits_by_band={name: _edits_for(name) for name in names},
            warps_by_band={name: ms_warps[name] for name in names if name in ms_warps},
            unstable=getattr(align, "unstable", None),
        )
        # 这些波段在同一轮块循环里算完。先记下计算耗时，再逐波段写出，
        # 避免界面把整段计算记到第一个写出的波段上。
        log(f"多光谱正射计算完成，{time.time() - t_share:.1f}s")
        ref = _ms_seam_reference(list(rasters))
        if ref is not None and ref in rasters:
            shot_of = next(item[4] for item in ms_specs if item[0] == ref)
            _capture_shot_labels(ref, rasters[ref], shot_of)
        if loose_specs:
            for band, *_ in loose_specs:
                got = _run_band(band, ortho_workers, shot_labels=shot_labels)
                if got:
                    rasters[band] = got[1]
        for band, raster in rasters.items():
            if source_consistency.get(band, {}).get("role") == "reference":
                continue
            _record_source_consistency(band, raster, shot_of_by_band.get(band) or {})
        held_ms = rasters
    else:
        if len(ms_specs) > 1:
            log("多光谱内参或外方位不一致，分波段正射")
            # 单进程估计放大，并留出一个波段写出整幅的内存。几个波段一起按缓存估计开工时，
            # 剩余会被占满，算完一个波段再写出就会把别的波段的进程收掉。
            base_mb = (
                tile_worker_mb(ms_cam.width * ms_cam.height * ms_px_bytes)
                if ms_cam is not None
                else TILE_WORKER_MB
            )
            inflated = base_mb * ORTHO_BAND_WORKER_FACTOR
            write_mb = band_write_mb(ortho_grid.width, ortho_grid.height, 1)
            with reserve_memory(write_mb, growth_since_now()):
                n_par, per = plan_ortho_band_pools(len(ms_specs), tile_n, base_mb)
                ref = _ms_seam_reference([name for name, *_ in ms_specs])
                remain = [item for item in ms_specs if item[0] != ref]
                held = {}
                if ref is not None:
                    got = _run_band(ref, per, inflated)
                    if got:
                        shot_of = next(item[4] for item in ms_specs if item[0] == ref)
                        _capture_shot_labels(ref, got[1], shot_of)
                        held[ref] = got[1]
                if n_par > 1 and remain:
                    log(
                        f"多光谱正射并发 {n_par} 波段 × {per} 进程"
                        f"（单进程按 {inflated} MB 估计，并留出写出 {write_mb} MB）"
                    )
                    with ThreadPoolExecutor(max_workers=n_par) as pool:
                        futs = [
                            pool.submit(_run_band, band, per, inflated, shot_labels)
                            for band, *_ in remain
                        ]
                        for fut in as_completed(futs):
                            got = fut.result()
                            if got:
                                held[got[0]] = got[1]
                else:
                    for band, *_ in remain:
                        got = _run_band(band, per, inflated, shot_labels=shot_labels)
                        if got:
                            held[got[0]] = got[1]
                for band, raster in held.items():
                    if source_consistency.get(band, {}).get("role") != "reference":
                        shot_of = next(item[4] for item in ms_specs if item[0] == band)
                        _record_source_consistency(band, raster, shot_of)
                held_ms = held
        else:
            for band, *_ in ms_specs:
                got = _run_band(band, ortho_workers)
                if got:
                    if color_follow:
                        shot_of = next(item[4] for item in ms_specs if item[0] == band)
                        _capture_shot_labels(band, got[1], shot_of)
                    _commit_band(*got)
    color_got = None
    for band in rgb_bands:
        got = _run_band(band, ortho_workers, shot_labels=shot_labels)
        if got:
            color_shot_of = {im.index: im.shot_index for im in block.by_band(band)}
            _record_source_consistency(band, got[1], color_shot_of)
            color_got = got
    if held_ms:
        from ms_mosaic.compose import shared_fill_masks

        fill_bands = dict(held_ms)
        if color_got is not None:
            fill_bands[color_got[0]] = color_got[1]
        if len(fill_bands) >= 2:
            known, take = shared_fill_masks(fill_bands, ortho_grid)
            ms_fill["known"] = known
            ms_fill["take"] = take
            log("多光谱与 Color 按共同有效区补洞，各波段使用同一来源像元")
        pending = list(held_ms.items())
        try:
            if len(pending) <= 1:
                for band, raster in pending:
                    _commit_band(band, raster, None)
            else:
                n_ch = max(int(raster.n_bands) for _, raster in pending)
                per_mb = band_write_mb(ortho_grid.width, ortho_grid.height, n_ch)
                n_write = fit_concurrent(len(pending), per_mb)
                if n_write >= len(pending):
                    log(f"多光谱 {len(pending)} 个波段同时写出")
                else:
                    log(
                        f"多光谱 {len(pending)} 个波段分批写出，同时 {n_write} 个"
                        f"（每个约 {per_mb} MB）"
                    )

                def _write_ms(band, raster):
                    try:
                        return _write_band(band, raster, None)
                    finally:
                        raster.close()

                with ThreadPoolExecutor(max_workers=n_write) as pool:
                    futs = {
                        pool.submit(_write_ms, band, raster): (band, raster)
                        for band, raster in pending
                    }
                    for fut in as_completed(futs):
                        band, raster = futs[fut]
                        _publish_band(band, raster, fut.result())
        except BaseException:
            for _, raster in pending:
                raster.close()
            raise
    if color_got is not None:
        _commit_band(*color_got)
    if rgb_raster is not None:
        rgb_raster.evict()
        release_heap()
        log("彩色正射累加器页已退回")
    timings["ortho"] = time.perf_counter() - t_ortho
    if files.get("bands") and len(files["bands"]) >= 2:
        try:
            import shutil

            from ms_mosaic.band_alignment_qa import check_channel_alignment

            quality_src = cache_dir / "band_align_quality.json"
            if quality_src.is_file():
                shutil.copyfile(quality_src, extras_dir / "band_align_quality.json")
                files["band_align_quality"] = str(extras_dir / "band_align_quality.json")
            qa_path = extras_dir / "channel_alignment.json"
            log("通道对齐检查：开始检查已写出的正射波段")
            channel_qa = check_channel_alignment(files["bands"], qa_path)
            files["channel_alignment"] = str(qa_path)
            if qa_path.is_file():
                import json

                from ms_mosaic.band_alignment_qa import MAX_SOURCE_MISMATCH_RATIO

                saved = json.loads(qa_path.read_text(encoding="utf-8"))
                saved["source_consistency"] = source_consistency
                failed = list(saved.get("failed_comparisons") or [])
                for band, stats in source_consistency.items():
                    if stats.get("role") == "reference":
                        continue
                    ratio = stats.get("mismatch_ratio")
                    compared = int(stats.get("compared_pixels") or 0)
                    if compared <= 0 or ratio is None or float(ratio) > MAX_SOURCE_MISMATCH_RATIO:
                        failed.append(f"{band} 来源曝光与参考不一致")
                if align is not None and align.low_confidence:
                    log(f"波段配准仍有 {align.low_confidence} 张低置信影像，通道对齐不能据此判为达标")
                    saved["low_confidence_images"] = int(align.low_confidence)
                    failed.append("存在低置信配准")
                if failed:
                    saved["status"] = "failed"
                saved["failed_comparisons"] = failed
                qa_path.write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
                channel_qa = saved
            log(
                f"通道对齐检查：{channel_qa.get('status')}，"
                f"未通过项 {channel_qa.get('failed_comparisons') or '无'}，详见 {qa_path.name}"
            )
            for name, stats in (channel_qa.get("comparisons") or {}).items():
                median = stats.get("median")
                p95 = stats.get("p95")
                log(
                    f"通道对齐 {name}：可测 {stats.get('count')} 个窗口，"
                    f"中位 {'—' if median is None else f'{median:.2f}'} px，"
                    f"P95 {'—' if p95 is None else f'{p95:.2f}'} px，"
                    f"复核确认超过 2 px 的窗口 {stats.get('confirmed_over_2px')} 个，"
                    f"低响应 {stats.get('low_response_windows')} 个"
                )
        except Exception as exc:
            log(f"通道对齐检查未完成（成果已写出）：{exc}")
    reporter.stage_done("S5_ortho", timings["ortho"])
    early = _barrier(control, reporter, "S5_ortho")
    if early:
        if rgb_raster is not None:
            rgb_raster.close()
        early["files"] = files
        return early
    early = _stop_here(
        stop_after_stage,
        "S5_ortho",
        {"files": files, "timings": timings, "n_shots": sparse.counts.get("n_usable")},
        reporter,
    )
    if early:
        if rgb_raster is not None:
            rgb_raster.close()
        return early

    t_report = time.perf_counter()
    enter("S6_report", "质量报告")
    pc_path = write_pseudocolor(dsm.z, dsm.grid, extras_dir / "DSM_pseudocolor.tif")
    kml_path = write_kml(ortho_grid, extras_dir / "area.kml", image=Path(files.get("rgb", "DSM.tif")).name)
    files["pseudocolor"] = str(pc_path)
    files["kml"] = str(kml_path)
    if rgb_raster is not None:
        try:
            if seamline_enabled:
                seam_path = seamline_geojson(
                    rgb_raster.labels, ortho_grid, rgb_raster.views, extras_dir / "seamlines.geojson"
                )
                files["seamlines"] = str(seam_path)
        finally:
            rgb_raster.close()
            rgb_raster = None

    n_shots = sparse.counts.get("n_usable", len(block.primary()))
    # 复用检查点时 keypoint_counts 可能为空：从特征缓存补齐，保证全波段统计
    kp_counts = dict(sparse.keypoint_counts or {})
    if len(kp_counts) < len(sparse.image_paths):
        from ms_mosaic.features import MAX_FEATURES, load_keypoints

        feature_limit = MAX_FEATURES if max_features is None else int(max_features)
        for idx, path in sparse.image_paths.items():
            if idx in kp_counts:
                continue
            try:
                kp_counts[idx] = len(
                    load_keypoints(Path(path), cache_dir=cache_dir, max_features=feature_limit)
                )
            except Exception:
                kp_counts[idx] = 0
    reg_ids = registered_image_ids(at, sparse.tracks)
    cam_info = cameras_table(
        block,
        at,
        at.stats.get("rms_reprojection_px"),
        registered=reg_ids,
        rms_by_band=band_rms_px(block, at),
    )
    payload = build_quality_payload(
        input_dir=input_dir,
        block=block,
        at=at,
        tracks=sparse.tracks,
        matches=sparse.matches,
        keypoint_counts=kp_counts,
        dsm=dsm,
        dense_stats=field.stats if field is not None else {"reused_dsm": True, **{k: dsm.stats[k] for k in ("n_valid", "fill_ratio") if k in dsm.stats}},
        files=files,
        timings=timings,
        elapsed_s=time.time() - t0,
        n_scanned=sparse.counts.get("n_shots", 0),
        n_usable=n_shots,
        cameras_info=cam_info,
        color_correction="RGB 开启，多光谱关闭" if rgb_gain else "关闭",
    )
    primary = [im for im in block.primary() if im.index in at.poses]
    primary_cam = at.cameras.get(block.primary_band()) or next(iter(at.cameras.values()), None)
    color_cams = {im.index: primary_cam for im in primary} if primary_cam is not None else {}
    color_poses = {im.index: at.poses[im.index] for im in primary}
    payload["figures"] = render_report_figures(
        fig_dir=out_dir / "report" / "figures",
        files=files,
        gps_rows=payload.get("gps_rows") or [],
        cameras=color_cams,
        poses=color_poses,
        points=at.points,
        ground_z=float(dsm.stats.get("z_median", block.ground_z)),
        grid=dsm.grid,
    )
    payload["method"] = "AT + object-space MVS + true ortho + graph-cut seam + Laplacian blend"
    if write_json_report:
        paths = write_report(out_dir, payload)
        files["report_json"] = paths["report_json"]
        files["report_md"] = paths["report_md"]
    if write_pdf_report:
        pdf_path = write_quality_pdf(payload, out_dir / REPORT_PDF_NAME)
        files["report_pdf"] = str(pdf_path)
    payload["files"] = files
    if ref_dir is not None:
        from ms_mosaic.compare import write_delivery_report

        log("=== 与验收参考逐像元比对 ===")

        cmp_path = out_dir / "比对报告.md"
        try:
            crep = write_delivery_report(products_dir, ref_dir, cmp_path)
            files["compare"] = str(cmp_path)
            log(cmp_path.read_text(encoding="utf-8"))
            if not crep.ok:
                log("比对未达标，见 比对报告.md")
        except Exception as exc:
            log(f"比对失败（成果已写出）：{exc}")
    reporter.stage_done("S6_report", time.perf_counter() - t_report)
    payload["status"] = "succeeded"
    payload["completed_stage"] = "S6_report"
    payload["native_gsd_m"] = float(native)
    payload["ortho_gsd_m"] = float(dsm_gsd) * ORTHO_OVER_DSM
    return payload

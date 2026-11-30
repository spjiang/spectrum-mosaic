"""推扫处理参数。页面上保存的值随任务和标定传进来，没传时用这里的缺省。

缺省与改动前写在各模块里的常量相同。字段名、上下限要和后端
app/services/pushbroom_process.py 里的目录一致。
"""

from __future__ import annotations

import math
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any

def _fail(message: str) -> Exception:
    # pipeline 会引用本模块，这里再反过来引用，避免模块循环加载
    from pb_mosaic.pipeline import PipelineError

    return PipelineError(message)


@dataclass(frozen=True)
class _Field:
    key: str
    default: float
    lo: float
    hi: float
    integer: bool = False


# 顺序即页面分组里的字段顺序。default 是历史写死的值。
FIELDS: tuple[_Field, ...] = (
    _Field("min_length_m", 30.0, 1.0, 2000.0),
    _Field("heading_tol_deg", 15.0, 1.0, 60.0),
    _Field("min_speed_ratio", 0.5, 0.05, 0.99),
    _Field("steady_heading_deg", 2.0, 0.2, 15.0),
    _Field("steady_speed_ratio", 0.9, 0.5, 1.0),
    _Field("trim_s", 1.0, 0.0, 30.0),
    _Field("max_gps_gap_s", 5.0, 0.2, 120.0),
    _Field("velocity_half_window", 3.0, 1.0, 15.0, integer=True),
    _Field("clock_max_age_span_s", 1.5, 0.2, 10.0),
    _Field("clock_envelope_quantile", 0.02, 0.001, 0.2),
    _Field("clock_min_records", 10.0, 3.0, 1000.0, integer=True),
    _Field("align_gsd_m", 0.1, 0.02, 2.0),
    _Field("max_shift_m", 5.0, 0.2, 50.0),
    _Field("min_ncc", 0.15, 0.0, 0.99),
    _Field("candidate_tolerance", 0.15, 0.0, 0.5),
    _Field("min_overlap_m2", 500.0, 1.0, 100_000.0),
    _Field("max_residual_m", 0.6, 0.05, 10.0),
    _Field("seam_half_width_m", 4.0, 0.5, 30.0),
    _Field("min_seam_m2", 300.0, 1.0, 100_000.0),
    _Field("non_seam_weight", 0.05, 0.0, 1.0),
    _Field("band_pass_sigma_lo", 1.0, 0.2, 20.0),
    _Field("band_pass_sigma_hi", 10.0, 1.0, 50.0),
    _Field("ncc_candidates", 4.0, 1.0, 8.0, integer=True),
    _Field("select_rounds", 6.0, 1.0, 20.0, integer=True),
    _Field("max_pair_pixels", 6_000_000.0, 100_000.0, 20_000_000.0, integer=True),
    _Field("refine_gsd_m", 0.1, 0.02, 2.0),
    _Field("tile_cross_m", 2.4, 0.4, 20.0),
    _Field("tile_along_m", 20.0, 2.0, 200.0),
    _Field("min_tile_fill", 0.5, 0.1, 1.0),
    _Field("refine_min_ncc", 0.3, 0.0, 0.99),
    _Field("peak_margin", 0.05, 0.0, 0.5),
    _Field("min_tiles_per_pair", 4.0, 1.0, 50.0, integer=True),
    _Field("huber_m", 0.25, 0.02, 5.0),
    _Field("refine_outlier_m", 0.6, 0.05, 10.0),
    _Field("prior_shift_m", 2.0, 0.1, 20.0),
    _Field("prior_shear_deg", 30.0, 1.0, 45.0),
    _Field("max_shear_deg", 8.0, 0.5, 30.0),
    _Field("refine_max_shift_m", 1.5, 0.1, 20.0),
    _Field("search_m_1", 1.2, 0.1, 10.0),
    _Field("search_m_2", 0.5, 0.05, 10.0),
    _Field("search_m_3", 0.4, 0.05, 10.0),
    _Field("gauge_weight", 1000.0, 1.0, 1_000_000.0),
    _Field("irls_rounds", 10.0, 1.0, 50.0, integer=True),
    _Field("already_aligned_px", 0.5, 0.05, 5.0),
    _Field("tie_gsd_m", 0.12, 0.02, 2.0),
    _Field("knot_m", 20.0, 2.0, 200.0),
    _Field("station_m", 14.0, 2.0, 200.0),
    _Field("window_cross_m", 18.0, 2.0, 80.0),
    _Field("min_inliers", 8.0, 3.0, 100.0, integer=True),
    _Field("inlier_px", 2.5, 0.5, 20.0),
    _Field("match_ratio", 0.75, 0.3, 0.99),
    _Field("tie_max_shift_m", 6.0, 0.2, 50.0),
    _Field("min_median_m", 0.35, 0.0, 5.0),
    _Field("min_span_m", 0.6, 0.0, 10.0),
    _Field("min_bow_m", 0.30, 0.0, 10.0),
    _Field("min_obs", 6.0, 1.0, 100.0, integer=True),
    _Field("tie_ridge", 0.15, 0.0, 10.0),
    _Field("tie_smooth", 0.15, 0.0, 10.0),
    _Field("tie_outlier_m", 1.5, 0.1, 20.0),
    _Field("cal_warn_m", 0.5, 0.05, 10.0),
    _Field("cal_min_strips", 3.0, 2.0, 20.0, integer=True),
    _Field("sign_ncc_min", 0.2, 0.0, 0.99),
    _Field("sign_ncc_margin", 0.15, 0.0, 0.5),
    _Field("newton_iterations", 4.0, 1.0, 20.0, integer=True),
    _Field("outline_step", 50.0, 1.0, 500.0, integer=True),
    _Field("feather_m", 2.0, 0.0, 20.0),
    _Field("preview_max_px", 2048.0, 256.0, 8192.0, integer=True),
    _Field("stretch_lo", 1.0, 0.0, 20.0),
    _Field("stretch_hi", 98.0, 80.0, 100.0),
    _Field("stretch_gamma", 0.8, 0.2, 3.0),
    _Field("gain_r", 0.90, 0.2, 3.0),
    _Field("gain_g", 1.15, 0.2, 3.0),
    _Field("gain_b", 1.05, 0.2, 3.0),
)

_BY_KEY = {item.key: item for item in FIELDS}


def _coerce(field: _Field, raw: Any) -> float | int:
    try:
        num = float(raw)
    except (TypeError, ValueError) as exc:
        raise _fail(f"参数 {field.key} 必须是数字") from exc
    if not math.isfinite(num) or not field.lo <= num <= field.hi:
        raise _fail(f"参数 {field.key} 超出 {field.lo:g}–{field.hi:g}")
    return int(round(num)) if field.integer else num


@dataclass(frozen=True)
class ProcessParams:
    min_length_m: float = 30.0
    heading_tol_deg: float = 15.0
    min_speed_ratio: float = 0.5
    steady_heading_deg: float = 2.0
    steady_speed_ratio: float = 0.9
    trim_s: float = 1.0
    max_gps_gap_s: float = 5.0
    velocity_half_window: int = 3
    clock_max_age_span_s: float = 1.5
    clock_envelope_quantile: float = 0.02
    clock_min_records: int = 10
    align_gsd_m: float = 0.1
    max_shift_m: float = 5.0
    min_ncc: float = 0.15
    candidate_tolerance: float = 0.15
    min_overlap_m2: float = 500.0
    max_residual_m: float = 0.6
    seam_half_width_m: float = 4.0
    min_seam_m2: float = 300.0
    non_seam_weight: float = 0.05
    band_pass_sigma_lo: float = 1.0
    band_pass_sigma_hi: float = 10.0
    ncc_candidates: int = 4
    select_rounds: int = 6
    max_pair_pixels: int = 6_000_000
    refine_gsd_m: float = 0.1
    tile_cross_m: float = 2.4
    tile_along_m: float = 20.0
    min_tile_fill: float = 0.5
    refine_min_ncc: float = 0.3
    peak_margin: float = 0.05
    min_tiles_per_pair: int = 4
    huber_m: float = 0.25
    refine_outlier_m: float = 0.6
    prior_shift_m: float = 2.0
    prior_shear_deg: float = 30.0
    max_shear_deg: float = 8.0
    refine_max_shift_m: float = 1.5
    search_m_1: float = 1.2
    search_m_2: float = 0.5
    search_m_3: float = 0.4
    gauge_weight: float = 1000.0
    irls_rounds: int = 10
    already_aligned_px: float = 0.5
    tie_gsd_m: float = 0.12
    knot_m: float = 20.0
    station_m: float = 14.0
    window_cross_m: float = 18.0
    min_inliers: int = 8
    inlier_px: float = 2.5
    match_ratio: float = 0.75
    tie_max_shift_m: float = 6.0
    min_median_m: float = 0.35
    min_span_m: float = 0.6
    min_bow_m: float = 0.30
    min_obs: int = 6
    tie_ridge: float = 0.15
    tie_smooth: float = 0.15
    tie_outlier_m: float = 1.5
    cal_warn_m: float = 0.5
    cal_min_strips: int = 3
    sign_ncc_min: float = 0.2
    sign_ncc_margin: float = 0.15
    newton_iterations: int = 4
    outline_step: int = 50
    feather_m: float = 2.0
    preview_max_px: int = 2048
    stretch_lo: float = 1.0
    stretch_hi: float = 98.0
    stretch_gamma: float = 0.8
    gain_r: float = 0.90
    gain_g: float = 1.15
    gain_b: float = 1.05

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "ProcessParams":
        if not raw:
            return cls()
        if not isinstance(raw, dict):
            raise _fail("处理参数格式不对")
        unknown = sorted(set(raw) - set(_BY_KEY))
        if unknown:
            raise _fail("不认识的处理参数：" + "、".join(unknown))
        values: dict[str, float | int] = {}
        for field in FIELDS:
            if field.key not in raw or raw[field.key] is None:
                continue
            values[field.key] = _coerce(field, raw[field.key])
        obj = cls(**values)
        if obj.stretch_lo >= obj.stretch_hi:
            raise _fail("预览拉伸的低分位必须小于高分位")
        if obj.band_pass_sigma_lo >= obj.band_pass_sigma_hi:
            raise _fail("配准带通的细尺度必须小于粗尺度")
        return obj

    def as_dict(self) -> dict[str, float | int]:
        return {field.key: getattr(self, field.key) for field in FIELDS}

    def strip_params(self):
        from pb_mosaic.geom.strips import StripParams

        return StripParams(
            heading_tol_deg=self.heading_tol_deg,
            min_speed_ratio=self.min_speed_ratio,
            min_length_m=self.min_length_m,
            steady_heading_deg=self.steady_heading_deg,
            steady_speed_ratio=self.steady_speed_ratio,
            trim_s=self.trim_s,
            max_gps_gap_s=self.max_gps_gap_s,
        )

    def align_params(self, enabled: bool):
        from pb_mosaic.mosaic.align import AlignParams

        return AlignParams(
            enabled=enabled,
            gsd_m=self.align_gsd_m,
            max_shift_m=self.max_shift_m,
            min_ncc=self.min_ncc,
            candidate_tolerance=self.candidate_tolerance,
            min_overlap_m2=self.min_overlap_m2,
            max_residual_m=self.max_residual_m,
        )

    def refine_params(self, enabled: bool):
        from pb_mosaic.mosaic.refine import RefineParams

        return RefineParams(
            enabled=enabled,
            gsd_m=self.refine_gsd_m,
            tile_cross_m=self.tile_cross_m,
            tile_along_m=self.tile_along_m,
            min_tile_fill=self.min_tile_fill,
            search_m=(self.search_m_1, self.search_m_2, self.search_m_3),
            min_ncc=self.refine_min_ncc,
            peak_margin=self.peak_margin,
            min_tiles_per_pair=self.min_tiles_per_pair,
            huber_m=self.huber_m,
            outlier_m=self.refine_outlier_m,
            prior_shift_m=self.prior_shift_m,
            prior_shear_deg=self.prior_shear_deg,
            max_shear_deg=self.max_shear_deg,
            max_shift_m=self.refine_max_shift_m,
        )

    def tie_params(self, enabled: bool):
        from pb_mosaic.mosaic.tiepoints import TieParams

        return TieParams(enabled=enabled, gsd_m=self.tie_gsd_m)


_DEFAULT = ProcessParams()
_current: ContextVar[ProcessParams | None] = ContextVar("pb_process", default=None)


def proc() -> ProcessParams:
    """当前任务的处理参数。没有绑定时就是缺省。"""
    return _current.get() or _DEFAULT


def bind_process(raw: dict[str, Any] | None) -> Token:
    return _current.set(ProcessParams.from_dict(raw))


def reset_process(token: Token) -> None:
    _current.reset(token)

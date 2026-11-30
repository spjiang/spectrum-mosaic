"""推扫处理参数。缺省和上下限与计算端 pb_mosaic/process_params.py 一致。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models import SystemSetting

KEY = "pushbroom_process"


@dataclass(frozen=True)
class Field:
    key: str
    group: str
    label: str
    unit: str
    help: str
    default: float
    lo: float
    hi: float
    step: float
    integer: bool = False


GROUPS: tuple[tuple[str, str], ...] = (
    ("strips", "切航带"),
    ("clock", "航迹与行时"),
    ("align", "航带配准"),
    ("refine", "精配准"),
    ("tie", "特征点"),
    ("cal", "安装标定"),
    ("view", "镶嵌与预览"),
)

FIELDS: tuple[Field, ...] = (
    Field("min_length_m", "strips", "最短航带", "米", "直线距离短于这个值的稳定段不进入拼图。转弯里短暂拉直的一段通常更短。", 30, 1, 2000, 1),
    Field("heading_tol_deg", "strips", "转弯航向差", "度", "相对这段起始方向偏过这个角度，就从这里切开，后面另算。", 15, 1, 60, 1),
    Field("min_speed_ratio", "strips", "最低地速", "倍", "低于全程中位地速的这个比例，当作悬停或起降，不进拼图。", 0.5, 0.05, 0.99, 0.05),
    Field("steady_heading_deg", "strips", "两端航向稳定", "度", "航带两端航向偏离本段中位超过这个角度的记录先裁掉。", 2, 0.2, 15, 0.1),
    Field("steady_speed_ratio", "strips", "两端地速稳定", "倍", "航带两端地速低于本段中位的这个比例时先裁掉。", 0.9, 0.5, 1, 0.05),
    Field("trim_s", "strips", "两端再裁", "秒", "稳定段两端再各去掉这么多秒。", 1, 0, 30, 0.5),
    Field("max_gps_gap_s", "strips", "定位中断", "秒", "定位间隔超过这个秒数就断开，这段不参与拼图。", 5, 0.2, 120, 0.5),
    Field("velocity_half_window", "clock", "速度平滑窗口", "条", "航向用前后各这么多条定位做拟合，减轻单点抖动。", 3, 1, 15, 1, True),
    Field("clock_max_age_span_s", "clock", "行时线性容差", "秒", "行号和定位时间偏离线性超过这个值，就改为逐条插值。", 1.5, 0.2, 10, 0.1),
    Field("clock_envelope_quantile", "clock", "行时包络分位", "", "用残差的这个分位数当作定位滞后的下沿。", 0.02, 0.001, 0.2, 0.005),
    Field("clock_min_records", "clock", "最少定位条数", "条", "少于此数时不做线性行时，按逐条记录插值。", 10, 3, 1000, 1, True),
    Field("align_gsd_m", "align", "配准分辨率", "米", "航带互相关时的地面采样间隔。比成果分辨率粗，用来找整条平移。", 0.1, 0.02, 2, 0.01),
    Field("max_shift_m", "align", "最大平移", "米", "两条航带之间允许搜索的平移。超出则认为没有对上。", 5, 0.2, 50, 0.5),
    Field("min_ncc", "align", "最低相关", "", "归一化互相关低于这个值的峰不用。", 0.15, 0, 0.99, 0.01),
    Field("candidate_tolerance", "align", "候选峰容差", "", "比最高峰低过这个差值的相关峰不再作为候选。", 0.15, 0, 0.5, 0.01),
    Field("min_overlap_m2", "align", "最小重叠", "平方米", "足迹重叠小于这个面积的航带对不做配准。", 500, 1, 100000, 50),
    Field("max_residual_m", "align", "最大残差", "米", "一对航带的平移和整体解不一致、残差超过这个值时不采用。", 0.6, 0.05, 10, 0.05),
    Field("seam_half_width_m", "align", "接缝半宽", "米", "量接缝平移时，只取两条航带中线附近这么宽的一条。", 4, 0.5, 30, 0.5),
    Field("min_seam_m2", "align", "最小接缝", "平方米", "接缝面积小于这个值时，这对重叠只作弱约束。", 300, 1, 100000, 50),
    Field("non_seam_weight", "align", "非接缝权重", "", "中间隔着别的航带的重叠，在平差里的权重相对接缝打这个折扣。", 0.05, 0, 1, 0.01),
    Field("band_pass_sigma_lo", "align", "带通细尺度", "像元", "去掉比这个更细的噪声。必须小于粗尺度。", 1, 0.2, 20, 0.5),
    Field("band_pass_sigma_hi", "align", "带通粗尺度", "像元", "去掉比这个更宽的亮度差。", 10, 1, 50, 1),
    Field("ncc_candidates", "align", "保留相关峰", "个", "每对航带留下相关性最高的几个平移候选。", 4, 1, 8, 1, True),
    Field("select_rounds", "align", "选峰轮数", "轮", "按当前解反复改选候选峰的次数。", 6, 1, 20, 1, True),
    Field("max_pair_pixels", "align", "配准像元上限", "像元", "一对航带的相关图超过这个像元数就放粗分辨率。", 6_000_000, 100_000, 20_000_000, 100_000, True),
    Field("refine_gsd_m", "refine", "精配准分辨率", "米", "逐块量残余错位时的地面采样间隔。", 0.1, 0.02, 2, 0.01),
    Field("tile_cross_m", "refine", "块的旁向宽", "米", "精配准纹理块在旁向的宽度。", 2.4, 0.4, 20, 0.2),
    Field("tile_along_m", "refine", "块的沿航向长", "米", "精配准纹理块沿航向的长度。", 20, 2, 200, 1),
    Field("min_tile_fill", "refine", "块的有效比例", "", "块里两条航带都有数据的面积至少占这么多才使用。", 0.5, 0.1, 1, 0.05),
    Field("refine_min_ncc", "refine", "块的最低相关", "", "块内相关低于这个值就丢掉。", 0.3, 0, 0.99, 0.01),
    Field("peak_margin", "refine", "块的峰间隔", "", "次峰和主峰差不多高时，这个块不用，避免认到旁边一垄。", 0.05, 0, 0.5, 0.01),
    Field("min_tiles_per_pair", "refine", "每对最少块数", "块", "一对航带可用纹理块少于此数就不参与这一轮。", 4, 1, 50, 1, True),
    Field("huber_m", "refine", "稳健尺度", "米", "残差超过这个值后，权重不再随残差线性增大。", 0.25, 0.02, 5, 0.05),
    Field("refine_outlier_m", "refine", "块的粗差", "米", "残差超过这个值的纹理块在最后一轮剔除。", 0.6, 0.05, 10, 0.05),
    Field("prior_shift_m", "refine", "平移先验", "米", "只用来稳住解算，不把平移硬拉回 0。", 2, 0.1, 20, 0.1),
    Field("prior_shear_deg", "refine", "剪切先验", "度", "只用来稳住解算。", 30, 1, 45, 1),
    Field("max_shear_deg", "refine", "剪切上限", "度", "估计出的狭缝剪切超过这个角度就放弃精配准，保留整条平移。", 8, 0.5, 30, 0.5),
    Field("refine_max_shift_m", "refine", "平移上限", "米", "精配准平移超过这个值就放弃，保留整条平移。", 1.5, 0.1, 20, 0.1),
    Field("search_m_1", "refine", "第 1 轮搜索", "米", "三轮搜索从粗到细。第一轮半径。", 1.2, 0.1, 10, 0.1),
    Field("search_m_2", "refine", "第 2 轮搜索", "米", "第二轮搜索半径。", 0.5, 0.05, 10, 0.05),
    Field("search_m_3", "refine", "第 3 轮搜索", "米", "最后一轮只检查，不再改正。", 0.4, 0.05, 10, 0.05),
    Field("gauge_weight", "refine", "基准约束权重", "", "让每个连通块的平移和剪切有一个确定的零点。", 1000, 1, 1_000_000, 100),
    Field("irls_rounds", "refine", "加权迭代", "轮", "稳健最小二乘的迭代次数。", 10, 1, 50, 1, True),
    Field("already_aligned_px", "refine", "已经对齐", "像元", "残余错位小于这么多个配准像元时，即使没有再变小也算对齐。", 0.5, 0.05, 5, 0.1),
    Field("tie_gsd_m", "tie", "特征点分辨率", "米", "提特征点时的地面采样间隔。", 0.12, 0.02, 2, 0.01),
    Field("knot_m", "tie", "弯曲结点间距", "米", "沿航向每隔这么远允许一个独立的平移。", 20, 2, 200, 1),
    Field("station_m", "tie", "测站间距", "米", "沿航向每隔这么远提一次特征点平移。", 14, 2, 200, 1),
    Field("window_cross_m", "tie", "测站旁向窗", "米", "每个测站在旁向只取这么宽，避免把残余剪切算进平移。", 18, 2, 80, 1),
    Field("min_inliers", "tie", "最少内点", "个", "一个测站的内点少于此数就不用。", 8, 3, 100, 1, True),
    Field("inlier_px", "tie", "内点阈值", "像元", "RANSAC 里离平移模型超过这么多像元的点是外点。", 2.5, 0.5, 20, 0.5),
    Field("match_ratio", "tie", "描述子比值", "", "最近和次近描述子的距离比要小于这个值。", 0.75, 0.3, 0.99, 0.01),
    Field("tie_max_shift_m", "tie", "最大弯曲", "米", "沿航向改正超过这个值就整段不采用。", 6, 0.2, 50, 0.5),
    Field("min_median_m", "tie", "可忽略的错位", "米", "错位中位、摆幅和弯曲都小于各自门槛时，不再改几何。", 0.35, 0, 5, 0.05),
    Field("min_span_m", "tie", "可忽略的摆幅", "米", "和「可忽略的错位」一起判断现有配准是否已经够。", 0.6, 0, 10, 0.05),
    Field("min_bow_m", "tie", "可忽略的弯曲", "米", "同一条接缝上平移的摆幅小于这个值，且另外两项也小，就不再弯曲。", 0.3, 0, 10, 0.05),
    Field("min_obs", "tie", "最少测站", "处", "可靠平移少于此数就不做沿航向弯曲。", 6, 1, 100, 1, True),
    Field("tie_ridge", "tie", "回零权重", "", "把结点轻轻拉向 0，避免整条航带一起漂。", 0.15, 0, 10, 0.05),
    Field("tie_smooth", "tie", "平滑权重", "", "限制相邻结点的二次差分，避免弯成折线。", 0.15, 0, 10, 0.05),
    Field("tie_outlier_m", "tie", "测站粗差", "米", "和当前解差过这个值的测站丢掉。", 1.5, 0.1, 20, 0.1),
    Field("cal_warn_m", "cal", "自检警告", "米", "标出的安装值和当前值相差超过这个距离，并且大于两倍标准误差，就给出警告。", 0.5, 0.05, 10, 0.05),
    Field("cal_min_strips", "cal", "最少往返航带", "条", "参与配准的往返航带少于此数时，不给出安装参数。", 3, 2, 20, 1, True),
    Field("sign_ncc_min", "cal", "换向最低相关", "", "只有反方向的相关达到这个值，才考虑改像元方向。", 0.2, 0, 0.99, 0.01),
    Field("sign_ncc_margin", "cal", "换向相关差值", "", "反方向还要比当前方向高出这个差值，才改像元方向。", 0.15, 0, 0.5, 0.01),
    Field("newton_iterations", "view", "反算迭代", "次", "地面点反算到航带行列号的迭代次数。", 4, 1, 20, 1, True),
    Field("outline_step", "view", "足迹取样", "行", "画航带足迹时沿航向每隔这么多行取一个点。", 50, 1, 500, 1, True),
    Field("feather_m", "view", "接缝过渡", "米", "预览和显示图在接缝两侧各做这么宽的亮度过渡。立方体本身仍是硬切。", 2, 0, 20, 0.5),
    Field("preview_max_px", "view", "预览长边", "像元", "结果预览图长边不超过这个像元数。", 2048, 256, 8192, 256, True),
    Field("stretch_lo", "view", "拉伸低分位", "%", "预览按有效像元的这个百分位做暗部。必须小于高分位。", 1, 0, 20, 0.5),
    Field("stretch_hi", "view", "拉伸高分位", "%", "预览按有效像元的这个百分位做亮部。", 98, 80, 100, 0.5),
    Field("stretch_gamma", "view", "拉伸伽马", "", "小于 1 时中间调更亮。", 0.8, 0.2, 3, 0.1),
    Field("gain_r", "view", "红通道增益", "", "显示用 RGB 的红通道乘数，用来减轻植被边缘偏色。", 0.9, 0.2, 3, 0.05),
    Field("gain_g", "view", "绿通道增益", "", "显示用 RGB 的绿通道乘数。", 1.15, 0.2, 3, 0.05),
    Field("gain_b", "view", "蓝通道增益", "", "显示用 RGB 的蓝通道乘数。", 1.05, 0.2, 3, 0.05),
)

_BY_KEY = {item.key: item for item in FIELDS}


def _num(field: Field, raw: Any) -> float | int:
    try:
        num = float(raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, f"{field.label}必须是数字") from exc
    if not math.isfinite(num) or not field.lo <= num <= field.hi:
        raise HTTPException(400, f"{field.label}超出 {field.lo:g}–{field.hi:g}{field.unit}")
    return int(round(num)) if field.integer else num


def defaults() -> dict[str, float | int]:
    return {item.key: (int(item.default) if item.integer else item.default) for item in FIELDS}


def normalize(raw: dict[str, Any] | None) -> dict[str, float | int]:
    """缺的键用缺省。不认识的键拒绝。越界拒绝。"""
    raw = raw or {}
    if not isinstance(raw, dict):
        raise HTTPException(400, "处理参数格式不对")
    unknown = sorted(set(raw) - set(_BY_KEY))
    if unknown:
        raise HTTPException(400, "不认识的处理参数")
    values = defaults()
    for key, item in _BY_KEY.items():
        if key in raw and raw[key] is not None:
            values[key] = _num(item, raw[key])
    if values["stretch_lo"] >= values["stretch_hi"]:
        raise HTTPException(400, "预览拉伸的低分位必须小于高分位")
    if values["band_pass_sigma_lo"] >= values["band_pass_sigma_hi"]:
        raise HTTPException(400, "配准带通的细尺度必须小于粗尺度")
    return values


def snapshot(db: Session) -> dict[str, float | int]:
    row = db.get(SystemSetting, KEY)
    saved = row.value if row is not None and isinstance(row.value, dict) else {}
    return normalize(saved)


def save(db: Session, raw: dict[str, Any]) -> dict[str, float | int]:
    values = normalize(raw)
    row = db.get(SystemSetting, KEY)
    if row is None:
        db.add(SystemSetting(key=KEY, value=values))
    else:
        row.value = values
    db.commit()
    return values


def describe(values: dict[str, float | int]) -> dict[str, Any]:
    """字段说明配上一组已经规范化的值。全局和方案共用这一份目录。"""
    groups = []
    for gid, title in GROUPS:
        fields = []
        for item in FIELDS:
            if item.group != gid:
                continue
            fields.append(
                {
                    "key": item.key,
                    "label": item.label,
                    "unit": item.unit,
                    "help": item.help,
                    "default": int(item.default) if item.integer else item.default,
                    "min": item.lo,
                    "max": item.hi,
                    "step": item.step,
                    "integer": item.integer,
                    "value": values[item.key],
                }
            )
        groups.append({"id": gid, "title": title, "fields": fields})
    return {"groups": groups, "values": values}


def catalog(db: Session) -> dict[str, Any]:
    return describe(snapshot(db))

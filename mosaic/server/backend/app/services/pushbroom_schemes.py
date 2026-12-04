"""推扫处理方案。只存推扫参数，不读写框幅的 param_profiles。"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import PushbroomProcessScheme, User
from app.services import pushbroom_process as process


# 内置两套。已有同名方案时不覆盖，用户改过的值会留着。
BUILTINS: tuple[dict[str, Any], ...] = (
    {
        "name": "标准成图",
        "description": "日常航测。切航带、配准和预览都用缺省值，适合大多数往返航线。",
        "overrides": {},
    },
    {
        "name": "精细成图",
        "description": "重叠充足、要更紧的接缝时用。相关和残差更严，配准更细，计算也更慢。航带取舍与标准成图相同。",
        "overrides": {
            "align_gsd_m": 0.08,
            "min_ncc": 0.25,
            "max_residual_m": 0.4,
            "refine_gsd_m": 0.08,
            "refine_min_ncc": 0.4,
            "refine_outlier_m": 0.4,
            "search_m_1": 0.8,
            "search_m_2": 0.35,
            "search_m_3": 0.25,
            "already_aligned_px": 0.3,
            "feather_m": 1.5,
        },
    },
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _name(raw: str) -> str:
    name = (raw or "").strip()
    if not name:
        raise HTTPException(400, "方案名称不能为空")
    if len(name) > 64:
        raise HTTPException(400, "方案名称不能超过 64 个字")
    return name


def _description(raw: str | None) -> str:
    text = (raw or "").strip()
    if len(text) > 200:
        raise HTTPException(400, "说明不能超过 200 个字")
    return text


def _username(db: Session, user_id: int | None) -> str | None:
    if user_id is None:
        return None
    user = db.get(User, user_id)
    return user.username if user is not None else None


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def brief(db: Session, row: PushbroomProcessScheme) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "seq": int(row.seq),
        "name": row.name,
        "description": row.description or "",
        "created_by": _username(db, row.created_by),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def detail(db: Session, row: PushbroomProcessScheme) -> dict[str, Any]:
    out = brief(db, row)
    out["values"] = process.normalize(row.values if isinstance(row.values, dict) else {})
    return out


def ensure_builtin_schemes(db: Session) -> list[str]:
    """缺哪套内置方案就补哪套。不改已经存在的同名方案。"""
    added: list[str] = []
    now = _now()
    for item in BUILTINS:
        name = str(item["name"])
        exists = db.scalar(select(PushbroomProcessScheme.id).where(PushbroomProcessScheme.name == name))
        if exists is not None:
            continue
        db.add(
            PushbroomProcessScheme(
                id=uuid.uuid4(),
                name=name,
                description=str(item["description"]),
                values=process.normalize(item["overrides"]),
                created_by=None,
                created_at=now,
                updated_at=now,
            )
        )
        added.append(name)
    if added:
        db.commit()
    return added


def list_schemes(db: Session) -> list[dict[str, Any]]:
    rows = db.scalars(select(PushbroomProcessScheme).order_by(PushbroomProcessScheme.seq.asc())).all()
    return [brief(db, row) for row in rows]


def get_scheme(db: Session, scheme_id: uuid.UUID) -> PushbroomProcessScheme:
    row = db.get(PushbroomProcessScheme, scheme_id)
    if row is None:
        raise HTTPException(404, "处理方案不存在")
    return row


def _clash(db: Session, name: str, skip: uuid.UUID | None) -> None:
    stmt = select(PushbroomProcessScheme).where(PushbroomProcessScheme.name == name)
    if skip is not None:
        stmt = stmt.where(PushbroomProcessScheme.id != skip)
    if db.scalar(stmt) is not None:
        raise HTTPException(400, "方案名已存在")


def create_scheme(
    db: Session,
    *,
    user: User,
    name: str,
    description: str,
    values: dict[str, Any],
) -> PushbroomProcessScheme:
    cleaned = _name(name)
    _clash(db, cleaned, None)
    row = PushbroomProcessScheme(
        id=uuid.uuid4(),
        name=cleaned,
        description=_description(description),
        values=process.normalize(values),
        created_by=user.id,
        created_at=_now(),
        updated_at=_now(),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def update_scheme(
    db: Session,
    scheme_id: uuid.UUID,
    *,
    name: str | None,
    description: str | None,
    values: dict[str, Any] | None,
) -> PushbroomProcessScheme:
    row = get_scheme(db, scheme_id)
    if name is not None:
        cleaned = _name(name)
        if cleaned != row.name:
            _clash(db, cleaned, row.id)
            row.name = cleaned
    if description is not None:
        row.description = _description(description)
    if values is not None:
        row.values = process.normalize(values)
    row.updated_at = _now()
    db.commit()
    db.refresh(row)
    return row


def delete_scheme(db: Session, scheme_id: uuid.UUID) -> None:
    row = get_scheme(db, scheme_id)
    db.delete(row)
    db.commit()


def resolve(db: Session, scheme_id: uuid.UUID | None) -> tuple[dict[str, float | int], dict[str, Any] | None]:
    """选了方案就用方案里的值；没选用全局参数配置。返回值和提交时记下的方案编号、名称。"""
    if scheme_id is None:
        return process.snapshot(db), None
    row = get_scheme(db, scheme_id)
    values = process.normalize(row.values if isinstance(row.values, dict) else {})
    return values, {"id": str(row.id), "seq": int(row.seq), "name": row.name}

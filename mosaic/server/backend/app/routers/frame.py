"""框幅照片删减。只标记曝光，不改测区文件。"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import is_admin, require_roles
from app.config import Settings, get_settings
from app.db import get_db
from app.models import User
from app.services.audit import record_audit
from app.services.frame_shots import (
    busy_job_for_dir,
    empty_browse_listing,
    frame_browse_root,
    hidden_private_dir_names,
    list_browse_dirs,
    nearest_existing_browse_dir,
    load_excluded_indexes,
    preview_shot_image,
    save_excluded_indexes,
    scan_frame_shots,
)
from app.services.paths import assert_owned_dirs
from app.services.resolution import resolve_input_dir

router = APIRouter(prefix="/api/frame", tags=["frame"])

_READ_ROLES = ("admin", "configurator", "executor", "viewer")
_WRITE_ROLES = ("admin", "executor")


class ExclusionIn(BaseModel):
    input_dir: str
    shot_indexes: list[int] = Field(default_factory=list)


def _owned_input(user: User, input_dir: str, settings: Settings):
    assert_owned_dirs(
        user.username,
        input_dir,
        f"/data/output/runs/{user.username}",
        is_admin=is_admin(user),
    )
    return resolve_input_dir(input_dir, settings)


def _browse_root(user: User, kind: str) -> Path:
    return frame_browse_root(user.username, admin=is_admin(user), kind=kind)


@router.get("/dirs")
def list_dirs(
    path: str = Query(""),
    kind: str = Query("input"),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(require_roles(*_READ_ROLES)),
) -> dict:
    if kind not in {"input", "output"}:
        raise HTTPException(400, "目录类型无效")
    admin = is_admin(user)
    root = _browse_root(user, kind)
    target = (path or "").strip() or str(root)
    if not target.startswith("/data"):
        raise HTTPException(400, "目录须位于容器 /data 下")
    if not admin:
        if kind == "output":
            assert_owned_dirs(
                user.username,
                f"/data/input/{user.username}",
                target,
                is_admin=False,
            )
        else:
            assert_owned_dirs(
                user.username,
                target,
                f"/data/output/runs/{user.username}",
                is_admin=False,
            )
        if not root.is_dir():
            if target.rstrip("/") != str(root).rstrip("/"):
                raise HTTPException(400, "目录不存在")
            return empty_browse_listing(root)
    resolved = resolve_input_dir(str(nearest_existing_browse_dir(Path(target), root)), settings)
    hide_names: set[str] = set()
    if admin and resolved == root.resolve():
        names = list(db.scalars(select(User.username)))
        hide_names = hidden_private_dir_names(user.username, admin=True, usernames=names)
    return list_browse_dirs(resolved, browse_root=root, hide_dir_names=hide_names)


@router.get("/shots")
def list_shots(
    input_dir: str = Query(...),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(require_roles(*_READ_ROLES)),
) -> dict:
    root = _owned_input(user, input_dir, settings)
    scan = scan_frame_shots(root)
    known = {int(shot["index"]) for shot in scan["shots"]}
    excluded = [idx for idx in load_excluded_indexes(db, str(root)) if idx in known]
    busy = busy_job_for_dir(db, str(root))
    can_edit = any(role.name in _WRITE_ROLES for role in user.roles) and busy is None
    return {
        **scan,
        "input_dir": str(root),
        "excluded_shot_indexes": excluded,
        "locked": busy is not None,
        "lock_reason": None
        if busy is None
        else f"任务 {busy.seq} 还在进行，现在只能查看，不能改排除名单",
        "can_edit": can_edit,
    }


@router.get("/shots/preview")
def shot_preview(
    input_dir: str = Query(...),
    shot_index: int = Query(..., ge=0),
    band: str = Query("Color"),
    max_side: int = Query(160, ge=32, le=1600),
    settings: Settings = Depends(get_settings),
    user: User = Depends(require_roles(*_READ_ROLES)),
) -> Response:
    root = _owned_input(user, input_dir, settings)
    payload, media = preview_shot_image(root, shot_index, band, max_side=max_side)
    return Response(content=payload, media_type=media, headers={"Cache-Control": "private, max-age=120"})


@router.get("/shots/summary")
def shots_summary(
    input_dir: str = Query(...),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(require_roles(*_READ_ROLES)),
) -> dict:
    root = _owned_input(user, input_dir, settings)
    excluded = load_excluded_indexes(db, str(root))
    return {"input_dir": str(root), "n_excluded": len(excluded), "excluded_shot_indexes": excluded}


@router.put("/shots/exclusions")
def save_exclusions(
    body: ExclusionIn,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(require_roles(*_WRITE_ROLES)),
) -> dict:
    root = _owned_input(user, body.input_dir, settings)
    scan = scan_frame_shots(root)
    known = {int(shot["index"]) for shot in scan["shots"]}
    saved = save_excluded_indexes(
        db,
        input_dir=str(root),
        shot_indexes=body.shot_indexes,
        user_id=user.id,
        known_indexes=known,
    )
    record_audit(
        db,
        user.id,
        "frame.cull.save",
        {"input_dir": str(root), "n_excluded": len(saved)},
    )
    return {"input_dir": str(root), "excluded_shot_indexes": saved, "n_excluded": len(saved)}

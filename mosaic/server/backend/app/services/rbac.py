from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import SystemSetting

RBAC_KEY = "rbac_menus"
ROLES = ("admin", "configurator", "executor", "viewer")
MENU_KEYS = (
    "execute",
    "cull",
    "incremental",
    "pushbroom_workbench",
    "pushbroom_guide",
    "pushbroom_mounts",
    "pushbroom_params",
    "pushbroom_schemes",
    "profiles",
    "jobs",
    "seam",
    "worker",
    "health",
    "settings",
    "inspect",
    "cli",
    "users",
    "roles",
    "permissions",
    "audit",
)
ADMIN_LOCK = ("users", "roles", "permissions", "audit")
# 旧版推扫菜单键。已保存的角色菜单里遇到就换成新键。
LEGACY_MENU_KEYS = {
    "pushbroom_new": "pushbroom_workbench",
    "pushbroom_jobs": "pushbroom_workbench",
    "pushbroom_calibration": "pushbroom_mounts",
}
# 命令行说明对所有登录角色开放，已保存的菜单里缺了也要补回
PUBLIC_MENUS = ("cli", "seam")

DEFAULT_MENUS: dict[str, list[str]] = {
    "admin": list(MENU_KEYS),
    "configurator": ["profiles", "jobs", "seam", "settings", "inspect", "cli", "pushbroom_params", "pushbroom_schemes"],
    "executor": [
        "execute",
        "cull",
        "incremental",
        "pushbroom_workbench",
        "pushbroom_guide",
        "pushbroom_schemes",
        "profiles",
        "jobs",
        "seam",
        "inspect",
        "cli",
    ],
    "viewer": ["profiles", "jobs", "seam", "inspect", "cli"],
}


def _clean_menus(keys: list[str]) -> list[str]:
    allowed = set(MENU_KEYS)
    out: list[str] = []
    for raw in keys:
        key = LEGACY_MENU_KEYS.get(raw, raw)
        if key in allowed and key not in out:
            out.append(key)
    return out


def _ensure_public(keys: list[str]) -> list[str]:
    out = list(keys)
    for key in PUBLIC_MENUS:
        if key not in out:
            out.append(key)
    # 能新建处理的角色同时看到增量拼图。已保存的菜单里没有这项时补上。
    if "execute" in out and "incremental" not in out:
        out.append("incremental")
    # 能提交框幅任务的角色同时看到照片删减。
    if "execute" in out and "cull" not in out:
        out.append("cull")
    return out


SEEDED_KEY = "rbac_menus_seeded"
# 后加的菜单：已保存过菜单的角色只要能新建处理，升级时补一次。
# 之后管理员在角色页去掉也不会再被补回。
GRANT_WITH_EXECUTE = ("pushbroom_workbench", "pushbroom_guide", "cull")


def seed_new_menus(db: Session) -> list[str]:
    marker = db.get(SystemSetting, SEEDED_KEY)
    done = set(marker.value.get("keys") or []) if marker is not None and isinstance(marker.value, dict) else set()
    # 旧版推扫菜单补发过，就当工作台也补发过，避免管理员收回后又被补上
    done |= {LEGACY_MENU_KEYS[k] for k in done if k in LEGACY_MENU_KEYS}
    pending = [k for k in GRANT_WITH_EXECUTE if k not in done]
    if not pending:
        return []
    row = db.get(SystemSetting, RBAC_KEY)
    if row is not None and isinstance(row.value, dict):
        updated = dict(row.value)
        for role in ROLES:
            saved = updated.get(role)
            if role == "admin" or not isinstance(saved, list) or "execute" not in saved:
                continue
            updated[role] = list(saved) + [k for k in pending if k not in saved]
        row.value = updated
    value = {"keys": sorted(done | set(pending))}
    if marker is None:
        db.add(SystemSetting(key=SEEDED_KEY, value=value))
    else:
        marker.value = value
    db.commit()
    return pending


SCHEME_SEEDED_KEY = "rbac_pushbroom_schemes_seeded"


def seed_pushbroom_schemes_menu(db: Session) -> bool:
    """已保存过菜单的角色补一次推扫处理方案。管理员之后关掉不会再补。"""
    if db.get(SystemSetting, SCHEME_SEEDED_KEY) is not None:
        return False
    row = db.get(SystemSetting, RBAC_KEY)
    if row is not None and isinstance(row.value, dict):
        updated = dict(row.value)
        changed = False
        for role, saved in updated.items():
            if not isinstance(saved, list):
                continue
            grant = role == "configurator" or (role == "executor" and "pushbroom_workbench" in saved)
            if grant and "pushbroom_schemes" not in saved:
                updated[role] = list(saved) + ["pushbroom_schemes"]
                changed = True
        if changed:
            row.value = updated
    db.add(SystemSetting(key=SCHEME_SEEDED_KEY, value={"done": True}))
    db.commit()
    return True


def default_mapping() -> dict[str, list[str]]:
    return {role: list(keys) for role, keys in DEFAULT_MENUS.items()}


def load_mapping(db: Session) -> dict[str, list[str]]:
    mapping = default_mapping()
    row = db.get(SystemSetting, RBAC_KEY)
    raw = row.value if row is not None and isinstance(row.value, dict) else {}
    for role in ROLES:
        saved = raw.get(role)
        if isinstance(saved, list):
            mapping[role] = _ensure_public(_clean_menus([str(x) for x in saved]))
        else:
            mapping[role] = _ensure_public(mapping[role])
    mapping["admin"] = list(MENU_KEYS)
    return mapping


def save_mapping(db: Session, mapping: dict[str, list[str]]) -> dict[str, list[str]]:
    cleaned = default_mapping()
    for role in ROLES:
        cleaned[role] = _ensure_public(_clean_menus(mapping.get(role) or cleaned[role]))
    cleaned["admin"] = list(MENU_KEYS)
    for key in ADMIN_LOCK:
        if key not in cleaned["admin"]:
            cleaned["admin"].append(key)
    row = db.get(SystemSetting, RBAC_KEY)
    if row is None:
        db.add(SystemSetting(key=RBAC_KEY, value=cleaned))
    else:
        row.value = cleaned
    db.commit()
    return cleaned


def set_role_menus(db: Session, role: str, menus: list[str]) -> dict[str, list[str]]:
    mapping = load_mapping(db)
    if role not in ROLES:
        return mapping
    if role == "admin":
        mapping[role] = list(MENU_KEYS)
    else:
        mapping[role] = _clean_menus(menus)
    return save_mapping(db, mapping)


def set_permission_roles(db: Session, menu_key: str, roles: list[str]) -> dict[str, list[str]]:
    if menu_key not in MENU_KEYS:
        return load_mapping(db)
    wanted = {r for r in roles if r in ROLES}
    wanted.add("admin")
    mapping = load_mapping(db)
    for role in ROLES:
        current = set(mapping[role])
        if role in wanted:
            current.add(menu_key)
        elif role != "admin":
            current.discard(menu_key)
        mapping[role] = _clean_menus(list(current))
    mapping["admin"] = list(MENU_KEYS)
    return save_mapping(db, mapping)

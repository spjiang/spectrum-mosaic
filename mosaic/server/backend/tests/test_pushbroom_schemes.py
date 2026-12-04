"""推扫处理方案：和全局参数分开，也不碰框幅方案。"""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.services import pushbroom_schemes as schemes
from app.services.pushbroom_process import defaults


def test_missing_scheme_uses_global_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(schemes.process, "snapshot", lambda db: {"min_length_m": 40})
    values, chosen = schemes.resolve(MagicMock(), None)
    assert values == {"min_length_m": 40}
    assert chosen is None


def test_chosen_scheme_overrides_global(monkeypatch: pytest.MonkeyPatch) -> None:
    row = SimpleNamespace(id=uuid.uuid4(), seq=3, name="低空", values={"min_length_m": 80})
    monkeypatch.setattr(schemes, "get_scheme", lambda db, scheme_id: row)
    values, chosen = schemes.resolve(MagicMock(), row.id)
    assert values["min_length_m"] == 80
    assert values["max_shift_m"] == defaults()["max_shift_m"]
    assert chosen == {"id": str(row.id), "seq": 3, "name": "低空"}


def test_builtin_schemes_stay_within_the_catalog() -> None:
    from app.services.pushbroom_process import normalize

    assert [item["name"] for item in schemes.BUILTINS] == ["标准成图", "精细成图"]
    standard = normalize(schemes.BUILTINS[0]["overrides"])
    fine = normalize(schemes.BUILTINS[1]["overrides"])
    assert standard["min_length_m"] == fine["min_length_m"] == 30
    assert standard["max_shift_m"] == fine["max_shift_m"] == 5
    assert fine["min_ncc"] == 0.25
    assert fine["align_gsd_m"] == 0.08


def test_unknown_scheme_is_rejected() -> None:
    db = MagicMock()
    db.get.return_value = None
    with pytest.raises(HTTPException) as exc:
        schemes.resolve(db, uuid.uuid4())
    assert exc.value.status_code == 404

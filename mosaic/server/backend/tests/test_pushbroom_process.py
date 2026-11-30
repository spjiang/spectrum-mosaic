"""推扫参数目录：缺省可保存，越界和不认识的键拒绝。"""

import pytest
from fastapi import HTTPException

from app.services.pushbroom_process import FIELDS, defaults, normalize


def test_defaults_cover_every_field() -> None:
    assert set(defaults()) == {item.key for item in FIELDS}
    assert defaults()["min_length_m"] == 30


def test_missing_keys_keep_defaults() -> None:
    values = normalize({"min_length_m": 40})
    assert values["min_length_m"] == 40
    assert values["max_shift_m"] == 5


def test_rejects_unknown_and_out_of_range() -> None:
    with pytest.raises(HTTPException):
        normalize({"not_a_param": 1})
    with pytest.raises(HTTPException):
        normalize({"min_length_m": 0})

"""人工排除的曝光整组不进编目。"""

from ms_mosaic.catalog import FileRecord, Pos, Shot
from ms_mosaic.scene import apply_manual_exclude, normalize_excluded_indexes, usable_shots
from ms_mosaic.stage_runner import _as_id_list


def _shot(idx: int) -> Shot:
    pos = Pos(lon=114.0, lat=22.5, alt_m=80.0, yaw_deg=10.0, pitch_deg=-90.0, roll_deg=0.0, agl_m=100.0)
    shot = Shot(index=idx, pos=pos, role="D")
    shot.rgb = FileRecord(path=None, index=idx, band="Color", role="D", kind="rgb")  # type: ignore[arg-type]
    shot.ms["450nm"] = FileRecord(path=None, index=idx, band="450nm", role="D", kind="ms", wavelength_nm=450)  # type: ignore[arg-type]
    return shot


def test_manual_exclude_drops_the_whole_exposure():
    shots = {1: _shot(1), 2: _shot(2), 3: _shot(3)}
    keep, _ = usable_shots(shots)
    kept, dropped = apply_manual_exclude(keep, [2])
    assert set(kept) == {1, 3}
    assert dropped == 1
    assert kept[1].rgb is not None and "450nm" in kept[1].ms


def test_manual_exclude_ignores_unknown_and_empty():
    shots = {1: _shot(1), 2: _shot(2)}
    keep, _ = usable_shots(shots)
    kept, dropped = apply_manual_exclude(keep, None)
    assert set(kept) == {1, 2}
    assert dropped == 0
    kept, dropped = apply_manual_exclude(keep, [9, "2", 2])
    assert set(kept) == {1}
    assert dropped == 1


def test_missing_snapshot_field_excludes_nothing():
    assert normalize_excluded_indexes(None) == set()
    assert _as_id_list(None) == ()
    shots = {1: _shot(1), 2: _shot(2)}
    keep, _ = usable_shots(shots)
    kept, dropped = apply_manual_exclude(keep, None)
    assert set(kept) == {1, 2}
    assert dropped == 0


def test_manual_exclude_can_remove_every_usable_shot():
    shots = {1: _shot(1)}
    keep, _ = usable_shots(shots)
    kept, dropped = apply_manual_exclude(keep, [1])
    assert kept == {}
    assert dropped == 1

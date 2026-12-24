"""框幅照片删减：航线切分、目录扫描和排除名单。"""

from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from PIL import Image

from app.services.frame_shots import (
    assign_flight_lines,
    empty_browse_listing,
    frame_browse_root,
    hidden_private_dir_names,
    list_browse_dirs,
    nearest_existing_browse_dir,
    normalize_shot_indexes,
    preview_shot_image,
    resolve_shot_image,
    save_excluded_indexes,
    scan_frame_shots,
)


def _jpeg_with_xmp(path: Path, *, lat: float, lon: float, yaw: float, agl: float = 100.0) -> None:
    buf = BytesIO()
    Image.new("RGB", (16, 12), (30, 40, 50)).save(buf, format="JPEG")
    xmp = (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF><rdf:Description '
        'xmlns:Camera="http://pix4d.com/camera/1.0">'
        f"<Camera:Yaw>{yaw}</Camera:Yaw>"
        "<Camera:Pitch>-90</Camera:Pitch>"
        "<Camera:Roll>0</Camera:Roll>"
        f"<Camera:AboveGroundAltitude>{agl}</Camera:AboveGroundAltitude>"
        f"<Camera:PositionLatitudeFused>{lat}</Camera:PositionLatitudeFused>"
        f"<Camera:PositionLongitudeFused>{lon}</Camera:PositionLongitudeFused>"
        "<Camera:PositionAltitudeFused>80</Camera:PositionAltitudeFused>"
        "</rdf:Description></rdf:RDF></x:xmpmeta>"
    ).encode()
    path.write_bytes(buf.getvalue() + xmp)


def test_normalize_shot_indexes_sorts_and_drops_junk():
    assert normalize_shot_indexes([3, "1", 3, -2, "x", 2.0, 2.5]) == [1, 2, 3]


def test_flight_lines_split_on_heading_change():
    shots = [
        {"index": 1, "lat": 22.50, "lon": 114.00, "yaw_deg": 90.0, "has_pos": True},
        {"index": 2, "lat": 22.50, "lon": 114.001, "yaw_deg": 92.0, "has_pos": True},
        {"index": 3, "lat": 22.50, "lon": 114.002, "yaw_deg": 91.0, "has_pos": True},
        {"index": 4, "lat": 22.501, "lon": 114.002, "yaw_deg": 180.0, "has_pos": True},
        {"index": 5, "lat": 22.502, "lon": 114.002, "yaw_deg": 181.0, "has_pos": True},
    ]
    lines = assign_flight_lines(shots)
    assert [item["line_id"] for item in lines] == [1, 1, 1, 2, 2]


def test_flight_lines_split_on_large_gap():
    shots = [
        {"index": 1, "lat": 22.50, "lon": 114.00, "yaw_deg": 90.0, "has_pos": True},
        {"index": 2, "lat": 22.50, "lon": 114.0002, "yaw_deg": 90.0, "has_pos": True},
        {"index": 3, "lat": 22.50, "lon": 114.0004, "yaw_deg": 90.0, "has_pos": True},
        {"index": 4, "lat": 22.50, "lon": 114.0100, "yaw_deg": 90.0, "has_pos": True},
    ]
    lines = assign_flight_lines(shots)
    assert [item["line_id"] for item in lines] == [1, 1, 1, 2]


def test_scan_groups_one_point_per_exposure(tmp_path: Path):
    _jpeg_with_xmp(tmp_path / "MAX_0001_Color_D.jpg", lat=22.5, lon=114.0, yaw=80.0)
    (tmp_path / "MAX_0001_450nm_D.tif").write_bytes(b"ms")
    (tmp_path / "MAX_0001_550nm_D.tif").write_bytes(b"ms")
    _jpeg_with_xmp(tmp_path / "MAX_0002_Color_D.jpg", lat=22.5002, lon=114.0002, yaw=82.0)
    (tmp_path / "MAX_0002_450nm_D.tif").write_bytes(b"ms")
    (tmp_path / "notes.txt").write_text("ignore", encoding="utf-8")

    scan = scan_frame_shots(tmp_path)
    assert scan["camera_source"] == "max_ms"
    assert [shot["index"] for shot in scan["shots"]] == [1, 2]
    assert scan["shots"][0]["bands"] == ["Color", "450nm", "550nm"]
    assert scan["shots"][0]["has_pos"] is True
    assert scan["shots"][0]["line_id"] == 1
    assert scan["n_shots"] == 2
    assert scan["n_with_pos"] == 2


def test_scan_groups_generic_multispectral_names(tmp_path: Path):
    _jpeg_with_xmp(tmp_path / "shot_1_Color.jpg", lat=22.5, lon=114.0, yaw=80.0)
    _write_ms_tif(tmp_path / "shot_1_560nm.tif")
    _write_ms_tif(tmp_path / "shot_1_840nm.tif")
    scan = scan_frame_shots(tmp_path)
    assert scan["camera_source"] == "max_ms"
    assert scan["shots"][0]["bands"] == ["Color", "560nm", "840nm"]
    assert resolve_shot_image(tmp_path, 1, "560nm").name == "shot_1_560nm.tif"


def test_scan_keeps_shot_without_pose_off_the_line(tmp_path: Path):
    _jpeg_with_xmp(tmp_path / "MAX_0001_Color_D.jpg", lat=22.5, lon=114.0, yaw=80.0)
    (tmp_path / "MAX_0002_Color_D.jpg").write_bytes(b"no-pose")
    scan = scan_frame_shots(tmp_path)
    by_index = {shot["index"]: shot for shot in scan["shots"]}
    assert by_index[1]["has_pos"] is True
    assert by_index[1]["line_id"] == 1
    assert by_index[2]["has_pos"] is False
    assert by_index[2]["line_id"] is None
    assert scan["n_with_pos"] == 1


def test_save_rejects_unknown_shot_index():
    db = MagicMock()
    with patch("app.services.frame_shots.busy_job_for_dir", return_value=None):
        with pytest.raises(HTTPException) as caught:
            save_excluded_indexes(
                db,
                input_dir="/data/input/demo",
                shot_indexes=[1, 9],
                user_id=1,
                known_indexes={1, 2},
            )
    assert caught.value.status_code == 400
    db.commit.assert_not_called()


def test_save_rejects_when_frame_job_is_busy():
    db = MagicMock()
    busy = SimpleNamespace(seq=17)
    with patch("app.services.frame_shots.busy_job_for_dir", return_value=busy):
        with pytest.raises(HTTPException) as caught:
            save_excluded_indexes(
                db,
                input_dir="/data/input/demo",
                shot_indexes=[1],
                user_id=1,
                known_indexes={1, 2},
            )
    assert caught.value.status_code == 409
    assert "17" in str(caught.value.detail)
    db.commit.assert_not_called()


def _write_ms_tif(path: Path) -> None:
    Image.new("I;16", (48, 32), 1200).save(path, format="TIFF")


def test_resolve_shot_image_finds_color_and_band(tmp_path: Path):
    _jpeg_with_xmp(tmp_path / "MAX_0001_Color_D.jpg", lat=22.5, lon=114.0, yaw=80.0)
    _write_ms_tif(tmp_path / "MAX_0001_450nm_D.tif")
    color = resolve_shot_image(tmp_path, 1, "Color")
    band = resolve_shot_image(tmp_path, 1, "450nm")
    assert color.name == "MAX_0001_Color_D.jpg"
    assert band.name == "MAX_0001_450nm_D.tif"
    assert color.parent == tmp_path.resolve()


def test_resolve_shot_image_rejects_unknown_band_and_escape(tmp_path: Path):
    _jpeg_with_xmp(tmp_path / "MAX_0001_Color_D.jpg", lat=22.5, lon=114.0, yaw=80.0)
    with pytest.raises(HTTPException) as missing:
        resolve_shot_image(tmp_path, 1, "800nm")
    assert missing.value.status_code == 404
    with pytest.raises(HTTPException) as escaped:
        resolve_shot_image(tmp_path, 1, "../Color")
    assert escaped.value.status_code == 400
    with pytest.raises(HTTPException) as unknown:
        resolve_shot_image(tmp_path, 9, "Color")
    assert unknown.value.status_code == 404


def test_preview_shot_image_makes_small_color_jpeg(tmp_path: Path):
    buf = BytesIO()
    Image.new("RGB", (80, 60), (30, 40, 50)).save(buf, format="JPEG")
    (tmp_path / "MAX_0001_Color_D.jpg").write_bytes(buf.getvalue())
    payload, media = preview_shot_image(tmp_path, 1, "Color", max_side=32)
    assert media == "image/jpeg"
    with Image.open(BytesIO(payload)) as im:
        assert max(im.size) <= 32


def test_preview_shot_image_renders_ms_tif_png(tmp_path: Path):
    _jpeg_with_xmp(tmp_path / "MAX_0001_Color_D.jpg", lat=22.5, lon=114.0, yaw=80.0)
    _write_ms_tif(tmp_path / "MAX_0001_450nm_D.tif")
    payload, media = preview_shot_image(tmp_path, 1, "450nm", max_side=32)
    assert media == "image/png"
    with Image.open(BytesIO(payload)) as im:
        assert im.format == "PNG"
        assert max(im.size) <= 32


def test_list_browse_dirs_returns_child_folders_and_files(tmp_path: Path):
    (tmp_path / "MAX_20251017").mkdir()
    (tmp_path / "MAX_20251017" / "MAX_20251017_001").mkdir()
    (tmp_path / "other").mkdir()
    (tmp_path / ".hidden").mkdir()
    (tmp_path / "notes.txt").write_text("ignore", encoding="utf-8")
    (tmp_path / ".secret").write_text("hide", encoding="utf-8")
    shot = tmp_path / "MAX_20251017" / "MAX_20251017_001"
    (shot / "MAX_0001_Color_D.jpg").write_bytes(b"jpg")
    (shot / "MAX_0001_450nm_D.tif").write_bytes(b"tif")

    listed = list_browse_dirs(tmp_path, browse_root=tmp_path)
    assert listed["path"] == str(tmp_path)
    assert listed["parent"] is None
    assert [item["name"] for item in listed["dirs"]] == ["MAX_20251017", "other"]
    assert listed["dirs"][0]["has_children"] is True
    assert listed["dirs"][1]["has_children"] is False
    assert [item["name"] for item in listed["files"]] == ["notes.txt"]
    assert listed["n_files"] == 1

    nested = list_browse_dirs(tmp_path / "MAX_20251017", browse_root=tmp_path)
    assert nested["parent"] == str(tmp_path)
    assert [item["name"] for item in nested["dirs"]] == ["MAX_20251017_001"]
    assert nested["files"] == []

    leaf = list_browse_dirs(shot, browse_root=tmp_path)
    assert leaf["dirs"] == []
    assert [item["name"] for item in leaf["files"]] == ["MAX_0001_450nm_D.tif", "MAX_0001_Color_D.jpg"]
    assert leaf["n_files"] == 2


def test_list_browse_dirs_hides_other_account_folders(tmp_path: Path):
    (tmp_path / "MAX_20251017").mkdir()
    (tmp_path / "trial1").mkdir()
    (tmp_path / "trial2").mkdir()
    (tmp_path / "pushbroom").mkdir()

    listed = list_browse_dirs(
        tmp_path,
        browse_root=tmp_path,
        hide_dir_names={"trial1", "trial2"},
    )
    assert [item["name"] for item in listed["dirs"]] == ["MAX_20251017", "pushbroom"]

    nested = tmp_path / "MAX_20251017"
    (nested / "trial1").mkdir()
    inside = list_browse_dirs(nested, browse_root=tmp_path, hide_dir_names={"trial1", "trial2"})
    assert [item["name"] for item in inside["dirs"]] == ["trial1"]


def test_frame_browse_root_follows_account_permission(tmp_path: Path):
    input_root = tmp_path / "input"
    output_root = tmp_path / "runs"
    input_root.mkdir()
    output_root.mkdir()
    assert frame_browse_root("admin", admin=True, input_root=input_root) == input_root
    assert frame_browse_root("trial1", admin=False, input_root=input_root) == input_root / "trial1"
    assert frame_browse_root("admin", admin=True, output_root=output_root, kind="output") == output_root
    assert frame_browse_root("trial1", admin=False, output_root=output_root, kind="output") == output_root / "trial1"


def test_nearest_existing_browse_dir_walks_up_missing_output(tmp_path: Path):
    root = tmp_path / "runs"
    kept = root / "kept"
    kept.mkdir(parents=True)
    missing = root / "visual_MAX" / "20261221"
    assert nearest_existing_browse_dir(missing, root) == root
    assert nearest_existing_browse_dir(kept, root) == kept
    with pytest.raises(HTTPException) as outside:
        nearest_existing_browse_dir(tmp_path / "other", root)
    assert outside.value.status_code == 400


def test_hidden_private_dir_names_only_for_admin():
    names = ["admin", "trial1", "trial2", "zdrh"]
    assert hidden_private_dir_names("admin", admin=True, usernames=names) == {"trial1", "trial2", "zdrh"}
    assert hidden_private_dir_names("trial1", admin=False, usernames=names) == set()


def test_missing_user_root_returns_empty_listing(tmp_path: Path):
    root = tmp_path / "trial1"
    listed = empty_browse_listing(root)
    assert listed["path"] == str(root)
    assert listed["root"] == str(root)
    assert listed["parent"] is None
    assert listed["dirs"] == []
    assert listed["files"] == []
    assert listed["n_files"] == 0


def test_list_browse_dirs_rejects_escape_and_files(tmp_path: Path):
    (tmp_path / "keep").mkdir()
    outside = tmp_path.parent
    with pytest.raises(HTTPException) as escaped:
        list_browse_dirs(outside, browse_root=tmp_path)
    assert escaped.value.status_code == 400

    sneaky = tmp_path / "keep" / ".." / ".."
    with pytest.raises(HTTPException) as dotted:
        list_browse_dirs(sneaky, browse_root=tmp_path)
    assert dotted.value.status_code == 400

    file_path = tmp_path / "notes.txt"
    file_path.write_text("x", encoding="utf-8")
    with pytest.raises(HTTPException) as not_dir:
        list_browse_dirs(file_path, browse_root=tmp_path)
    assert not_dir.value.status_code == 400


def test_save_empty_list_keeps_the_row():
    db = MagicMock()
    row = SimpleNamespace(shot_indexes=[1, 2], updated_by=None, updated_at=None)
    db.get.return_value = row
    with patch("app.services.frame_shots.busy_job_for_dir", return_value=None):
        saved = save_excluded_indexes(
            db,
            input_dir="/data/input/demo",
            shot_indexes=[],
            user_id=3,
            known_indexes={1, 2},
        )
    assert saved == []
    assert row.shot_indexes == []
    assert row.updated_by == 3
    db.add.assert_not_called()
    db.commit.assert_called_once()

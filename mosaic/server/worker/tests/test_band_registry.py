"""通用波段描述：不把 group 编号直接解释成固定波长。"""

from pathlib import Path

from ms_mosaic.band_registry import (
    BandDescriptor,
    build_manifest,
    describe_band,
    group_index_of,
    legacy_s810_label,
    resolve_geometry_primary,
    resolve_product_label,
)
from ms_mosaic.scene import ordered_bands


def test_describe_numeric_wavelength():
    item = describe_band("560nm")
    assert item.band_id == "560nm"
    assert item.center_wavelength_nm == 560
    assert item.role == "visible"
    assert item.metadata_source == "name"


def test_describe_unknown_name_keeps_identity():
    item = describe_band("NIR2")
    assert item.band_id == "NIR2"
    assert item.center_wavelength_nm is None
    assert item.role == "unknown"


def test_geometry_primary_prefers_color_then_first_spectral():
    assert resolve_geometry_primary(["850nm", "Color", "560nm"]) == "Color"
    assert resolve_geometry_primary(["840nm", "560nm", "717nm"]) == "560nm"


def test_group_index_follows_ordered_bands_not_s810_table():
    order = ordered_bands(["Color", "475nm", "560nm", "668nm", "840nm"])
    assert group_index_of("Color", order) == 0
    assert group_index_of("475nm", order) == 1
    assert group_index_of("560nm", order) == 2
    assert group_index_of("840nm", order) == 4


def test_manifest_roundtrip_resolves_group_without_guessing(tmp_path):
    order = ordered_bands(["Color", "560nm", "840nm"])
    manifest = build_manifest(order)
    path = tmp_path / "band_manifest.json"
    path.write_text(__import__("json").dumps(manifest), encoding="utf-8")
    label = resolve_product_label("Orthomosaic_pix_surf_group2.tif", manifest=manifest)
    assert label["band"] == "840nm"
    assert label["center_wavelength_nm"] == 840
    assert label["source"] == "manifest"


def test_legacy_s810_group_mapping_only_when_requested():
    assert legacy_s810_label(1) == "450nm"
    label = resolve_product_label("Orthomosaic_pix_surf_group1.tif", manifest=None, legacy_s810=True)
    assert label["band"] == "450nm"
    unknown = resolve_product_label("Orthomosaic_pix_surf_group1.tif", manifest=None, legacy_s810=False)
    assert unknown["band"] == "group1"
    assert unknown["center_wavelength_nm"] is None


def test_descriptor_does_not_invent_missing_fields():
    item = BandDescriptor(band_id="650nm", name="650nm")
    assert item.bandwidth_nm is None
    assert item.camera_id is None
    assert item.nodata is None

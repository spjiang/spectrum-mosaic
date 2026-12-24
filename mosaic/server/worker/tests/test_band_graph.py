"""动态波段关系图：参考波段和桥接关系不绑定固定波长。"""

from ms_mosaic.band_graph import (
    adjacent_anchor,
    candidate_pairs,
    cycle_gap,
    cycle_gap_interior,
    pick_reference,
)


def test_pick_reference_without_550nm():
    assert pick_reference(["475nm", "560nm", "668nm", "840nm"]) == "560nm"
    assert pick_reference(["840nm", "900nm"]) == "840nm"
    assert pick_reference(["NIR_A", "NIR_B"]) in {"NIR_A", "NIR_B"}


def test_candidate_pairs_include_direct_and_neighbors():
    pairs = candidate_pairs(["560nm", "668nm", "717nm", "840nm"], "560nm")
    assert ("668nm", "560nm") in pairs
    assert ("840nm", "560nm") in pairs
    assert ("717nm", "668nm") in pairs or ("668nm", "717nm") in pairs
    assert ("840nm", "717nm") in pairs or ("717nm", "840nm") in pairs


def test_adjacent_anchor_uses_nearest_available_neighbor():
    bands = ["560nm", "668nm", "717nm", "840nm"]
    assert adjacent_anchor("840nm", bands, "560nm") == "717nm"
    assert adjacent_anchor("717nm", bands, "560nm") == "668nm"
    assert adjacent_anchor("668nm", bands, "560nm") == "717nm"


def test_cycle_gap_detects_inconsistent_path():
    import numpy as np

    identity = np.eye(3)
    shift = np.array([[1.0, 0.0, 4.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]])
    assert cycle_gap(identity, identity, identity, (640, 480)) < 0.1
    assert cycle_gap(shift, identity, identity, (640, 480)) > 3.0
    assert cycle_gap_interior(identity, identity, identity, (640, 480)) < 0.1
    assert cycle_gap_interior(shift, identity, identity, (640, 480)) > 3.0

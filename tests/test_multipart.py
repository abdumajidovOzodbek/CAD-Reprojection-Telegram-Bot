"""Tests for multi-part polygon handling.

A single CAD entity can carry several closed loops: a hatch drawn over two
separate areas, for example. GDAL's DXF reader hands that over as one polygon
whose first loop is the shell and every later loop a hole, which is invalid
whenever a loop actually lies outside the shell, and understates the area by
the size of the loops it mistook for holes. These tests pin down that the
repair keeps every part, that genuine holes survive it, and that the export
does not scatter a drawing's polygons across two Shapefiles.
"""

import zipfile
from pathlib import Path

import geopandas as gpd
import pytest
from shapely.geometry import MultiPolygon, Polygon, box

import bot

# The sample drawing that exposed this: one HATCH, two disjoint quads.
REAL_HATCH_DXF = Path(r"C:\Users\ozodq\OneDrive\Рабочий стол\Drawing1.dxf")

ORIGIN_X = 19170.0
ORIGIN_Y = 75040.0


def _two_loop_hatch_as_gdal_reads_it() -> Polygon:
    """One shell plus a disjoint ring recorded as an interior ring.

    This is the exact shape of the defect: the second loop is 60 m away from
    the shell, so it cannot be a hole, yet it arrives as one.
    """
    shell = box(ORIGIN_X, ORIGIN_Y, ORIGIN_X + 10.0, ORIGIN_Y + 10.0)
    stray = box(ORIGIN_X + 60.0, ORIGIN_Y, ORIGIN_X + 66.0, ORIGIN_Y + 6.0)
    return Polygon(shell.exterior.coords, [list(stray.exterior.coords)])


def _frame(*geometries, crs=None) -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {"Layer": ["0"] * len(geometries)},
        geometry=list(geometries),
        crs=crs or bot.SOURCE_CRS,
    )


# ---------------------------------------------------------------------------
# Repair
# ---------------------------------------------------------------------------


def test_disjoint_loop_becomes_a_second_part_rather_than_a_hole():
    misread = _two_loop_hatch_as_gdal_reads_it()
    assert not misread.is_valid
    # 100 m² shell with 36 m² subtracted as if it were a hole.
    assert misread.area == pytest.approx(64.0)

    repaired = bot._repair_polygons(_frame(misread))

    assert len(repaired) == 1
    geometry = repaired.geometry.iloc[0]
    assert geometry.geom_type == "MultiPolygon"
    assert len(geometry.geoms) == 2
    assert geometry.is_valid
    assert geometry.area == pytest.approx(136.0)


def test_repair_keeps_a_genuine_hole_as_a_hole():
    donut = Polygon(
        box(ORIGIN_X, ORIGIN_Y, ORIGIN_X + 10.0, ORIGIN_Y + 10.0).exterior.coords,
        [list(box(ORIGIN_X + 2.0, ORIGIN_Y + 2.0, ORIGIN_X + 4.0, ORIGIN_Y + 4.0).exterior.coords)],
    )
    assert donut.is_valid

    repaired = bot._repair_polygons(_frame(donut))

    geometry = repaired.geometry.iloc[0]
    assert geometry.geom_type == "Polygon"
    assert len(geometry.interiors) == 1
    assert geometry.area == pytest.approx(96.0)


def test_repair_preserves_attributes_and_row_order():
    valid = box(ORIGIN_X, ORIGIN_Y, ORIGIN_X + 5.0, ORIGIN_Y + 5.0)
    frame = gpd.GeoDataFrame(
        {"Layer": ["first", "second"]},
        geometry=[valid, _two_loop_hatch_as_gdal_reads_it()],
        crs=bot.SOURCE_CRS,
    )

    repaired = bot._repair_polygons(frame)

    assert repaired["Layer"].tolist() == ["first", "second"]
    assert repaired.crs == frame.crs
    assert repaired.geometry.iloc[0].equals(valid)


def test_repair_leaves_a_valid_frame_untouched():
    frame = _frame(box(ORIGIN_X, ORIGIN_Y, ORIGIN_X + 5.0, ORIGIN_Y + 5.0))

    assert bot._repair_polygons(frame) is frame


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


def test_single_and_multi_part_polygons_share_one_shapefile(tmp_path):
    single = box(ORIGIN_X, ORIGIN_Y, ORIGIN_X + 10.0, ORIGIN_Y + 10.0)
    multi = MultiPolygon(
        [
            box(ORIGIN_X + 20.0, ORIGIN_Y, ORIGIN_X + 25.0, ORIGIN_Y + 5.0),
            box(ORIGIN_X + 30.0, ORIGIN_Y, ORIGIN_X + 34.0, ORIGIN_Y + 4.0),
        ]
    )

    count = bot._write_shapefiles(_frame(single, multi), tmp_path, "mixed")

    assert count == 1
    assert sorted(path.name for path in tmp_path.glob("*.shp")) == ["mixed.shp"]

    written = gpd.read_file(tmp_path / "mixed.shp")
    assert len(written) == 2
    assert written.geometry.area.sum() == pytest.approx(single.area + multi.area)


def test_points_still_get_their_own_shapefile(tmp_path):
    from shapely.geometry import Point

    frame = _frame(
        box(ORIGIN_X, ORIGIN_Y, ORIGIN_X + 10.0, ORIGIN_Y + 10.0),
        Point(ORIGIN_X, ORIGIN_Y),
    )

    count = bot._write_shapefiles(frame, tmp_path, "mixed")

    assert count == 2
    assert sorted(path.name for path in tmp_path.glob("*.shp")) == [
        "mixed_point.shp",
        "mixed_polygon.shp",
    ]


# ---------------------------------------------------------------------------
# ZIP -> DXF
# ---------------------------------------------------------------------------


def test_every_part_and_hole_becomes_a_polyline():
    multi = MultiPolygon(
        [
            box(ORIGIN_X, ORIGIN_Y, ORIGIN_X + 5.0, ORIGIN_Y + 5.0),
            box(ORIGIN_X + 10.0, ORIGIN_Y, ORIGIN_X + 14.0, ORIGIN_Y + 4.0),
        ]
    )
    lines = bot._polygon_to_linestring(multi)
    assert lines.geom_type == "MultiLineString"
    assert len(lines.geoms) == 2

    donut = Polygon(
        box(ORIGIN_X, ORIGIN_Y, ORIGIN_X + 10.0, ORIGIN_Y + 10.0).exterior.coords,
        [list(box(ORIGIN_X + 2.0, ORIGIN_Y + 2.0, ORIGIN_X + 4.0, ORIGIN_Y + 4.0).exterior.coords)],
    )
    rings = bot._polygon_to_linestring(donut)
    assert rings.geom_type == "MultiLineString"
    assert len(rings.geoms) == 2, "the hole must reach the DXF as its own polyline"


# ---------------------------------------------------------------------------
# End to end, against the drawing that exposed the defect
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not REAL_HATCH_DXF.is_file(), reason="the sample hatch drawing is not available"
)
def test_real_two_loop_hatch_keeps_its_full_area(tmp_path):
    local_copy = tmp_path / "hatch.dxf"
    local_copy.write_bytes(REAL_HATCH_DXF.read_bytes())

    result = bot.convert_and_package(local_copy, tmp_path)

    assert result.shapefile_count == 1
    assert result.feature_count == 1

    extracted = tmp_path / "extracted"
    extracted.mkdir()
    with zipfile.ZipFile(result.archive_path) as archive:
        archive.extractall(extracted)

    written = gpd.read_file(next(extracted.glob("*.shp")))
    geometry = written.to_crs(bot.SOURCE_CRS).geometry.iloc[0]

    assert geometry.is_valid
    assert geometry.geom_type == "MultiPolygon"
    assert len(geometry.geoms) == 2
    # The two quads measure 55.92 m² and 29.64 m² in the drawing's own units.
    assert geometry.area == pytest.approx(85.5605, abs=1e-3)

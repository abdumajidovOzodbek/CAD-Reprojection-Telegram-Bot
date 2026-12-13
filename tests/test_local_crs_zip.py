"""Tests for Shapefile ZIPs saved in the local CRS.

A .prj file cannot store the towgs84 datum shift. Read naively, such a file
reprojects to EPSG:3857 about 63 m off. In /fix that misplaced every untouched
feature, while repaired buildings went through SOURCE_CRS and landed correctly,
so the two ended up apart. ZIP to DXF never applied the shift and was not
affected; its test guards against that changing.
"""

import subprocess
import zipfile
from pathlib import Path

import geopandas as gpd
import pytest
from shapely.geometry import box

import bot

X = 19170.0
Y = 75040.0
PLOT = box(X, Y, X + 60, Y + 60)
SMALL = box(X + 10, Y + 10, X + 15, Y + 15)
LARGE = box(X + 14.9, Y + 10, X + 30, Y + 25)  # overlaps SMALL by 10 cm
PARCEL = [PLOT, SMALL, LARGE]


def _zip_parcel(folder: Path, crs) -> Path:
    source = folder / "source"
    source.mkdir(parents=True)
    frame = gpd.GeoDataFrame({"Layer": ["0"] * 3}, geometry=PARCEL, crs=bot.SOURCE_CRS)
    frame.to_crs(crs).to_file(source / "parcel.shp", engine="fiona")
    archive_path = folder / "parcel.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        for component in source.iterdir():
            archive.write(component, arcname=component.name)
    return archive_path


def _frame(crs) -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(geometry=[PLOT], crs=crs)


def test_fix_gives_the_same_result_for_both_coordinate_systems(tmp_path):
    results = {}
    for name, crs in (("local", bot.SOURCE_CRS), ("mercator", bot.TARGET_CRS)):
        result = bot.convert_with_autofix(
            _zip_parcel(tmp_path / name, crs),
            tmp_path / name / "work",
            checks=bot.CHECKS_FOR_MODE[bot.CALLBACK_SIBLINGS],
        )
        assert len(result.sibling_report.fixed) == 1
        assert result.residual_violations == []
        assert result.sibling_violations == []
        results[name] = gpd.read_file(f"zip://{result.archive_path.as_posix()}")

    for local, mercator in zip(results["local"].geometry, results["mercator"].geometry):
        assert local.hausdorff_distance(mercator) < 0.01


def test_zip_to_dxf_keeps_local_coordinates(tmp_path, monkeypatch):
    """ogr2ogr is replaced, so this checks the linework handed over to it."""
    handed_over = []

    def fake_ogr2ogr(command, **_):
        handed_over.append(gpd.read_file(command[-1]))
        Path(command[-2]).write_text("dxf")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(bot.shutil, "which", lambda name: name)
    monkeypatch.setattr(bot.subprocess, "run", fake_ogr2ogr)

    bot.convert_zip_to_dxf(_zip_parcel(tmp_path, bot.SOURCE_CRS), tmp_path)

    for line, original in zip(handed_over[0].geometry, PARCEL, strict=True):
        assert line.hausdorff_distance(original.exterior) < 1e-6


def test_a_prj_rounded_by_other_software_is_still_recognised():
    rounded = "+proj=tmerc +lon_0=69 +x_0=-182.27 +y_0=-4500719.767 +ellps=krass +units=m"
    assert bot._restore_local_crs(_frame(rounded)).crs == bot.SOURCE_CRS


@pytest.mark.parametrize(
    "crs",
    [
        bot.TARGET_CRS,
        "EPSG:4326",
        "EPSG:28412",  # same ellipsoid and meridian, different origin
        bot.SOURCE_CRS.replace("23.92", "25"),  # carries a shift of its own
        bot.SOURCE_CRS.replace("lon_0=69", "lon_0=66"),
    ],
)
def test_other_coordinate_systems_are_left_alone(crs):
    frame = _frame(crs)
    assert bot._restore_local_crs(frame) is frame


def test_a_missing_crs_is_left_for_the_caller():
    frame = _frame(None)
    assert bot._restore_local_crs(frame) is frame

"""Tests that the speed-ups return exactly what the slower code did.

Each shortcut here skips work that cannot change the answer: buildings whose
bounding boxes are apart cannot overlap, open lines cannot become polygons.
These tests check the answers are still the same, on randomised layouts.
"""

import asyncio
import itertools
import random
from types import SimpleNamespace
from unittest.mock import AsyncMock

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import LineString, MultiLineString, Point, box

import autofix
import bot

X = 19170.0
Y = 75040.0


def _random_buildings(seed: int, count: int = 60):
    rng = random.Random(seed)
    buildings = []
    for _ in range(count):
        x, y = rng.uniform(0, 190), rng.uniform(0, 190)
        buildings.append(box(X + x, Y + y, X + x + rng.uniform(2, 12), Y + y + rng.uniform(2, 12)))
    return [box(X - 10, Y - 10, X + 210, Y + 210), *buildings]


def _brute_force_sibling_overlaps(frame, epsilon=1e-9):
    _, positions = autofix.identify_plot_and_buildings(frame)
    found = []
    for first, second in itertools.combinations(positions, 2):
        area = frame.geometry.iloc[first].intersection(frame.geometry.iloc[second]).area
        if area > epsilon:
            found.append((first, second, area))
    return found


@pytest.mark.parametrize("seed", range(5))
def test_indexed_overlap_check_matches_checking_every_pair(seed):
    frame = gpd.GeoDataFrame(geometry=_random_buildings(seed), crs=bot.SOURCE_CRS)
    expected = _brute_force_sibling_overlaps(frame)
    assert expected, "the layout has no overlaps, so this test proves nothing"

    found = autofix.verify_no_sibling_overlap(frame)

    assert [pair[:2] for pair in found] == [pair[:2] for pair in expected]
    assert [pair[2] for pair in found] == pytest.approx([pair[2] for pair in expected])


@pytest.mark.parametrize("seed", range(5))
def test_indexed_sibling_repair_matches_checking_every_pair(seed, monkeypatch):
    frame = gpd.GeoDataFrame(geometry=_random_buildings(seed), crs=bot.SOURCE_CRS)
    config = autofix.AutofixConfig(sibling_tolerance_m=5.0, max_outside_area_m2=50.0)

    indexed, indexed_report = autofix.resolve_sibling_overlaps(frame, config)

    def everyone_is_near(positions, geometries):
        return {p: set(positions) - {p} for p in positions}

    monkeypatch.setattr(autofix, "_bounding_box_neighbours", everyone_is_near)
    exhaustive, exhaustive_report = autofix.resolve_sibling_overlaps(frame, config)

    assert indexed_report.pairs == exhaustive_report.pairs
    assert indexed.geometry.geom_equals_exact(exhaustive.geometry, 0).all()
    assert indexed_report.fixed, "nothing was trimmed, so this test proves nothing"


def _convert_lines_one_by_one(frame):
    """The implementation before the speed-up, kept as the reference."""
    geometry_name = frame.geometry.name
    geom_types = frame.geometry.geom_type
    source_positions, new_geometries, changed = [], [], False
    for pos, (gtype, geometry) in enumerate(zip(geom_types, frame.geometry)):
        if geometry is None or gtype not in {"LineString", "MultiLineString"}:
            source_positions.append(pos)
            new_geometries.append(geometry)
            continue
        polygons = bot._line_to_polygons(geometry)
        if polygons:
            changed = True
            source_positions.extend([pos] * len(polygons))
            new_geometries.extend(polygons)
        else:
            source_positions.append(pos)
            new_geometries.append(geometry)
    if not changed:
        return frame
    converted = frame.iloc[source_positions].reset_index(drop=True).copy()
    converted[geometry_name] = gpd.GeoSeries(new_geometries, index=converted.index, crs=frame.crs)
    return converted.set_geometry(geometry_name)


def test_line_conversion_matches_converting_one_line_at_a_time():
    square = [(X, Y), (X + 10, Y), (X + 10, Y + 10), (X, Y + 10), (X, Y)]
    figure_eight = [(X, Y), (X + 10, Y + 10), (X + 10, Y), (X, Y + 10), (X, Y)]
    two_rooms = MultiLineString(
        [square, [(X + 20, Y), (X + 25, Y), (X + 25, Y + 5), (X + 20, Y)]]
    )
    geometries = [
        LineString([(X, Y), (X + 5, Y)]),  # open
        LineString(square),  # closed
        Point(X, Y),
        LineString(figure_eight),  # closed but self-crossing
        None,
        MultiLineString([square[:3], square[2:]]),  # closed only as a whole
        two_rooms,  # two closed rings: two polygons from one row
        MultiLineString([square, [(X, Y), (X + 3, Y + 3)]]),  # one ring, one open
        LineString(),  # empty
        box(X, Y, X + 1, Y + 1),  # already a polygon
    ]
    frame = gpd.GeoDataFrame(
        {"Text": [str(i) for i in range(len(geometries))]},
        geometry=geometries,
        crs=bot.SOURCE_CRS,
    )

    expected = _convert_lines_one_by_one(frame)
    converted = bot._convert_lines_to_polygons(frame)

    assert converted["Text"].tolist() == expected["Text"].tolist()
    assert "6" in converted["Text"].tolist()
    assert converted["Text"].tolist().count("6") == 2, "two rooms, two polygons"
    for got, want in zip(converted.geometry, expected.geometry):
        if want is None:
            assert got is None
        else:
            assert got.equals_exact(want, 0)


def test_frame_without_closed_lines_is_returned_untouched():
    frame = gpd.GeoDataFrame(geometry=[LineString([(X, Y), (X + 5, Y)])], crs=bot.SOURCE_CRS)
    assert bot._convert_lines_to_polygons(frame) is frame


def test_mixed_elevation_is_flattened_but_all_3d_is_kept():
    flat = box(X, Y, X + 5, Y + 5)
    raised = gpd.GeoSeries([flat]).force_3d(2.0).iloc[0]

    mixed = gpd.GeoDataFrame(geometry=[flat, raised], crs=bot.SOURCE_CRS)
    assert not bot._uniform_dimensions(mixed).has_z.any()

    all_3d = gpd.GeoDataFrame(geometry=[raised, raised], crs=bot.SOURCE_CRS)
    assert bot._uniform_dimensions(all_3d) is all_3d


def test_empty_numeric_columns_stay_text_but_filled_ones_do_not():
    frame = gpd.GeoDataFrame(
        {"PaperSpace": [float("nan")] * 2, "Elevation": [1.0, float("nan")]},
        geometry=[Point(X, Y), Point(X, Y)],
        crs=bot.SOURCE_CRS,
    )
    result = bot._null_columns_as_text(frame)

    assert result["PaperSpace"].dtype == object
    assert result["PaperSpace"].isna().all()
    assert result["Elevation"].dtype == frame["Elevation"].dtype


def test_status_edit_finishes_before_an_error_status():
    """A slow "Converting..." must never overwrite the error shown after it."""
    shown = []

    async def slow_edit(text):
        await asyncio.sleep(0.05)
        shown.append(text)

    status = SimpleNamespace(edit_text=slow_edit)

    def fail():
        raise bot.ConversionError("bad drawing")

    async def scenario():
        try:
            await bot._run_with_status(status, "Converting...", fail)
        except bot.ConversionError:
            await bot._edit_status(status, "Could not process the file")

    asyncio.run(scenario())
    assert shown == ["Converting...", "Could not process the file"]


def test_work_runs_while_the_status_edit_is_in_flight():
    import threading

    edit_started = threading.Event()
    work_saw_edit_pending = []

    async def slow_edit(text):
        edit_started.set()
        await asyncio.sleep(0.2)

    def work():
        edit_started.wait(1)
        work_saw_edit_pending.append(True)
        return 42

    result = asyncio.run(
        bot._run_with_status(SimpleNamespace(edit_text=slow_edit), "x", work)
    )
    assert result == 42
    assert work_saw_edit_pending == [True]


def test_upload_indicator_failure_is_swallowed():
    telegram = SimpleNamespace(send_chat_action=AsyncMock(side_effect=bot.TelegramError("x")))

    async def scenario():
        bot._show_uploading(SimpleNamespace(bot=telegram), 1)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    asyncio.run(scenario())
    telegram.send_chat_action.assert_awaited_once()
    assert not bot._BACKGROUND_TASKS

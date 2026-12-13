"""Tests for building numbers in the /fix report and the exported attributes.

A report that says two buildings overlap is only useful if the user can find
them, so the numbers in the message must be the numbers in the Shapefile.
"""

import asyncio
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import geopandas as gpd
import pytest
from shapely.geometry import box

import bot

X = 19170.0
Y = 75040.0
SIBLING_CHECKS = bot.CHECKS_FOR_MODE[bot.CALLBACK_SIBLINGS]


def _box(x1, y1, x2, y2):
    return box(X + x1, Y + y1, X + x2, Y + y2)


# The plot sits in the middle of the rows, so row positions and building
# numbers differ. Buildings 1+2 overlap by 10 cm, buildings 3+4 by 5 m.
SMALL = _box(10, 10, 15, 15)
PLOT = _box(0, 0, 60, 60)
LARGE = _box(14.9, 10, 30, 25)
WRONG_SMALL = _box(10, 40, 20, 50)
WRONG_LARGE = _box(15, 40, 35, 55)
ALONE = _box(50, 50, 55, 55)
PARCEL = [SMALL, PLOT, LARGE, WRONG_SMALL, WRONG_LARGE, ALONE]


def _zip_parcel(folder: Path, geometries, **columns) -> Path:
    source = folder / "source"
    source.mkdir(parents=True)
    columns = columns or {"Layer": ["0"] * len(geometries)}
    frame = gpd.GeoDataFrame(columns, geometry=geometries, crs=bot.SOURCE_CRS)
    frame.to_crs(bot.TARGET_CRS).to_file(source / "parcel.shp", engine="fiona")
    archive_path = folder / "parcel.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        for component in source.iterdir():
            archive.write(component, arcname=component.name)
    return archive_path


def _read(archive_path: Path) -> gpd.GeoDataFrame:
    return gpd.read_file(f"zip://{archive_path.as_posix()}").fillna("")


def _fix(tmp_path: Path, archive: Path, name="work", checks=SIBLING_CHECKS):
    return bot.convert_with_autofix(archive, tmp_path / name, checks=checks)


def test_attributes_say_which_buildings_overlapped(tmp_path):
    written = _read(_fix(tmp_path, _zip_parcel(tmp_path, PARCEL)).archive_path)

    assert written["BLDG_NO"].tolist() == [1, 0, 2, 3, 4, 5]
    assert written["OVL_FIXED"].tolist() == ["2", "", "1", "", "", ""]
    assert written["OVL_LEFT"].tolist() == ["", "", "", "4", "3", ""]


def test_caption_uses_the_same_numbers_and_lists_each_pair_once(tmp_path):
    caption = bot.build_caption(_fix(tmp_path, _zip_parcel(tmp_path, PARCEL)))

    assert caption.startswith("⚠️ Partly corrected")
    assert "Separated buildings 1 and 2" in caption
    assert "trimmed off building 2" in caption
    assert caption.count("buildings 3 and 4") == 1
    assert "BLDG_NO" in caption
    assert "extend past the plot" not in caption


def test_an_unfixed_overlap_is_not_reported_as_nothing_to_correct(tmp_path):
    archive = _zip_parcel(tmp_path, [PLOT, WRONG_SMALL, WRONG_LARGE])
    caption = bot.build_caption(_fix(tmp_path, archive))

    assert "Nothing to correct" not in caption
    assert "NOT fixed" in caption
    assert "buildings 1 and 2" in caption


def test_one_building_overlapping_several_lists_them_all(tmp_path):
    hub = _box(10, 10, 40, 40)
    archive = _zip_parcel(
        tmp_path, [PLOT, hub, _box(5, 12, 15, 18), _box(35, 12, 45, 18)]
    )
    written = _read(_fix(tmp_path, archive).archive_path)

    assert written["OVL_LEFT"].tolist() == ["", "2, 3", "1", "1"]


def test_other_modes_number_buildings_without_claiming_an_overlap_check(tmp_path):
    result = _fix(
        tmp_path,
        _zip_parcel(tmp_path, PARCEL),
        checks=bot.CHECKS_FOR_MODE[bot.CALLBACK_OVERLAP],
    )
    written = _read(result.archive_path)

    assert "BLDG_NO" in written.columns
    assert "OVL_LEFT" not in written.columns


def test_sending_a_result_back_replaces_the_columns(tmp_path):
    first = _fix(tmp_path, _zip_parcel(tmp_path, PARCEL))
    second = _read(_fix(tmp_path, first.archive_path, "again").archive_path)

    ours = [c for c in second.columns if c.startswith(("BLDG_NO", "OVL_"))]
    assert ours == ["BLDG_NO", "OVL_FIXED", "OVL_LEFT"]
    # 1 and 2 are already apart, 3 and 4 still overlap.
    assert second["OVL_FIXED"].tolist() == [""] * 6
    assert second["OVL_LEFT"].tolist() == ["", "", "", "4", "3", ""]


def test_a_building_number_column_of_the_users_own_survives(tmp_path):
    own = ["A7", "plot", "A9"]
    archive = _zip_parcel(tmp_path, [SMALL, PLOT, LARGE], BLDG_NO=own)
    written = _read(_fix(tmp_path, archive).archive_path)

    assert written["BLDG_NO"].tolist() == [1, 0, 2]
    assert written["BLDG_NO_IN"].tolist() == own


def test_split_message_keeps_every_line_within_the_limit():
    text = "\n".join(f"line {i}" for i in range(200))
    chunks = bot._split_message(text, limit=100)

    assert all(0 < len(chunk) <= 100 for chunk in chunks)
    assert "\n".join(chunks).split("\n") == text.split("\n")


@pytest.mark.parametrize("pair_count, follow_ups", [(1, 0), (20, 1)])
def test_a_long_report_is_sent_in_full(tmp_path, pair_count, follow_ups):
    """Twenty bad pairs do not fit a caption, and none may be cut off."""
    geometries = [_box(0, 0, 500, 60)]
    for i in range(pair_count):
        geometries += [_box(i * 20, 10, i * 20 + 8, 20), _box(i * 20 + 4, 10, i * 20 + 14, 22)]
    scratch = tmp_path / "scratch"
    parcel = _zip_parcel(scratch, geometries)

    telegram = SimpleNamespace(
        send_message=AsyncMock(), send_document=AsyncMock(), send_chat_action=AsyncMock()
    )
    update = SimpleNamespace(
        effective_message=SimpleNamespace(chat_id=1),
        effective_chat=SimpleNamespace(id=1),
    )
    flow = {"mode": bot.CALLBACK_SIBLINGS, "parcel": str(parcel), "scratch": str(scratch)}
    asyncio.run(
        bot._process_flow(update, SimpleNamespace(bot=telegram), flow, neighbours_path=None)
    )

    caption = telegram.send_document.await_args.kwargs["caption"]
    assert len(caption) <= bot.TELEGRAM_CAPTION_LIMIT
    messages = [call.kwargs["text"] for call in telegram.send_message.await_args_list[1:]]
    assert len(messages) == follow_ups
    everything = "\n".join([caption, *messages])
    for i in range(pair_count):
        assert f"buildings {2 * i + 1} and {2 * i + 2}:" in everything

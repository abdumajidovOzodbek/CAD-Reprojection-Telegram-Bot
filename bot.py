"""Telegram bot for reprojecting CAD vector files into Shapefile ZIP archives."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

import geopandas as gpd
import numpy as np
import pandas as pd
import pyogrio
import shapely
from pyproj import CRS
from shapely import make_valid
from shapely.geometry import GeometryCollection, MultiPolygon, Polygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import polygonize
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatAction
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, CallbackQueryHandler, filters

import autofix
from autofix import AutofixConfig, AutofixError
from database import DatabaseManager


LOGGER = logging.getLogger("cad-reprojection-bot")

# User authorization settings
MAIN_ADMIN_ID = 7657310374
db_manager = None  # Database manager initialized in main()

SOURCE_CRS = (
    "+proj=tmerc +lat_0=0 +lon_0=69 +k=1 +x_0=-182.2698 "
    "+y_0=-4500719.7668 +ellps=krass "
    "+towgs84=23.92,-141.27,-80.9,0,0.35,0.82,-0.12000000004786 "
    "+units=m +no_defs +type=crs"
)
TARGET_CRS = "EPSG:3857"
# Vectorised GDAL access. Fiona builds a Python object per feature, which made
# reading a 22 MB survey DXF take 17 s instead of 3.5 s.
IO_ENGINE = "pyogrio"
GDAL_ERRORS = (pyogrio.errors.DataSourceError, pyogrio.errors.DataLayerError)
# Fastest deflate: on a 20 MB Shapefile it saves 0.9 s for a 2% larger ZIP.
ZIP_COMPRESS_LEVEL = 1
SUPPORTED_EXTENSIONS = {".dxf", ".dwg"}
SUPPORTED_ZIP_EXTENSION = ".zip"
SUPPORTED_GEOMETRY_TYPES = {
    "Point",
    "MultiPoint",
    "LineString",
    "MultiLineString",
    "Polygon",
    "MultiPolygon",
}


def _positive_int_env(name: str, default: int) -> int:
    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a positive integer") from exc
    if value <= 0:
        raise RuntimeError(f"{name} must be a positive integer")
    return value


def _positive_float_env(name: str, default: float) -> float:
    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    try:
        value = float(raw_value)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a positive number") from exc
    if value <= 0:
        raise RuntimeError(f"{name} must be a positive number")
    return value


MAX_INPUT_FILE_SIZE_BYTES = (
    _positive_int_env("MAX_INPUT_FILE_SIZE_MB", 50) * 1024 * 1024
)
DWG_CONVERSION_TIMEOUT_SECONDS = _positive_int_env("DWG_CONVERSION_TIMEOUT_SECONDS", 120)
LINE_BUFFER_DISTANCE = _positive_float_env("LINE_BUFFER_DISTANCE_M", 0.1)


# ============================================================================
# /fix Workflow Constants & Data Structures
# ============================================================================

# State management
PENDING_FIX_KEY = "pending_fix"

# Callback payloads
CALLBACK_OVERLAP = "fix_overlap"
CALLBACK_NEIGHBOURS = "fix_neighbours"
CALLBACK_SIBLINGS = "fix_siblings"
CALLBACK_SKIP_NEIGHBOURS = "fix_skip_neighbours"
CALLBACK_CANCEL = "fix_cancel"

# Flow stages
STAGE_AWAIT_PARCEL = "await_parcel"
STAGE_AWAIT_NEIGHBOURS = "await_neighbours"

# Repair checks
CHECK_CONTAINMENT = "containment"
CHECK_SIBLINGS = "siblings"

CHECKS_FOR_MODE = {
    CALLBACK_OVERLAP: frozenset({CHECK_CONTAINMENT}),
    CALLBACK_NEIGHBOURS: frozenset({CHECK_CONTAINMENT}),
    CALLBACK_SIBLINGS: frozenset({CHECK_CONTAINMENT, CHECK_SIBLINGS}),
}

POLYGON_GEOMETRY_TYPES = frozenset({"Polygon", "MultiPolygon"})

# Attributes added to every /fix result (DBF names are limited to 10 characters).
BUILDING_NUMBER_FIELD = "BLDG_NO"  # 1, 2, 3...; the land plot is 0
# Added only when buildings were checked against each other. Each holds the
# numbers of the other buildings involved, for example "2, 5".
OVERLAP_FIXED_FIELD = "OVL_FIXED"
OVERLAP_LEFT_FIELD = "OVL_LEFT"

TELEGRAM_CAPTION_LIMIT = 1024
TELEGRAM_MESSAGE_LIMIT = 4096


@dataclass(frozen=True)
class FixResult:
    """Result of a /fix repair operation."""
    archive_path: Path
    report: autofix.AutofixReport
    feature_count: int
    shapefile_count: int
    residual_violations: list[tuple[int, float]]
    neighbour_report: autofix.NeighbourReport | None = None
    sibling_report: autofix.SiblingReport | None = None
    neighbour_violations: list[tuple[int, float]] = None
    sibling_violations: list[tuple[int, int, float]] = None
    building_numbers: dict[int, int] = field(default_factory=dict)

    def __post_init__(self):
        if self.neighbour_violations is None:
            object.__setattr__(self, "neighbour_violations", [])
        if self.sibling_violations is None:
            object.__setattr__(self, "sibling_violations", [])


@dataclass(frozen=True)
class LoadedDrawing:
    """Parcel in working and native CRS."""
    working: gpd.GeoDataFrame  # SOURCE_CRS (metres)
    native: gpd.GeoDataFrame   # TARGET_CRS (EPSG:3857)


@dataclass(frozen=True)
class ConversionResult:
    archive_path: Path
    feature_count: int
    shapefile_count: int


class ConversionError(RuntimeError):
    """An expected, user-actionable CAD conversion failure."""


class AuthorizationCheckError(RuntimeError):
    """Transient database failure during user authorization check."""


# User authorization cache & per-user flow locks
_AUTH_CACHE: dict[int, tuple[bool, float]] = {}
# Approving or revoking a user updates this cache directly, so a long lifetime
# only delays changes made to the database by hand. It saves a database round
# trip, and waking an idle Neon database, on most messages.
_AUTH_CACHE_TRUE_TTL_SECONDS = 600.0
_AUTH_CACHE_FALSE_TTL_SECONDS = 5.0
_USER_FLOW_LOCKS: dict[int, asyncio.Lock] = {}


def _get_user_lock(user_id: int) -> asyncio.Lock:
    """Return a per-user asyncio lock for serializing /fix state transitions."""
    lock = _USER_FLOW_LOCKS.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _USER_FLOW_LOCKS[user_id] = lock
    return lock


def _is_authorized(user_id: int, bypass_cache: bool = False) -> bool:
    """Check if a user is authorized to use the bot (with short TTL cache)."""
    if user_id == MAIN_ADMIN_ID:
        return True

    now = time.monotonic()
    cached = _AUTH_CACHE.get(user_id)
    if cached is not None:
        allowed, expires_at = cached
        if now < expires_at and (allowed or not bypass_cache):
            return allowed

    if db_manager is None:
        LOGGER.error("Database manager not initialized")
        raise AuthorizationCheckError("Database manager not initialized")

    try:
        allowed = db_manager.is_authorized(user_id)
    except Exception as exc:
        LOGGER.error("Database error checking authorization for user %s: %s", user_id, exc)
        raise AuthorizationCheckError(
            "Temporary database error while checking authorization."
        ) from exc

    ttl = _AUTH_CACHE_TRUE_TTL_SECONDS if allowed else _AUTH_CACHE_FALSE_TTL_SECONDS
    _AUTH_CACHE[user_id] = (allowed, now + ttl)
    return allowed


async def _check_authorized(user_id: int, *, bypass_cache: bool = False) -> bool:
    """Non-blocking authorization check for async Telegram handlers."""
    if user_id == MAIN_ADMIN_ID:
        return True

    now = time.monotonic()
    cached = _AUTH_CACHE.get(user_id)
    if cached is not None:
        allowed, expires_at = cached
        if now < expires_at and (allowed or not bypass_cache):
            return allowed
    return await asyncio.to_thread(_is_authorized, user_id, bypass_cache)


def _add_authorized_user(user_id: int, first_name: str = None, last_name: str = None, username: str = None) -> None:
    """Add a user to the authorized list and store their info."""
    if db_manager is None:
        LOGGER.error("Database manager not initialized")
        return

    full_name = f"{first_name or ''} {last_name or ''}".strip()
    db_manager.add_authorized_user(
        user_id=user_id,
        first_name=first_name or "Unknown",
        last_name=last_name,
        username=username,
        full_name=full_name,
        authorized_by=MAIN_ADMIN_ID
    )
    _AUTH_CACHE[user_id] = (True, time.monotonic() + _AUTH_CACHE_TRUE_TTL_SECONDS)
    LOGGER.info(f"User {user_id} has been authorized")


def _remove_authorized_user(user_id: int) -> None:
    """Remove a user from the authorized list."""
    if db_manager is None:
        LOGGER.error("Database manager not initialized")
        return

    if user_id != MAIN_ADMIN_ID:
        db_manager.remove_authorized_user(user_id)
        _AUTH_CACHE[user_id] = (False, time.monotonic() + _AUTH_CACHE_FALSE_TTL_SECONDS)
        LOGGER.info(f"User {user_id} has been deauthorized")


async def _request_authorization(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Request authorization from the main admin for a new user."""
    user = update.effective_user
    if user is None:
        return

    if db_manager is None:
        LOGGER.error("Database manager not initialized")
        if update.effective_message:
            await update.effective_message.reply_text(
                "Bot is not properly configured. Please contact the administrator."
            )
        return

    user_id = user.id
    username = user.username or ""
    first_name = user.first_name or "Unknown"
    last_name = user.last_name or ""
    full_name = user.full_name or "Unknown"

    # Check if already pending
    if await asyncio.to_thread(db_manager.is_pending, user_id):
        if update.effective_message:
            await update.effective_message.reply_text(
                "Your access request is pending approval. Please wait."
            )
        return

    # Mark as pending
    await asyncio.to_thread(
        db_manager.add_pending_request,
        user_id=user_id,
        first_name=first_name,
        last_name=last_name,
        username=username,
        full_name=full_name,
    )

    # Send approval request to main admin
    keyboard = [
        [
            InlineKeyboardButton("✅ Allow", callback_data=f"approve_{user_id}"),
            InlineKeyboardButton("❌ Deny", callback_data=f"deny_{user_id}"),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    username_text = f"@{username}" if username else "No username"
    last_name_text = f" {last_name}" if last_name else ""
    
    try:
        await context.bot.send_message(
            chat_id=MAIN_ADMIN_ID,
            text=(
                f"🔔 New user access request:\n\n"
                f"👤 Name: {first_name}{last_name_text}\n"
                f"🆔 User ID: {user_id}\n"
                f"📝 Username: {username_text}\n\n"
                f"Do you want to allow this user?"
            ),
            reply_markup=reply_markup,
        )
        if update.effective_message:
            await update.effective_message.reply_text(
                "You don't have access to this bot yet. "
                "An authorization request has been sent to the admin. "
                "Please wait for approval."
            )
        LOGGER.info(f"Authorization request sent for user {user_id} ({username})")
    except TelegramError as exc:
        LOGGER.error(f"Could not send authorization request to admin: {exc}")
        if update.effective_message:
            await update.effective_message.reply_text(
                "Access denied. Could not contact the administrator."
            )




async def handle_approval_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle approval/denial callback from admin."""
    query = update.callback_query
    if query is None or query.from_user.id != MAIN_ADMIN_ID:
        if query:
            await query.answer("You are not authorized to perform this action.")
        return

    if db_manager is None:
        await query.answer("Database not initialized")
        return

    await query.answer()

    data = query.data
    if data.startswith("approve_"):
        user_id = int(data.split("_")[1])
        user_info = await asyncio.to_thread(db_manager.get_pending_request, user_id)

        if user_info:
            first_name = user_info.get("first_name", "Unknown")
            last_name = user_info.get("last_name", "")
            username = user_info.get("username", "")

            await asyncio.to_thread(_add_authorized_user, user_id, first_name, last_name, username)
            await asyncio.to_thread(db_manager.remove_pending_request, user_id)

            username_display = f"@{username}" if username else "No username"
            last_name_text = f" {last_name}" if last_name else ""

            await query.edit_message_text(
                f"✅ User {first_name}{last_name_text} ({username_display}, ID: {user_id}) has been approved and can now use the bot."
            )

            # Notify the user
            try:
                await context.bot.send_message(
                    chat_id=user_id,
                    text="✅ Your access has been approved! You can now use the bot. Send /start to begin.",
                )
            except TelegramError:
                LOGGER.warning(f"Could not notify user {user_id} of approval")

    elif data.startswith("deny_"):
        user_id = int(data.split("_")[1])
        user_info = await asyncio.to_thread(db_manager.get_pending_request, user_id)

        if user_info:
            first_name = user_info.get("first_name", "Unknown")
            last_name = user_info.get("last_name", "")
            username = user_info.get("username", "")

            await asyncio.to_thread(db_manager.remove_pending_request, user_id)

            username_display = f"@{username}" if username else "No username"
            last_name_text = f" {last_name}" if last_name else ""

            await query.edit_message_text(
                f"❌ User {first_name}{last_name_text} ({username_display}, ID: {user_id}) has been denied access."
            )

            # Notify the user
            try:
                await context.bot.send_message(
                    chat_id=user_id,
                    text="❌ Your access request has been denied by the administrator.",
                )
            except TelegramError:
                LOGGER.warning(f"Could not notify user {user_id} of denial")

    elif data.startswith("revoke_"):
        user_id = int(data.split("_")[1])
        await asyncio.to_thread(_remove_authorized_user, user_id)

        await query.edit_message_text(
            f"🚫 User ID {user_id}'s access has been revoked."
        )

        # Notify the user
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text="🚫 Your access to this bot has been revoked by the administrator.",
            )
        except TelegramError:
            LOGGER.warning(f"Could not notify user {user_id} of revocation")


async def list_users_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command to list all authorized users."""
    user = update.effective_user
    if user is None or user.id != MAIN_ADMIN_ID:
        return

    if db_manager is None:
        if update.effective_message:
            await update.effective_message.reply_text("Database not initialized")
        return

    if update.effective_message:
        # Get all users from database
        all_users = await asyncio.to_thread(db_manager.get_all_authorized_users)

        if not all_users:
            await update.effective_message.reply_text("No authorized users found.")
            return

        users_list = []
        for user_data in all_users:
            user_id = user_data["user_id"]
            first_name = user_data.get("first_name", "Unknown")
            last_name = user_data.get("last_name", "")
            username = user_data.get("username", "")
            is_admin = user_data.get("is_admin", False)

            last_name_text = f" {last_name}" if last_name else ""
            username_text = f" (@{username})" if username else ""
            admin_badge = " 👑" if is_admin else ""

            users_list.append(
                f"• {first_name}{last_name_text}{username_text}{admin_badge}\n  ID: {user_id}"
            )

        users_text = "\n\n".join(users_list)
        await update.effective_message.reply_text(
            f"👥 Authorized Users ({len(all_users)}):\n\n{users_text}",
            read_timeout=15.0,
            write_timeout=15.0,
        )


async def revoke_access_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command to revoke user access. Usage: /revoke <user_id>"""
    user = update.effective_user
    if user is None or user.id != MAIN_ADMIN_ID:
        return

    if db_manager is None:
        if update.effective_message:
            await update.effective_message.reply_text("Database not initialized")
        return

    if not context.args or len(context.args) != 1:
        if update.effective_message:
            await update.effective_message.reply_text(
                "Usage: /revoke <user_id>\n\nExample: /revoke 123456789"
            )
        return

    try:
        target_user_id = int(context.args[0])
    except ValueError:
        if update.effective_message:
            await update.effective_message.reply_text("Invalid user ID. Please provide a numeric user ID.")
        return

    if target_user_id == MAIN_ADMIN_ID:
        if update.effective_message:
            await update.effective_message.reply_text("You cannot revoke your own access.")
        return

    if not await asyncio.to_thread(db_manager.is_authorized, target_user_id):
        if update.effective_message:
            await update.effective_message.reply_text(f"User ID {target_user_id} is not authorized.")
        return

    await asyncio.to_thread(_remove_authorized_user, target_user_id)

    if update.effective_message:
        await update.effective_message.reply_text(
            f"🚫 User ID {target_user_id}'s access has been revoked."
        )

    # Notify the user
    try:
        await context.bot.send_message(
            chat_id=target_user_id,
            text="🚫 Your access to this bot has been revoked by the administrator.",
        )
    except TelegramError:
        LOGGER.warning(f"Could not notify user {target_user_id} of revocation")


def _safe_stem(filename: str) -> str:
    """Create a filesystem-safe, non-empty name from a Telegram filename."""
    stem = Path(filename).stem
    safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("._-")
    return safe_stem[:80] or "cad_file"


def _serialise_attribute(value: Any) -> Any:
    """Convert nested CAD attributes to values supported by DBF fields."""
    if isinstance(value, (dict, list, tuple, set)):
        return json.dumps(value, ensure_ascii=False, default=str)
    if value is None:
        return None
    if isinstance(value, BaseGeometry):
        return value.wkt
    return value


def _shapefile_field_name(name: str, used_names: set[str]) -> str:
    """Return a unique DBF-compatible field name (max 10 ASCII characters)."""
    candidate = re.sub(r"[^A-Za-z0-9_]+", "_", str(name)).strip("_").upper()
    candidate = candidate[:10] or "FIELD"
    base_name = candidate
    suffix = 1
    while candidate in used_names:
        suffix_text = str(suffix)
        candidate = f"{base_name[:10 - len(suffix_text)]}{suffix_text}"
        suffix += 1
    used_names.add(candidate)
    return candidate


def _prepare_for_shapefile(frame: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Normalise attributes without discarding vector features."""
    prepared = frame.copy()
    used_names: set[str] = set()
    column_mapping: dict[str, str] = {}

    for column in prepared.columns:
        if column == prepared.geometry.name:
            continue
        new_name = _shapefile_field_name(column, used_names)
        column_mapping[column] = new_name
        if prepared[column].dtype == "object":
            prepared[column] = prepared[column].map(_serialise_attribute)

    prepared = prepared.rename(columns=column_mapping)
    return prepared


def _null_columns_as_text(frame: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Keep empty DXF columns as text, as they were before pyogrio.

    pyogrio reads an all-empty integer column such as PaperSpace as float NaN,
    which would turn the exported DBF field from text into a number and change
    the file layout users already import.
    """
    empty = [
        column
        for column in frame.columns
        if column != frame.geometry.name
        and frame[column].dtype != object
        and frame[column].isna().all()
    ]
    if not empty:
        return frame
    result = frame.copy()
    for column in empty:
        result[column] = pd.Series([None] * len(result), index=result.index, dtype=object)
    return result


def _read_dxf(dxf_path: Path) -> gpd.GeoDataFrame:
    """Read every available DXF layer through GDAL."""
    try:
        layers = [str(name) for name, _ in pyogrio.list_layers(dxf_path)]
    except (*GDAL_ERRORS, ValueError, OSError) as exc:
        raise ConversionError(
            "The DXF file could not be opened by GDAL. "
            "Confirm that it is a valid vector DXF file."
        ) from exc

    if not layers:
        layers = [None]

    frames: list[gpd.GeoDataFrame] = []
    for layer in layers:
        try:
            read_options: dict[str, Any] = {"driver": "DXF", "engine": IO_ENGINE}
            if layer is not None:
                read_options["layer"] = layer
            layer_frame = gpd.read_file(dxf_path, **read_options)
        except (*GDAL_ERRORS, ValueError, OSError) as exc:
            layer_label = f" layer {layer!r}" if layer is not None else ""
            raise ConversionError(
                f"GDAL could not read DXF{layer_label}."
            ) from exc
        if not layer_frame.empty:
            frames.append(_null_columns_as_text(layer_frame))

    if not frames:
        raise ConversionError("The CAD file contains no vector features to reproject.")

    if len(frames) == 1:
        combined = frames[0].copy()
    else:
        combined = gpd.GeoDataFrame(
            pd.concat(frames, ignore_index=True),
            geometry=frames[0].geometry.name,
            crs=frames[0].crs,
        )
    # The requested local CRS is authoritative even when the CAD file carries
    # no CRS or carries an incorrect one.
    combined = combined.set_crs(SOURCE_CRS, allow_override=True)
    return combined


def _convert_dwg_to_dxf(dwg_path: Path, dxf_path: Path) -> None:
    dwg2dxf = shutil.which("dwg2dxf")
    if dwg2dxf is None:
        raise ConversionError(
            "DWG conversion is unavailable because the dwg2dxf utility is not "
            "installed in the runtime image."
        )

    try:
        completed = subprocess.run(
            [dwg2dxf, str(dwg_path), "-o", str(dxf_path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=DWG_CONVERSION_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise ConversionError(
            "DWG conversion timed out. Try a smaller or simpler DWG file."
        ) from exc
    except OSError as exc:
        raise ConversionError("The DWG converter could not be started.") from exc

    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        detail = detail[-500:] if detail else "No converter details were returned."
        raise ConversionError(f"DWG conversion failed: {detail}")
    if not dxf_path.is_file() or dxf_path.stat().st_size == 0:
        raise ConversionError("DWG conversion completed without producing a DXF file.")


def _line_to_polygons(geometry: BaseGeometry) -> list[BaseGeometry] | None:
    """Polygonize closed linework. Returns None if line is not closed."""
    # Check if the line is closed (start and end points are the same)
    if hasattr(geometry, 'is_closed') and not geometry.is_closed:
        return None

    # For MultiLineString, check if any component can form polygons
    polygons = list(polygonize(geometry))
    if polygons:
        return polygons

    # If no polygons could be formed, it's an open line - keep it as is
    return None


def _convert_lines_to_polygons(frame: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Convert only CLOSED LineString/MultiLineString features to polygon geometry."""
    if frame.empty:
        return frame

    geometry_name = frame.geometry.name
    geom_types = frame.geometry.geom_type
    line_mask = geom_types.isin({"LineString", "MultiLineString"})
    if not line_mask.any():
        return frame

    # Open lines can never become polygons. Finding them in one vectorised call
    # skips the per-line Python work, which on a survey sheet is most lines.
    geometries = frame.geometry.values
    closed_lines = np.flatnonzero(line_mask.to_numpy() & shapely.is_closed(geometries))

    replacements: dict[int, list[BaseGeometry]] = {}
    for pos in closed_lines.tolist():
        polygons = _line_to_polygons(geometries[pos])
        if polygons:
            replacements[pos] = polygons
    if not replacements:
        return frame

    source_positions: list[int] = []
    new_geometries: list[BaseGeometry] = []
    for pos, geometry in enumerate(geometries):
        polygons = replacements.get(pos)
        if polygons is None:
            source_positions.append(pos)
            new_geometries.append(geometry)
        else:
            source_positions.extend([pos] * len(polygons))
            new_geometries.extend(polygons)

    converted = frame.iloc[source_positions].reset_index(drop=True).copy()
    converted[geometry_name] = gpd.GeoSeries(
        new_geometries, index=converted.index, crs=frame.crs
    )
    return converted.set_geometry(geometry_name)


def _polygonal_parts(geometry: BaseGeometry | None) -> list[Polygon]:
    """Flatten any geometry into its constituent polygons, dropping the rest."""
    if geometry is None or geometry.is_empty:
        return []
    if isinstance(geometry, Polygon):
        return [geometry]
    if isinstance(geometry, (MultiPolygon, GeometryCollection)):
        parts: list[Polygon] = []
        for part in geometry.geoms:
            parts.extend(_polygonal_parts(part))
        return parts
    return []


def _repair_polygon(geometry: BaseGeometry) -> BaseGeometry | None:
    """Return a valid polygon keeping every part, or None if nothing is left."""
    if geometry is None or geometry.is_empty:
        return geometry
    if geometry.geom_type not in POLYGON_GEOMETRY_TYPES or geometry.is_valid:
        return geometry

    parts = [part for part in _polygonal_parts(make_valid(geometry)) if not part.is_empty]
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    return MultiPolygon(parts)


def _repair_polygons(frame: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Make CAD polygons OGC-valid without losing any of their parts.

    GDAL's DXF reader turns a HATCH entity's boundary loops into a single
    polygon: the first loop becomes the shell and every later loop a hole, even
    when a loop lies outside the shell and is really a separate part. The
    result is invalid, and its area is the shell minus those stray loops, so a
    two-loop hatch reads 26.28 m² where the drawing holds 85.56 m².

    make_valid reinterprets the rings and keeps every part, so the hatch
    becomes a two-part MultiPolygon of the right area while a loop genuinely
    inside another stays a hole. autofix's buffer(0) repair is not used here
    because it resolves the same ring conflict by deleting the stray parts.
    """
    if frame.empty:
        return frame

    geometry_name = frame.geometry.name
    polygon_mask = frame.geometry.geom_type.isin(POLYGON_GEOMETRY_TYPES)
    if not polygon_mask.any():
        return frame

    invalid_mask = polygon_mask & ~frame.geometry.is_valid
    invalid_count = int(invalid_mask.sum())
    if not invalid_count:
        return frame

    kept_positions: list[int] = []
    repaired: list[BaseGeometry] = []
    dropped = 0
    for position, geometry in enumerate(frame.geometry):
        if not bool(invalid_mask.iloc[position]):
            kept_positions.append(position)
            repaired.append(geometry)
            continue
        fixed = _repair_polygon(geometry)
        if fixed is None:
            dropped += 1
            continue
        kept_positions.append(position)
        repaired.append(fixed)

    LOGGER.info(
        "Repaired %d invalid polygon(s)%s",
        invalid_count - dropped,
        f", dropped {dropped} with no polygonal area" if dropped else "",
    )

    result = frame.iloc[kept_positions].reset_index(drop=True).copy()
    result[geometry_name] = gpd.GeoSeries(repaired, index=result.index, crs=frame.crs)
    return result.set_geometry(geometry_name)


def _as_multipolygons(frame: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Promote every Polygon to a one-part MultiPolygon.

    One Shapefile holds one geometry type, so a drawing that mixes single and
    multi-part polygons would otherwise be split across two files. The
    Shapefile polygon type stores both forms identically, so promoting keeps
    multi-part features whole and still writes one file.
    """
    geometry_name = frame.geometry.name
    promoted = [
        geometry
        if geometry.geom_type == "MultiPolygon"
        else MultiPolygon([geometry])
        for geometry in frame.geometry
    ]
    result = frame.copy()
    result[geometry_name] = gpd.GeoSeries(promoted, index=result.index, crs=frame.crs)
    return result.set_geometry(geometry_name)


def _uniform_dimensions(frame: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Flatten to 2D when only some geometries carry elevation.

    A Shapefile layer is either 2D or 3D. Given a mix, pyogrio writes 3D and
    fills the missing heights with GDAL's no-data value (about -9e30), which
    readers show as real elevations. Flattening matches what the bot exported
    before it used pyogrio. A layer that is entirely 3D keeps its heights.
    """
    has_z = frame.geometry.has_z
    if not has_z.any() or has_z.all():
        return frame
    from shapely import force_2d

    flattened = frame.copy()
    geometry_name = frame.geometry.name
    flattened[geometry_name] = gpd.GeoSeries(
        force_2d(frame.geometry.values), index=frame.index, crs=frame.crs
    )
    return flattened.set_geometry(geometry_name)


def _write_shapefiles(
    frame: gpd.GeoDataFrame, output_dir: Path, output_stem: str
) -> int:
    """Write homogeneous Shapefiles, preserving CAD features of each type."""
    geometries = frame.geometry
    valid_geometry_mask = geometries.notna() & ~geometries.is_empty
    frame = frame.loc[valid_geometry_mask].copy()
    if frame.empty:
        raise ConversionError("The CAD file contains no non-empty vector geometries.")

    geometry_types = set(frame.geometry.geom_type.dropna().unique())
    unsupported_types = geometry_types - SUPPORTED_GEOMETRY_TYPES
    if unsupported_types:
        unsupported = ", ".join(sorted(unsupported_types))
        raise ConversionError(
            f"The CAD file contains unsupported geometry types: {unsupported}. "
            "Only point, line, and polygon geometries can be exported to Shapefile."
        )

    # Single and multi-part polygons share one Shapefile, because the format
    # stores them identically and splitting them would scatter one drawing's
    # polygons across two files. Points and lines still get their own file
    # each, since a Shapefile cannot mix those with polygons.
    groups: list[tuple[str, gpd.GeoDataFrame]] = []
    polygon_rows = frame.loc[frame.geometry.geom_type.isin(POLYGON_GEOMETRY_TYPES)]
    if not polygon_rows.empty:
        groups.append(("polygon", _as_multipolygons(polygon_rows)))
    for geometry_type in sorted(geometry_types - POLYGON_GEOMETRY_TYPES):
        groups.append(
            (
                geometry_type.lower(),
                frame.loc[frame.geometry.geom_type == geometry_type],
            )
        )

    shapefile_count = 0
    for group_label, group_frame in groups:
        stem = output_stem if len(groups) == 1 else f"{output_stem}_{group_label}"
        type_frame = _prepare_for_shapefile(_uniform_dimensions(group_frame.copy()))
        destination = output_dir / f"{stem}.shp"
        try:
            type_frame.to_file(
                destination,
                driver="ESRI Shapefile",
                engine=IO_ENGINE,
                index=False,
                encoding="UTF-8",
            )
        except (*GDAL_ERRORS, ValueError, OSError) as exc:
            raise ConversionError(
                f"Could not write the {group_label} Shapefile."
            ) from exc
        required_components = {".shp", ".shx", ".dbf", ".prj"}
        existing_components = {
            path.suffix.lower()
            for path in output_dir.glob(f"{destination.stem}.*")
        }
        missing_components = required_components - existing_components
        if missing_components:
            missing = ", ".join(sorted(missing_components))
            raise ConversionError(
                f"The {group_label} Shapefile is missing required component(s): {missing}."
            )
        shapefile_count += 1

    return shapefile_count


def _polygon_to_linestring(geometry: BaseGeometry) -> BaseGeometry:
    """Convert polygon geometry to polylines, one per ring.

    Every part of a multi-part polygon and every hole contributes a ring, so a
    multi-part feature and a plot with a courtyard both reach the DXF intact.
    Non-polygon geometry is returned unchanged.
    """
    from shapely.geometry import LineString, MultiLineString

    parts = _polygonal_parts(geometry)
    if not parts:
        return geometry

    rings: list[BaseGeometry] = []
    for polygon in parts:
        rings.append(LineString(polygon.exterior.coords))
        rings.extend(LineString(interior.coords) for interior in polygon.interiors)

    if len(rings) == 1:
        return rings[0]
    return MultiLineString(rings)


def _restore_local_crs(frame: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Give a Shapefile in the local CRS back the datum shift its .prj lost.

    The .prj format has no place for towgs84, so a file saved in SOURCE_CRS
    comes back with the same projection but no shift to WGS 84. Treated as a
    different CRS, it lands about 63 m away from where it belongs. The
    coordinates themselves are right; only the label needs restoring.

    A CRS that carries its own explicit shift is left alone.
    """
    if frame.crs is None or frame.crs.is_bound:
        return frame

    local = CRS.from_user_input(SOURCE_CRS)
    found, expected = frame.crs.to_dict(), local.to_dict()
    if found.get("proj") != expected["proj"] or found.get("units") != expected["units"]:
        return frame

    def ellipsoid(crs: CRS) -> tuple[float, float]:
        return crs.ellipsoid.semi_major_metre, crs.ellipsoid.inverse_flattening

    # Compared as numbers, since other software may round or rename things.
    same_projection = all(
        math.isclose(found.get(key, default), expected[key], rel_tol=0, abs_tol=tolerance)
        for key, default, tolerance in (
            ("lat_0", 0.0, 1e-9),
            ("lon_0", 0.0, 1e-9),
            ("k", 1.0, 1e-9),
            ("x_0", 0.0, 1e-3),
            ("y_0", 0.0, 1e-3),
        )
    )
    same_ellipsoid = all(
        math.isclose(a, b, rel_tol=0, abs_tol=1e-3)
        for a, b in zip(ellipsoid(frame.crs), ellipsoid(local))
    )
    if not (same_projection and same_ellipsoid):
        return frame

    LOGGER.info("Restored the datum shift missing from a local CRS .prj file")
    return frame.set_crs(SOURCE_CRS, allow_override=True)


def _read_shapefile_from_zip(zip_path: Path, work_dir: Path) -> gpd.GeoDataFrame:
    """Extract and read Shapefile(s) from a ZIP archive."""
    import zipfile
    
    extract_dir = work_dir / "extracted"
    extract_dir.mkdir()
    
    try:
        with zipfile.ZipFile(zip_path, 'r') as zip_ref:
            zip_ref.extractall(extract_dir)
    except zipfile.BadZipFile as exc:
        raise ConversionError("The uploaded file is not a valid ZIP archive.") from exc
    
    # Find .shp files in the extracted directory
    shp_files = list(extract_dir.glob("**/*.shp"))
    
    if not shp_files:
        raise ConversionError("No Shapefile (.shp) found in the ZIP archive.")
    
    # Validate that required shapefile components exist
    valid_shp_files = []
    for shp_file in shp_files:
        shx_file = shp_file.with_suffix('.shx')
        dbf_file = shp_file.with_suffix('.dbf')
        
        if not shx_file.exists():
            LOGGER.warning(f"Skipping {shp_file.name}: missing .shx file")
            continue
        if not dbf_file.exists():
            LOGGER.warning(f"Skipping {shp_file.name}: missing .dbf file")
            continue
        
        valid_shp_files.append(shp_file)
    
    if not valid_shp_files:
        raise ConversionError(
            "No valid Shapefiles found. Each shapefile must have .shp, .shx, and .dbf components."
        )
    
    # Read all valid shapefiles and combine them
    frames: list[gpd.GeoDataFrame] = []
    for shp_file in valid_shp_files:
        try:
            frame = _restore_local_crs(gpd.read_file(shp_file, engine=IO_ENGINE))
            if not frame.empty:
                frames.append(frame)
        except Exception as exc:
            LOGGER.warning(f"Could not read {shp_file.name}: {exc}")
            continue
    
    if not frames:
        raise ConversionError("Could not read any valid Shapefiles from the ZIP archive.")
    
    # Combine all frames
    combined = gpd.GeoDataFrame(
        pd.concat(frames, ignore_index=True),
        geometry=frames[0].geometry.name,
        crs=frames[0].crs,
    )
    
    return combined


def convert_zip_to_dxf(zip_path: Path, work_dir: Path) -> Path:
    """Convert ZIP containing Shapefiles to DXF with polylines in SOURCE_CRS."""
    # Read shapefiles from ZIP
    frame = _read_shapefile_from_zip(zip_path, work_dir)
    
    # Ensure we have a valid CRS (assume EPSG:3857 if not specified)
    if frame.crs is None:
        frame = frame.set_crs(TARGET_CRS)
    
    # Filter to keep only geometries that exist
    valid_geometry_mask = frame.geometry.notna() & ~frame.geometry.is_empty
    frame = frame.loc[valid_geometry_mask].copy()
    
    if frame.empty:
        raise ConversionError("The Shapefile contains no valid geometries.")

    # Keep multi-part polygons whole and recover parts that an invalid ring
    # arrangement would otherwise hide.
    frame = _repair_polygons(frame)

    # Apply autofix geometry repair in current CRS before reprojection
    # DISABLED: Auto-correction only applies to /fix command
    # Regular conversions only filter geometry types
    LOGGER.info("Skipping autofix - regular conversion mode")
    
    # Convert polygons to linestrings
    geometry_name = frame.geometry.name
    frame[geometry_name] = frame[geometry_name].apply(_polygon_to_linestring)
    
    # Reproject from EPSG:3857 to SOURCE_CRS
    reprojected = frame.to_crs(SOURCE_CRS)
    
    # Apply finishing pass in source CRS
    # DISABLED: Auto-correction only applies to /fix command
    LOGGER.info("Skipping finishing pass - regular conversion mode")
    
    # Write to intermediate shapefile (linestrings)
    intermediate_dir = work_dir / "intermediate"
    intermediate_dir.mkdir()
    intermediate_shp = intermediate_dir / "lines.shp"
    
    # Drop all attribute columns - we only need geometry for DXF conversion
    # This avoids all encoding, datetime, and field name issues
    geometry_name = reprojected.geometry.name
    reprojected_geometry_only = gpd.GeoDataFrame(
        geometry=reprojected.geometry,
        crs=reprojected.crs
    )
    LOGGER.info("Dropped all attribute columns - keeping only geometry for DXF export")
    
    try:
        reprojected_geometry_only.to_file(
            intermediate_shp,
            driver="ESRI Shapefile",
            engine=IO_ENGINE,
        )
    except (*GDAL_ERRORS, ValueError, OSError) as exc:
        error_detail = str(exc)
        LOGGER.error(f"Failed to write intermediate shapefile: {error_detail}")
        raise ConversionError(
            f"Could not write intermediate Shapefile. Error: {error_detail[:200]}"
        ) from exc
    
    # Use ogr2ogr to convert Shapefile to DXF (more reliable than direct write)
    output_stem = _safe_stem(zip_path.name)
    dxf_path = work_dir / f"{output_stem}_converted.dxf"
    
    ogr2ogr = shutil.which("ogr2ogr")
    if ogr2ogr is None:
        raise ConversionError(
            "DXF conversion is unavailable because ogr2ogr utility is not installed."
        )
    
    try:
        completed = subprocess.run(
            [ogr2ogr, "-f", "DXF", str(dxf_path), str(intermediate_shp)],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired as exc:
        raise ConversionError("DXF conversion timed out.") from exc
    except OSError as exc:
        raise ConversionError("The ogr2ogr converter could not be started.") from exc
    
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        detail = detail[-500:] if detail else "No converter details were returned."
        raise ConversionError(f"DXF conversion failed: {detail}")
    
    if not dxf_path.is_file() or dxf_path.stat().st_size == 0:
        raise ConversionError("DXF file was not created successfully.")
    
    return dxf_path


def convert_and_package(input_path: Path, work_dir: Path) -> ConversionResult:
    """Convert one downloaded CAD file and return its temporary ZIP archive."""
    input_suffix = input_path.suffix.lower()
    if input_suffix not in SUPPORTED_EXTENSIONS:
        raise ConversionError("Only .dxf and .dwg files are supported.")

    dxf_path = input_path
    if input_suffix == ".dwg":
        dxf_path = work_dir / f"{_safe_stem(input_path.name)}_converted.dxf"
        _convert_dwg_to_dxf(input_path, dxf_path)

    frame = _read_dxf(dxf_path)
    # Drop points/text anchors before line polygonization to avoid scanning them
    candidate_mask = frame.geometry.geom_type.isin(
        {"Polygon", "MultiPolygon", "LineString", "MultiLineString"}
    )
    frame = frame.loc[candidate_mask]
    if not frame.empty:
        frame = _convert_lines_to_polygons(frame)
        # A HATCH with several boundary loops arrives as one invalid polygon;
        # repair it before filtering so none of its parts are lost.
        frame = _repair_polygons(frame)

    # Filter to keep only polygons - remove points, lines, and text
    polygon_mask = frame.geometry.geom_type.isin({"Polygon", "MultiPolygon"})
    frame = frame.loc[polygon_mask].copy()
    
    if frame.empty:
        raise ConversionError(
            "No polygons found in the CAD file. "
            "The file may only contain points, lines, or text. "
            "Only closed polylines that form polygons are exported."
        )
    
    # Reproject to target CRS first
    reprojected = frame.to_crs(TARGET_CRS)
    
    # DISABLED: Auto-correction only applies to /fix command
    # Regular conversions only filter out non-polygon geometry
    LOGGER.info("Skipping autofix - regular conversion mode (polygons only)")
    
    shapefile_dir = work_dir / "shapefiles"
    shapefile_dir.mkdir()
    output_stem = _safe_stem(input_path.name)
    shapefile_count = _write_shapefiles(reprojected, shapefile_dir, output_stem)

    archive_path = work_dir / f"{output_stem}.zip"
    with ZipFile(
        archive_path, "w", compression=ZIP_DEFLATED, compresslevel=ZIP_COMPRESS_LEVEL
    ) as archive:
        for component in sorted(shapefile_dir.iterdir()):
            if component.is_file():
                archive.write(component, arcname=component.name)

    return ConversionResult(
        archive_path=archive_path,
        feature_count=len(reprojected),
        shapefile_count=shapefile_count,
    )


def _is_retryable_telegram_error(exc: BaseException) -> bool:
    """Return True for transient Telegram network/timeout/rate-limit errors."""
    if isinstance(exc, BadRequest):
        return False
    if isinstance(exc, (TimedOut, NetworkError, RetryAfter, asyncio.TimeoutError)):
        return True
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "504",
            "502",
            "503",
            "gateway",
            "timed out",
            "timeout",
            "could not deliver",
            "connection",
            "reset by peer",
        )
    )


def _retry_delay(exc: BaseException, attempt: int, base_delay: float = 2.0) -> float:
    """Compute backoff delay, honoring Telegram RetryAfter when provided."""
    if isinstance(exc, RetryAfter):
        retry_after = exc.retry_after
        seconds = (
            retry_after.total_seconds()
            if hasattr(retry_after, "total_seconds")
            else float(retry_after)
        )
        return max(seconds + 0.5, 1.0)
    return base_delay * (2 ** attempt)


async def _download_telegram_document(
    bot: Any,
    file_id: str,
    dest_path: Path,
    status_message: Any | None = None,
) -> None:
    """Fetch file metadata and download from Telegram with proper timeout/retry handling."""
    get_file_timeouts = (45.0, 90.0, 120.0)
    telegram_file = None
    max_attempts = len(get_file_timeouts)

    for attempt, read_timeout in enumerate(get_file_timeouts):
        try:
            telegram_file = await bot.get_file(
                file_id,
                read_timeout=read_timeout,
                write_timeout=read_timeout,
                connect_timeout=30.0,
            )
            break
        except BadRequest as exc:
            if "too big" in str(exc).lower():
                raise ConversionError(
                    "Telegram limits bot file downloads to 20 MB. "
                    "Please compress or split the file and try again."
                ) from exc
            raise
        except (TelegramError, asyncio.TimeoutError) as exc:
            if attempt < max_attempts - 1 and _is_retryable_telegram_error(exc):
                delay = _retry_delay(exc, attempt, base_delay=2.0)
                LOGGER.warning(
                    "get_file transient failure (attempt %d/%d): %s; retrying in %.1fs",
                    attempt + 1,
                    max_attempts,
                    exc,
                    delay,
                )
                if status_message is not None:
                    await _edit_status(
                        status_message,
                        f"⚠️ Telegram connection slow, retrying download... ({attempt + 2}/{max_attempts})",
                    )
                await asyncio.sleep(delay)
                continue
            LOGGER.error(
                "Failed to get file from Telegram on attempt %d/%d: %s",
                attempt + 1,
                max_attempts,
                exc,
            )
            raise

    if telegram_file is None:
        raise TelegramError("Could not get file metadata from Telegram.")

    for attempt in range(max_attempts):
        try:
            await telegram_file.download_to_drive(
                custom_path=dest_path,
                read_timeout=180.0,
                write_timeout=180.0,
                connect_timeout=30.0,
            )
            return
        except (TelegramError, asyncio.TimeoutError) as exc:
            if attempt < max_attempts - 1 and _is_retryable_telegram_error(exc):
                delay = _retry_delay(exc, attempt, base_delay=2.0)
                LOGGER.warning(
                    "download_to_drive transient failure (attempt %d/%d): %s; retrying in %.1fs",
                    attempt + 1,
                    max_attempts,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)
                continue
            raise


async def _send_document_with_retry(
    send_fn: Any,
    file_path: Path,
    status_message: Any | None = None,
    max_attempts: int = 3,
    **kwargs: Any,
) -> None:
    """Upload a document to Telegram, rewinding stream and retrying transient failures."""
    with file_path.open("rb") as stream:
        for attempt in range(max_attempts):
            try:
                stream.seek(0)
                await send_fn(
                    document=stream,
                    read_timeout=180.0,
                    write_timeout=180.0,
                    connect_timeout=60.0,
                    **kwargs,
                )
                return
            except (TelegramError, asyncio.TimeoutError) as exc:
                if attempt < max_attempts - 1 and _is_retryable_telegram_error(exc):
                    delay = _retry_delay(exc, attempt, base_delay=2.0)
                    LOGGER.warning(
                        "Upload attempt %d/%d failed (%s), retrying in %.1fs",
                        attempt + 1,
                        max_attempts,
                        exc,
                        delay,
                    )
                    if status_message is not None:
                        await _edit_status(
                            status_message,
                            f"⚠️ Upload slow, retrying... ({attempt + 2}/{max_attempts})",
                        )
                    await asyncio.sleep(delay)
                    continue
                raise


async def _edit_status(status_message: Any, text: str) -> None:
    try:
        await status_message.edit_text(text)
    except TelegramError:
        LOGGER.debug("Could not edit the Telegram status message", exc_info=True)


async def _run_with_status(status_message: Any, text: str, func: Any, *args: Any) -> Any:
    """Run blocking work in a thread while the status message updates.

    The edit is a round trip to Telegram that the work does not depend on, so
    the two run together. The edit is always finished before this returns or
    raises, so a later status (an error, or "Done.") cannot be overwritten by it.
    """
    edit = asyncio.create_task(_edit_status(status_message, text))
    try:
        return await asyncio.to_thread(func, *args)
    finally:
        await edit


_BACKGROUND_TASKS: set[asyncio.Task] = set()


def _show_uploading(context: ContextTypes.DEFAULT_TYPE, chat_id: int | None) -> None:
    """Show "sending file" in the chat without waiting for Telegram to confirm."""
    if chat_id is None:
        return

    async def send() -> None:
        try:
            await context.bot.send_chat_action(
                chat_id=chat_id, action=ChatAction.UPLOAD_DOCUMENT
            )
        except TelegramError:
            LOGGER.debug("Could not send the upload chat action", exc_info=True)

    task = asyncio.create_task(send())
    # Keep a reference so the task is not garbage collected before it runs.
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


async def fix_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Entry point for /fix interactive geometry repair workflow."""
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return

    try:
        is_allowed = await _check_authorized(user.id)
    except AuthorizationCheckError:
        await message.reply_text(
            "⚠️ Database connection is temporarily unavailable. Please try again in a few seconds."
        )
        return

    if not is_allowed:
        await _request_authorization(update, context)
        return

    async with _get_user_lock(user.id):
        _discard_flow(context)

    keyboard = [
        [
            InlineKeyboardButton(
                "🏠 Building outside its own land plot",
                callback_data=CALLBACK_OVERLAP,
            )
        ],
        [
            InlineKeyboardButton(
                "🏘 Overlap with neighbouring houses",
                callback_data=CALLBACK_NEIGHBOURS,
            )
        ],
        [
            InlineKeyboardButton(
                "🏚 Buildings overlapping each other",
                callback_data=CALLBACK_SIBLINGS,
            )
        ],
        [InlineKeyboardButton("❌ Cancel", callback_data=CALLBACK_CANCEL)],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    await message.reply_text("🔧 What should I fix?", reply_markup=reply_markup)


async def handle_fix_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Route /fix button presses and manage state transitions."""
    query = update.callback_query
    if query is None:
        return
    await query.answer()

    try:
        is_allowed = await _check_authorized(query.from_user.id)
    except AuthorizationCheckError:
        await query.edit_message_text(
            "⚠️ Database connection is temporarily unavailable. Please try again in a few seconds."
        )
        return

    if not is_allowed:
        await query.edit_message_text(
            "You don't have access to this bot. Send /start to request access."
        )
        return

    flow_to_process: dict[str, Any] | None = None

    async with _get_user_lock(query.from_user.id):
        if query.data == CALLBACK_CANCEL:
            _discard_flow(context)
            await query.edit_message_text("Cancelled.")
            return

        if query.data == CALLBACK_OVERLAP:
            _discard_flow(context)
            context.user_data[PENDING_FIX_KEY] = {
                "mode": CALLBACK_OVERLAP,
                "stage": STAGE_AWAIT_PARCEL,
                "scratch": None,
            }
            await query.edit_message_text(
                "🏠 Fixing buildings that stick out of their own land plot.\n\n"
                "Send the parcel as .dxf, .dwg or .zip (Shapefile).\n\n"
                "The largest polygon is treated as the land plot and is left exactly "
                "as it arrives. Buildings poking out by a tiny amount are snapped "
                "back onto the plot boundary. A building sitting far outside is "
                "reported instead of reshaped, because that usually means wrong "
                "coordinates rather than a drawing slip.\n\n"
                "You get back a Shapefile ZIP in EPSG:3857."
            )
            return

        if query.data == CALLBACK_SIBLINGS:
            _discard_flow(context)
            context.user_data[PENDING_FIX_KEY] = {
                "mode": CALLBACK_SIBLINGS,
                "stage": STAGE_AWAIT_PARCEL,
                "scratch": None,
            }
            await query.edit_message_text(
                "🏚 Separating buildings that overlap each other.\n\n"
                "Send the parcel as .dxf, .dwg or .zip (Shapefile).\n\n"
                "Where two buildings overlap, the larger one is trimmed and the "
                "smaller keeps its shape, so small structures stay intact and only "
                "one boundary moves. The land plot is not touched, and trimming only "
                "removes area, so every building stays inside the plot.\n\n"
                "You get back a Shapefile ZIP in EPSG:3857."
            )
            return

        if query.data == CALLBACK_NEIGHBOURS:
            _discard_flow(context)
            context.user_data[PENDING_FIX_KEY] = {
                "mode": CALLBACK_NEIGHBOURS,
                "stage": STAGE_AWAIT_PARCEL,
                "scratch": None,
            }
            await query.edit_message_text(
                "🏘 Fixing overlaps with houses already in the system.\n\n"
                "Step 1 of 2: send the parcel you are working on, the one that may "
                "be corrected.\n\n"
                "Step 2 will ask for the registered neighbours, which are read only "
                "and never altered."
            )
            return

        if query.data == CALLBACK_SKIP_NEIGHBOURS:
            flow = context.user_data.get(PENDING_FIX_KEY)
            if not flow or flow.get("stage") != STAGE_AWAIT_NEIGHBOURS:
                await query.edit_message_text(
                    "That request has expired. Send /fix to start again."
                )
                return
            flow_to_process = context.user_data.pop(PENDING_FIX_KEY, None)

    if flow_to_process is not None:
        await query.edit_message_text(
            "Skipping the neighbour check. Fixing buildings against their own "
            "land plot only..."
        )
        await _process_flow(update, context, flow_to_process, neighbours_path=None)
        return


async def _process_flow(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    flow: dict[str, Any],
    neighbours_path: Path | None,
) -> None:
    """Run the repair for a completed flow and reply with the result."""
    message = update.effective_message
    chat_id = update.effective_chat.id if update.effective_chat else None
    scratch = flow.get("scratch")
    if message is None:
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)
        return

    parcel_path = Path(flow["parcel"])
    scratch_path = Path(scratch)
    work_dir = scratch_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)

    status_message = await context.bot.send_message(
        chat_id=chat_id or message.chat_id, text="Checking geometry..."
    )

    checks = CHECKS_FOR_MODE.get(flow.get("mode"), frozenset({CHECK_CONTAINMENT}))

    try:
        result = await asyncio.to_thread(
            convert_with_autofix, parcel_path, work_dir, neighbours_path, checks
        )

        # Check file size before sending
        file_size_mb = result.archive_path.stat().st_size / (1024 * 1024)
        LOGGER.info(f"Result file size: {file_size_mb:.2f} MB")

        if file_size_mb > 50:
            await _edit_status(
                status_message,
                f"Result file is too large ({file_size_mb:.1f} MB). "
                "Telegram's limit is 50 MB. Try a smaller input file."
            )
            return

        _show_uploading(context, chat_id)

        report_text = build_caption(result)
        # A long report goes out as its own message. Cutting it to fit the
        # caption would hide which buildings still need fixing.
        report_fits = len(report_text) <= TELEGRAM_CAPTION_LIMIT
        caption = (
            report_text
            if report_fits
            else f"{report_text.splitlines()[0]}\n\nFull report in the next message."
        )

        await _send_document_with_retry(
            context.bot.send_document,
            result.archive_path,
            status_message=status_message,
            chat_id=chat_id or message.chat_id,
            filename=result.archive_path.name,
            caption=caption,
        )
        if not report_fits:
            for chunk in _split_message(report_text):
                await context.bot.send_message(
                    chat_id=chat_id or message.chat_id, text=chunk
                )
        await _edit_status(status_message, "Done.")

    except AutofixError as exc:
        LOGGER.info("Autofix rejected the drawing: %s", exc)
        await _edit_status(status_message, f"Could not process the file: {exc}")
    except ConversionError as exc:
        LOGGER.info("Conversion rejected: %s", exc)
        await _edit_status(status_message, f"Could not process the file: {exc}")
    except (TelegramError, asyncio.TimeoutError) as telegram_error:
        LOGGER.exception("Telegram API error during autofix")
        if _is_retryable_telegram_error(telegram_error):
            await _edit_status(
                status_message,
                "Upload timed out. The file might be too large or Telegram is busy. Please try again.",
            )
        elif "too large" in str(telegram_error).lower() or "file size" in str(telegram_error).lower():
            await _edit_status(
                status_message,
                "The result file is too large to send via Telegram. Try a smaller input file.",
            )
        else:
            await _edit_status(
                status_message,
                f"Telegram could not deliver the file: {str(telegram_error)[:100]}. Please try again.",
            )
    except Exception:
        LOGGER.exception("Unexpected autofix failure")
        await _edit_status(
            status_message, "An unexpected processing error occurred. Please try again."
        )
    finally:
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)


# ============================================================================
# /fix Workflow Helper Functions
# ============================================================================

def _discard_flow(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Clean up repair session state and temporary files."""
    flow = context.user_data.pop(PENDING_FIX_KEY, None)
    if not flow:
        return
    scratch = flow.get("scratch")
    if scratch:
        shutil.rmtree(scratch, ignore_errors=True)


def _filter_polygons(frame: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Keep only valid polygons (non-empty Polygon or MultiPolygon)."""
    if frame.empty:
        return frame.copy()
    polygons = frame.loc[
        frame.geometry.geom_type.isin(POLYGON_GEOMETRY_TYPES)
        & frame.geometry.notna()
        & ~frame.geometry.is_empty
    ].copy()
    return polygons.reset_index(drop=True)


def _load_drawing_frame(input_path: Path, work_dir: Path) -> gpd.GeoDataFrame:
    """Read CAD/Shapefile and return filtered polygons."""
    suffix = input_path.suffix.lower()
    
    try:
        if suffix == SUPPORTED_ZIP_EXTENSION:
            frame = _read_shapefile_from_zip(input_path, work_dir)
            if frame.crs is None:
                frame = frame.set_crs(TARGET_CRS)
        elif suffix in SUPPORTED_EXTENSIONS:
            if suffix == ".dwg":
                dxf_path = work_dir / f"{_safe_stem(input_path.name)}_converted.dxf"
                _convert_dwg_to_dxf(input_path, dxf_path)
            else:
                dxf_path = input_path
            frame = _read_dxf(dxf_path)
        else:
            raise ConversionError(f"Unsupported file type: {suffix}")
        
        frame = _convert_lines_to_polygons(frame)
        frame = _repair_polygons(frame)
        return _filter_polygons(frame)
    except Exception as exc:
        if isinstance(exc, ConversionError):
            raise
        raise ConversionError(f"Could not read drawing: {exc}") from exc


def _load_drawing(input_path: Path, work_dir: Path) -> LoadedDrawing:
    """Load parcel in both working and native CRS."""
    work_dir.mkdir(parents=True, exist_ok=True)
    frame = _load_drawing_frame(input_path, work_dir)
    
    if frame.empty:
        raise ConversionError(
            "No polygons were found. The land plot and the buildings must be "
            "drawn as closed polylines."
        )
    if len(frame) < 2:
        raise ConversionError(
            "Only one polygon was found, so there is no building to check "
            "against a land plot. The drawing needs the plot and at least one "
            "building."
        )
    
    native = frame if frame.crs == TARGET_CRS else frame.to_crs(TARGET_CRS)
    working = frame if frame.crs == SOURCE_CRS else frame.to_crs(SOURCE_CRS)
    return LoadedDrawing(working=working, native=native)


def _load_obstacles(
    neighbours_path: Path, work_dir: Path
) -> tuple[BaseGeometry, BaseGeometry, int]:
    """Load neighbours as read-only blocked area."""
    work_dir.mkdir(parents=True, exist_ok=True)
    frame = _load_drawing_frame(neighbours_path, work_dir)
    count = len(frame)
    
    working_frame = frame if frame.crs == SOURCE_CRS else frame.to_crs(SOURCE_CRS)
    native_frame = frame if frame.crs == TARGET_CRS else frame.to_crs(TARGET_CRS)
    
    working = autofix.build_obstacles(working_frame)
    native = autofix.build_obstacles(native_frame)
    return working, native, count


def _prepare_attributes(frame: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Convert datetime columns to ISO strings for Shapefile compatibility."""
    prepared = frame.copy()
    for column in prepared.columns:
        if column == prepared.geometry.name:
            continue
        if pd.api.types.is_datetime64_any_dtype(prepared[column]):
            prepared[column] = (
                prepared[column].dt.strftime("%Y-%m-%d").where(prepared[column].notna())
            )
    return prepared


def _split_message(text: str, limit: int = TELEGRAM_MESSAGE_LIMIT) -> list[str]:
    """Split text on line breaks into chunks Telegram accepts."""
    chunks: list[str] = []
    current = ""
    for line in text.splitlines():
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            candidate = line
        current = candidate
    if current:
        chunks.append(current)
    return chunks


def _add_building_attributes(
    frame: gpd.GeoDataFrame,
    numbers: dict[int, int],
    sibling_report: autofix.SiblingReport | None,
    sibling_violations: list[tuple[int, int, float]],
) -> gpd.GeoDataFrame:
    """Write building numbers, and who overlapped whom, into the attributes."""
    rows = range(len(frame))
    values: dict[str, list[Any]] = {
        BUILDING_NUMBER_FIELD: [numbers.get(row, 0) for row in rows]
    }

    if sibling_report is not None:
        # Taken from the final check, so it describes the delivered geometry.
        left = {frozenset((a, b)) for a, b, _ in sibling_violations}
        fixed = {
            frozenset((pair.kept_row, pair.trimmed_row))
            for pair in sibling_report.fixed
        } - left

        def partners(row: int, pairs: set[frozenset[int]]) -> str:
            others = {other for pair in pairs if row in pair for other in pair - {row}}
            return ", ".join(str(number) for number in sorted(numbers[o] for o in others))

        values[OVERLAP_FIXED_FIELD] = [partners(row, fixed) for row in rows]
        values[OVERLAP_LEFT_FIELD] = [partners(row, left) for row in rows]

    # A file this bot already produced carries these columns: replace them. A
    # BLDG_NO that came from somewhere else is the user's data, so it is kept
    # under another name.
    result = frame.copy()
    overlap_fields = {OVERLAP_FIXED_FIELD, OVERLAP_LEFT_FIELD}
    is_own_output = overlap_fields <= set(result.columns)
    if is_own_output:
        result = result.drop(columns=list(overlap_fields))
    if BUILDING_NUMBER_FIELD in result.columns:
        if is_own_output or (
            result[BUILDING_NUMBER_FIELD].tolist() == values[BUILDING_NUMBER_FIELD]
        ):
            result = result.drop(columns=BUILDING_NUMBER_FIELD)
        else:
            result = result.rename(
                columns={BUILDING_NUMBER_FIELD: f"{BUILDING_NUMBER_FIELD}_IN"}
            )

    # First in the table, so they are visible and win any name clash.
    for position, (name, column) in enumerate(values.items()):
        result.insert(position, name, column, allow_duplicates=True)
    return result


def _merge_repairs(
    native: gpd.GeoDataFrame,
    fixed: gpd.GeoDataFrame,
    repaired_positions: list[int],
    report: autofix.AutofixReport,
) -> gpd.GeoDataFrame:
    """Merge repaired rows with untouched ones, avoiding round-trip reprojection."""
    if not repaired_positions:
        return native
    
    geometry_name = native.geometry.name
    fixed_in_target = fixed.to_crs(native.crs)
    geometries = list(native.geometry)
    
    for position in repaired_positions:
        geometries[position] = fixed_in_target.geometry.iloc[position]
    
    geometries, z_dropped = autofix.harmonise_dimensions(geometries)
    if z_dropped:
        report.z_was_dropped = True
    
    merged = native.copy()
    merged[geometry_name] = gpd.GeoSeries(geometries, index=merged.index, crs=native.crs)
    return merged.set_geometry(geometry_name)


def convert_with_autofix(
    input_path: Path,
    work_dir: Path,
    neighbours_path: Path | None = None,
    checks: frozenset[str] = frozenset({CHECK_CONTAINMENT}),
) -> FixResult:
    """Execute the full repair pipeline."""
    drawing = _load_drawing(input_path, work_dir / "parcel")
    config = AutofixConfig.from_env()
    
    working = drawing.working
    neighbour_report = None
    sibling_report = None
    
    # Step 1: Resolve neighbour conflicts
    if neighbours_path is not None:
        obstacles_working, obstacles_native, obstacle_count = _load_obstacles(
            neighbours_path, work_dir / "neighbours"
        )
        working, neighbour_report = autofix.resolve_neighbour_conflicts(
            working, obstacles_working, config, obstacle_count=obstacle_count
        )
        LOGGER.info("Neighbour report: %s", " | ".join(neighbour_report.summary_lines()))
    else:
        obstacles_native = None
    
    # Step 2: Resolve sibling overlaps
    if CHECK_SIBLINGS in checks:
        working, sibling_report = autofix.resolve_sibling_overlaps(working, config)
        LOGGER.info("Sibling report: %s", " | ".join(sibling_report.summary_lines()))
    
    # Step 3: Autofix frame (always runs)
    fixed, report = autofix.autofix_frame(working, config)
    LOGGER.info("Autofix report: %s", " | ".join(report.summary_lines()))
    
    # Step 4: Track changed rows
    changed_rows = {fix.row_index for fix in report.fixed}
    if neighbour_report is not None:
        changed_rows |= {fix.row_index for fix in neighbour_report.fixed}
    if sibling_report is not None:
        changed_rows |= {pair.trimmed_row for pair in sibling_report.fixed}
    
    # Step 5: Merge repairs
    reprojected = _merge_repairs(drawing.native, fixed, sorted(changed_rows), report)
    
    # Step 6: Finishing pass on neighbours
    if obstacles_native is not None:
        reprojected, obstacle_finishing = autofix.resolve_neighbour_conflicts(
            reprojected, obstacles_native, AutofixConfig.finishing()
        )
        if obstacle_finishing.changed_anything:
            LOGGER.info(
                "Finishing pass cleared reprojection residue off neighbours on %d row(s)",
                len(obstacle_finishing.fixed),
            )
    
    # Step 7: Finishing pass on siblings
    if sibling_report is not None:
        reprojected, sibling_finishing = autofix.resolve_sibling_overlaps(
            reprojected, AutofixConfig.finishing()
        )
        if sibling_finishing.changed_anything:
            LOGGER.info(
                "Finishing pass re-separated %d building pair(s) after reprojection",
                len(sibling_finishing.fixed),
            )
    
    # Step 8: Final autofix pass
    reprojected, finishing_report = autofix.autofix_frame(
        reprojected, AutofixConfig.finishing()
    )
    if finishing_report.changed_anything:
        LOGGER.info(
            "Finishing pass in %s absorbed reprojection residue on %d building(s)",
            TARGET_CRS,
            len(finishing_report.fixed),
        )
    
    # Step 9: Verification
    epsilon = config.residual_epsilon_m2
    residual_violations = autofix.verify_containment(reprojected, epsilon)
    
    neighbour_violations: list[tuple[int, float]] = []
    if obstacles_native is not None:
        neighbour_violations = autofix.verify_no_overlap(
            reprojected, obstacles_native, epsilon
        )
    
    sibling_violations: list[tuple[int, int, float]] = []
    if sibling_report is not None:
        sibling_violations = autofix.verify_no_sibling_overlap(reprojected, epsilon)
    
    # Number the buildings so the report can be matched to the drawing
    building_numbers = report.building_numbers
    reprojected = _add_building_attributes(
        reprojected, building_numbers, sibling_report, sibling_violations
    )

    # Step 10: Export to Shapefile
    shapefile_dir = work_dir / "shapefiles"
    shapefile_dir.mkdir(exist_ok=True)
    output_stem = f"{_safe_stem(input_path.name)}_fixed"
    shapefile_count = _write_shapefiles(
        _prepare_attributes(reprojected), shapefile_dir, output_stem
    )
    
    # Step 11: Create ZIP archive
    archive_path = work_dir / f"{output_stem}.zip"
    with ZipFile(
        archive_path, "w", compression=ZIP_DEFLATED, compresslevel=ZIP_COMPRESS_LEVEL
    ) as archive:
        for component in sorted(shapefile_dir.iterdir()):
            if component.is_file():
                archive.write(component, arcname=component.name)
    
    # Step 12: Return result
    return FixResult(
        archive_path=archive_path,
        report=report,
        neighbour_report=neighbour_report,
        sibling_report=sibling_report,
        feature_count=len(reprojected),
        shapefile_count=shapefile_count,
        residual_violations=residual_violations,
        neighbour_violations=neighbour_violations,
        sibling_violations=sibling_violations,
        building_numbers=building_numbers,
    )


def build_caption(result: FixResult) -> str:
    """Format repair results for user display."""
    lines = []
    
    # Header
    has_changes = (
        result.report.changed_anything
        or (result.neighbour_report is not None and result.neighbour_report.changed_anything)
        or (result.sibling_report is not None and result.sibling_report.changed_anything)
    )
    needs_attention = bool(
        result.report.flagged
        or (result.neighbour_report is not None and result.neighbour_report.flagged)
        or (result.sibling_report is not None and result.sibling_report.flagged)
        or result.residual_violations
        or result.neighbour_violations
        or result.sibling_violations
    )
    if needs_attention and has_changes:
        lines.append("⚠️ Partly corrected. Some problems need fixing by hand.")
    elif needs_attention:
        lines.append("⚠️ Not corrected. Some problems need fixing by hand.")
    elif has_changes:
        lines.append("✅ Corrected and converted.")
    else:
        lines.append("ℹ️ Nothing to correct.")
    lines.append("")
    
    # Neighbour report
    if result.neighbour_report is not None:
        lines.append("— Neighbouring parcels —")
        lines.extend(result.neighbour_report.summary_lines())
        lines.append("")
    
    # Sibling report
    if result.sibling_report is not None:
        lines.append("— Buildings against each other —")
        lines.extend(result.sibling_report.summary_lines())
        lines.append("")
    
    # Main containment report
    lines.append("— Own land plot —")
    lines.extend(result.report.summary_lines())
    lines.append("")
    
    # Output stats
    lines.append(
        f"Output: {result.feature_count} polygons in {result.shapefile_count} "
        f"Shapefile(s) ({TARGET_CRS})."
    )
    lines.append(
        f"Building numbers are in the {BUILDING_NUMBER_FIELD} attribute "
        "(0 = land plot)."
    )
    if result.sibling_report is not None and result.sibling_report.pairs:
        lines.append(
            f"{OVERLAP_LEFT_FIELD} = still overlaps these buildings, "
            f"{OVERLAP_FIXED_FIELD} = was separated from these."
        )
    
    # Residual violations
    if result.residual_violations:
        lines.append("")
        lines.append(
            "⚠️ Some buildings still extend past the plot in the exported file "
            "and need manual review:"
        )
        for row_index, area in result.residual_violations:
            label = autofix.building_label(row_index, result.building_numbers)
            lines.append(f"   • {label}: {area:.6f} m² outside")
    
    # Neighbour violations
    if result.neighbour_violations:
        lines.append("")
        lines.append(
            "⚠️ Some geometry still overlaps a registered neighbour and needs "
            "manual review:"
        )
        for row_index, area in result.neighbour_violations:
            label = autofix.building_label(row_index, result.building_numbers)
            lines.append(f"   • {label}: {area:.6f} m² overlapping")
    
    # Sibling violations, minus the pairs the sibling report already listed
    already_listed = set()
    if result.sibling_report is not None:
        already_listed = {
            frozenset((pair.kept_row, pair.trimmed_row))
            for pair in result.sibling_report.flagged
        }
    unlisted = [
        violation
        for violation in result.sibling_violations
        if frozenset(violation[:2]) not in already_listed
    ]
    if unlisted:
        lines.append("")
        lines.append(
            "⚠️ Some buildings still overlap each other and need manual review:"
        )
        for first, second, area in unlisted:
            lines.append(
                f"   • buildings {result.building_numbers.get(first, first)} and "
                f"{result.building_numbers.get(second, second)}: "
                f"{area:.6f} m² overlapping"
            )
    
    return "\n".join(lines)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if user is None:
        return

    try:
        is_allowed = await _check_authorized(user.id, bypass_cache=True)
    except AuthorizationCheckError:
        if update.effective_message:
            await update.effective_message.reply_text(
                "⚠️ Database connection is temporarily unavailable. Please try again in a few seconds."
            )
        return

    if is_allowed:
        # Refresh profile and last_seen in the background without blocking /start or overwriting is_admin
        if db_manager:
            asyncio.create_task(
                asyncio.to_thread(
                    db_manager.refresh_user_profile,
                    user_id=user.id,
                    first_name=user.first_name or "Unknown",
                    last_name=user.last_name or "",
                    username=user.username or "",
                    full_name=user.full_name or "Unknown",
                )
            )

        if update.effective_message:
            await update.effective_message.reply_text(
                "Send me a document and I'll convert it:\n\n"
                "📤 DXF/DWG → Shapefile ZIP\n"
                "   • Extracts only polygon features (closed polylines)\n"
                "   • Reprojects to EPSG:3857 (Web Mercator)\n"
                "   • Filters out points, lines, and text\n\n"
                "📥 ZIP (Shapefile) → DXF\n"
                "   • Converts polygons to polylines\n"
                "   • Reprojects to local CRS (Krassovsky 1942)\n\n"
                "🔧 Use /fix for advanced geometry repairs:\n"
                "   • Auto-correct overlapping geometry\n"
                "   • Snap vertices to plot boundaries\n"
                "   • Building outside its plot\n"
                "   • Overlaps with neighbouring houses\n"
                "   • Buildings overlapping each other"
            )
    else:
        await _request_authorization(update, context)


async def _handle_document_for_fix(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Process file uploads during /fix workflow."""
    message = update.effective_message
    document = message.document if message else None
    user = update.effective_user
    if message is None or document is None or user is None:
        return

    try:
        is_allowed = await _check_authorized(user.id)
    except AuthorizationCheckError:
        await message.reply_text(
            "⚠️ Database connection is temporarily unavailable. Please try again in a few seconds."
        )
        return

    if not is_allowed:
        await message.reply_text(
            "You don't have access to this bot. Send /start to request access."
        )
        return

    filename = document.file_name or "file"
    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS and suffix != SUPPORTED_ZIP_EXTENSION:
        await message.reply_text("Please send a .dxf, .dwg or .zip document.")
        return

    if document.file_size and document.file_size > MAX_INPUT_FILE_SIZE_BYTES:
        max_size_mb = MAX_INPUT_FILE_SIZE_BYTES // (1024 * 1024)
        await message.reply_text(
            f"This file is too large. Please send a file smaller than {max_size_mb} MB."
        )
        return

    async with _get_user_lock(user.id):
        flow = context.user_data.get(PENDING_FIX_KEY)
        if not flow:
            return
        if flow.get("scratch") is None:
            flow["scratch"] = tempfile.mkdtemp(prefix="cad-autofix-")
        scratch = Path(flow["scratch"])
        stage = flow.get("stage")
        role = "parcel" if stage == STAGE_AWAIT_PARCEL else "neighbours"
        saved_path = scratch / f"{role}_{_safe_stem(filename)}{suffix}"

    try:
        await _download_telegram_document(context.bot, document.file_id, saved_path)
        if not saved_path.is_file() or saved_path.stat().st_size == 0:
            raise ConversionError("Telegram returned an empty download.")
    except (TelegramError, asyncio.TimeoutError) as exc:
        LOGGER.exception("Could not download %s", role)
        async with _get_user_lock(user.id):
            _discard_flow(context)
        if _is_retryable_telegram_error(exc):
            await message.reply_text(
                "⚠️ Telegram servers are slow right now (Timeout).\n\n"
                "Please wait a moment and send /fix to try again."
            )
        else:
            await message.reply_text(
                f"Telegram network error: {exc}\n\nSend /fix to try again."
            )
        return
    except ConversionError as exc:
        async with _get_user_lock(user.id):
            _discard_flow(context)
        await message.reply_text(f"Could not process the file: {exc}")
        return

    flow_to_process: dict[str, Any] | None = None
    async with _get_user_lock(user.id):
        flow = context.user_data.get(PENDING_FIX_KEY)
        if not flow:
            shutil.rmtree(scratch, ignore_errors=True)
            return

        if stage == STAGE_AWAIT_PARCEL:
            flow["parcel"] = str(saved_path)

            if flow.get("mode") == CALLBACK_NEIGHBOURS:
                flow["stage"] = STAGE_AWAIT_NEIGHBOURS
                keyboard = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "⏭ No neighbours, skip",
                                callback_data=CALLBACK_SKIP_NEIGHBOURS,
                            )
                        ],
                        [InlineKeyboardButton("❌ Cancel", callback_data=CALLBACK_CANCEL)],
                    ]
                )
                await message.reply_text(
                    f"Got the parcel: {filename}\n\n"
                    "Step 2 of 2: now send the houses already in the system, as a "
                    "Shapefile ZIP or CAD file. That file is read only and will not "
                    "be changed or returned.",
                    reply_markup=keyboard,
                )
                return

        flow_to_process = context.user_data.pop(PENDING_FIX_KEY, None)

    if flow_to_process is not None:
        neighbours = None if stage == STAGE_AWAIT_PARCEL else saved_path
        await _process_flow(update, context, flow_to_process, neighbours_path=neighbours)


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Route documents through /fix workflow or normal conversion."""
    # Check if we're in a /fix flow
    if context.user_data.get(PENDING_FIX_KEY):
        await _handle_document_for_fix(update, context)
        return

    # Normal conversion flow
    message = update.effective_message
    document = message.document if message else None
    user = update.effective_user

    if message is None or document is None or user is None:
        return

    # Check authorization (cached + off event loop)
    try:
        is_allowed = await _check_authorized(user.id)
    except AuthorizationCheckError:
        await message.reply_text(
            "⚠️ Database connection is temporarily unavailable. Please try again in a few seconds."
        )
        return

    if not is_allowed:
        await message.reply_text(
            "You don't have access to this bot. Send /start to request access.\n Bu botdan foydalanishga sizga ruxsat yo'q"
        )
        return

    # Update user last seen timestamp (non-blocking)
    if db_manager:
        asyncio.create_task(
            asyncio.to_thread(db_manager.update_last_seen, user.id)
        )

    filename = document.file_name or "file"
    suffix = Path(filename).suffix.lower()

    # Determine if it's a CAD file or ZIP file
    is_cad_file = suffix in SUPPORTED_EXTENSIONS
    is_zip_file = suffix == SUPPORTED_ZIP_EXTENSION

    if not is_cad_file and not is_zip_file:
        await message.reply_text(
            "Please send a .dxf, .dwg, or .zip document.\n\n"
            "• DXF/DWG → Shapefile ZIP (polygons only)\n"
            "• ZIP (with Shapefiles) → DXF (polylines)"
        )
        return

    if document.file_size and document.file_size > MAX_INPUT_FILE_SIZE_BYTES:
        max_size_mb = MAX_INPUT_FILE_SIZE_BYTES // (1024 * 1024)
        await message.reply_text(
            f"This file is too large. Please send a file smaller than {max_size_mb} MB."
        )
        return

    status_message = await message.reply_text("⬇️ Downloading file from Telegram...")
    chat_id = update.effective_chat.id if update.effective_chat else None

    try:
        with tempfile.TemporaryDirectory(prefix="cad-reprojection-") as temporary_dir:
            work_dir = Path(temporary_dir)
            safe_filename = _safe_stem(filename) + suffix
            input_path = work_dir / safe_filename

            await _download_telegram_document(
                context.bot,
                document.file_id,
                input_path,
                status_message=status_message,
            )

            if not input_path.is_file() or input_path.stat().st_size == 0:
                raise ConversionError("Telegram returned an empty download.")
            if input_path.stat().st_size > MAX_INPUT_FILE_SIZE_BYTES:
                raise ConversionError("The downloaded file exceeds the configured size limit.")

            # Process based on file type
            if is_zip_file:
                dxf_path = await _run_with_status(
                    status_message,
                    "⚙️ Converting Shapefile polygons to DXF polylines...",
                    convert_zip_to_dxf,
                    input_path,
                    work_dir,
                )
                _show_uploading(context, chat_id)

                await _send_document_with_retry(
                    message.reply_document,
                    dxf_path,
                    status_message=status_message,
                    filename=dxf_path.name,
                    caption=(
                        f"✅ Success! Converted Shapefile polygons to polylines in local CRS.\n\n"
                        f"Output: {dxf_path.name}"
                    ),
                )
                await _edit_status(status_message, "Done.")

            else:
                result = await _run_with_status(
                    status_message,
                    "⚙️ Converting CAD file and reprojecting...",
                    convert_and_package,
                    input_path,
                    work_dir,
                )
                _show_uploading(context, chat_id)
                shapefile_label = (
                    "Shapefile" if result.shapefile_count == 1 else "Shapefiles"
                )
                polygon_label = (
                    "polygon feature" if result.feature_count == 1 else "polygon features"
                )
                await _send_document_with_retry(
                    message.reply_document,
                    result.archive_path,
                    status_message=status_message,
                    filename=result.archive_path.name,
                    caption=(
                        f"✅ Success! Extracted {result.feature_count} {polygon_label} "
                        f"into {result.shapefile_count} {shapefile_label} ({TARGET_CRS}).\n\n"
                        f"Processing applied:\n"
                        f"• Filtered out points, lines, and text\n\n"
                        f"💡 Use /fix command for geometry corrections:\n"
                        f"   • Auto-correct overlapping geometry\n"
                        f"   • Snap vertices to plot boundaries"
                    ),
                )
                await _edit_status(status_message, "Done.")

    except ConversionError as exc:
        LOGGER.info("Conversion rejected: %s", exc)
        await _edit_status(status_message, f"Could not process the file: {exc}")
    except (TelegramError, asyncio.TimeoutError) as exc:
        LOGGER.exception("Telegram API error while handling a document")
        if _is_retryable_telegram_error(exc):
            await _edit_status(
                status_message,
                "⚠️ Telegram servers timed out while transferring the file.\n\n"
                "Please wait a moment and try uploading the same file again."
            )
        else:
            await _edit_status(
                status_message,
                f"Telegram network error: {exc}\n\n"
                "Please try again with the same document."
            )
    except Exception:
        LOGGER.exception("Unexpected conversion failure")
        await _edit_status(
            status_message,
            "An unexpected processing error occurred. Please try again.",
        )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    LOGGER.error("Unhandled Telegram update error: %s", context.error, exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "Something went wrong while handling that request. Please try again."
            )
        except TelegramError:
            LOGGER.debug("Could not send the error response", exc_info=True)


def build_application(token: str) -> Application:
    # Increase timeouts and pool size for concurrent file uploads/downloads
    from telegram.request import HTTPXRequest
    request = HTTPXRequest(
        connection_pool_size=32,
        read_timeout=180.0,
        write_timeout=180.0,
        connect_timeout=30.0,
        pool_timeout=60.0,
        http_version="1.1",
    )
    get_updates_request = HTTPXRequest(
        connection_pool_size=2,
        read_timeout=35.0,
        write_timeout=30.0,
        connect_timeout=15.0,
        pool_timeout=15.0,
        http_version="1.1",
    )
    application = (
        Application.builder()
        .token(token)
        .request(request)
        .get_updates_request(get_updates_request)
        .concurrent_updates(16)
        .build()
    )
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", start_command))
    application.add_handler(CommandHandler("fix", fix_command))
    application.add_handler(CommandHandler("users", list_users_command))
    application.add_handler(CommandHandler("revoke", revoke_access_command))
    # Fix callbacks must come before approval callbacks to match pattern first
    application.add_handler(
        CallbackQueryHandler(handle_fix_choice, pattern="^fix_")
    )
    application.add_handler(CallbackQueryHandler(handle_approval_callback))
    application.add_handler(
        MessageHandler(filters.Document.ALL, handle_document)
    )
    application.add_error_handler(error_handler)
    return application


def main() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass

    logging.basicConfig(
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
    )
    # Telegram bot tokens are part of the Bot API URL; request-level HTTP
    # logs would therefore expose the secret in workflow output.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    # Initialize database
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError(
            "DATABASE_URL is required. Set it as a Railway/Replit secret."
        )

    global db_manager
    db_manager = DatabaseManager(database_url)
    db_manager.initialize_schema()
    LOGGER.info("Database initialized successfully")

    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN is required. Set it as a Railway/Replit secret."
        )

    LOGGER.info("Starting CAD reprojection Telegram bot in polling mode")
    application = build_application(token)
    application.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()

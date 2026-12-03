#!/usr/bin/env python3
"""Open-Meteo weather and NWS alert bot for an openHop Repeater companion TCP port."""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, Sequence
from zoneinfo import ZoneInfo

import httpx
import api_v2
from fishing import FISH_HELP_TEXT, FishingError, FishingService, shorten
from radar import RadarError, RadarService, parse_radar_request
from meshcore import EventType, MeshCore


LOG = logging.getLogger("weatherbot")
WX_COMMAND = re.compile(r"\s*wx\s+(\d{5})(?:-\d{4})?(?:\s+(json))?\s*", re.IGNORECASE)
WX_ALL_API_COMMAND = re.compile(
    r"\s*wx\s+(\d{5})(?:-\d{4})?\s+json\s+all\s+api\s*", re.IGNORECASE
)
BOT_API_COMMAND = re.compile(r"\s*bot\s+json\s+api\s*", re.IGNORECASE)
WX_HELP_COMMAND = re.compile(r"\s*wx\s+help(?:\s+(json))?\s*", re.IGNORECASE)
WX_VERSION_COMMAND = re.compile(r"\s*wx\s+version(?:\s+(json))?\s*", re.IGNORECASE)
WX_REPORT_COMMAND = re.compile(
    r"\s*wx\s+report\s+(stop|(\d{5})(?:-\d{4})?)(?:\s+(json))?\s*", re.IGNORECASE
)
WX_SETTINGS_COMMAND = re.compile(
    r"\s*wx\s+settings?(?:\s+(?:(set)\s+(temp|defaultzip|zip)\s+(\S+)|(clear)|show))?\s*",
    re.IGNORECASE,
)
WX_DEFAULT_COMMAND = re.compile(r"\s*wx(?:\s+(json))?\s*", re.IGNORECASE)
PING_COMMAND = re.compile(r"\s*ping(?:\s+(json|link))?\s*", re.IGNORECASE)
FISH_COMMAND = re.compile(
    r"\s*fish\s+(?:(tides?|water|wind|moon)\s+)?(\d{5})(?:-\d{4})?\s*", re.IGNORECASE
)
FISH_HELP_COMMAND = re.compile(r"\s*fish(?:\s+help)?\s*", re.IGNORECASE)
REGION = "us-la-msy"
BOT_COMMAND_WORD = re.compile(r"\s*(?:wx|fish|ping|bot)\b", re.IGNORECASE)
REGION_REQUIRED_TEXT = (
    'Fishing commands need the "{region}" region code. '
    "Set your region to {region} and try again."
)
# Incoming path_hash_mode: 0 = 1-byte, 1 = 2-byte, 2 = 3-byte hashes per hop.
MIN_PATH_HASH_MODE = 1
PATH_HASH_REQUIRED_TEXT = (
    "This bot needs 2-byte path hashes. Set Path Hash Size to 2 bytes "
    "(or 3) in your MeshCore settings and try again."
)
RAW_PATH_CACHE_SECONDS = 10.0
ANALYZER_BASE_URL = "https://analyzer.gulfcoastmesh.org"
ANALYZER_PACKET_URL = ANALYZER_BASE_URL + "/#/packet/{}/route"
ANALYZER_TIMEOUT_SECONDS = 6.0
ANALYZER_RETRY_DELAY_SECONDS = 1.5
RAW_PATH_CACHE_LIMIT = 128
HELP_TEXT = (
    "Gulf Coast Mesh Bot, Designed by ScarlettOSA\n"
    "wx ZIPCODE: weather report\n"
    "wx report ZIPCODE: DM alert signup\n"
    "wx report stop: stop DM alerts\n"
    "wx: weather for your default ZIP\n"
    "wx settings: show your settings\n"
    "wx settings set temp C|F\n"
    "wx settings set defaultzip ZIPCODE\n"
    "wx settings clear: reset settings\n"
    "wx version: running Git commit\n"
    "fish ZIPCODE: #fishing report\n"
    "ping: DM or #test\n"
    "ping link: ping with analyzer link"
)
REPORT_STOP_TEXT = "To stop these alerts: wx report stop"
DEFAULT_ZIP_HINT = "No default ZIP set. Set one with: wx settings set defaultzip ZIPCODE"
SETTINGS_UNKNOWN_SENDER = (
    "I couldn't match your name to a contact. Send an advert or use a DM."
)
UNKNOWN_SENDER_NOTICE = (
    "⚠️ This reply was flood-sent because I do not have your advert. "
    "Please send an advert for reliable future replies."
)


class MeshError(RuntimeError):
    """A companion command or routing operation failed."""


class WeatherError(RuntimeError):
    """A ZIP or NWS lookup failed in a way safe to report to the requester."""


@dataclass(frozen=True)
class InboundMessage:
    text: str
    sender_prefix: Optional[str] = None
    channel_index: Optional[int] = None
    path: Optional[str] = None
    path_len: Optional[int] = None
    path_hash_mode: Optional[int] = None
    sender_timestamp: Optional[int] = None
    approx_direct_miles: Optional[float] = None
    received_at: Optional[datetime] = None
    api_version: int = 0
    sender_name: Optional[str] = None
    region: Optional[str] = None
    required_region_match: Optional[bool] = None
    message_type: Optional[str] = None
    packet_hash: Optional[str] = None
    route_miles: Optional[float] = None

    @property
    def is_channel(self) -> bool:
        return self.channel_index is not None


@dataclass(frozen=True)
class RawChannelMetadata:
    received: float
    channel_index: int
    timestamp: int
    text: str
    path: str
    path_hash_mode: int
    message_type: Optional[str]
    required_region_match: Optional[bool]
    packet_hash: Optional[str] = None


@dataclass(frozen=True)
class Location:
    zip_code: str
    latitude: float
    longitude: float
    city: str
    state: str
    station_url: Optional[str]
    hourly_url: Optional[str]


@dataclass(frozen=True)
class BotConfig:
    repeater_host: str
    repeater_port: int
    bot_name: str
    weather_channel_index: int
    weather_channel_name: str
    weather_channel_key: str
    api_channel_index: int
    api_channel_name: str
    api_channel_key: str
    test_channel_index: int
    test_channel_name: str
    alert_zip_codes: list[str]
    alert_poll_seconds: int
    message_poll_seconds: float
    direct_retries: int
    ack_timeout_seconds: float
    reconnect_seconds: float
    request_dedup_seconds: float
    http_timeout_seconds: float
    noaa_user_agent: str
    state_file: Path
    log_level: str
    fishing_channel_index: Optional[int] = None
    fishing_channel_name: str = "fishing"
    fishing_channel_key: str = ""
    fishing_region: str = "us-gc"
    # False: ignore incoming region codes and send everything unscoped.
    region_codes: bool = True
    bot_latitude: Optional[float] = None
    bot_longitude: Optional[float] = None


class AnalyzerClient:
    """Read-only lookups against the Gulf Coast Mesh analyzer (CoreScope) API."""

    def __init__(self, user_agent: str, timeout: float = 4.0,
                 base_url: str = ANALYZER_BASE_URL) -> None:
        self.base_url = base_url.rstrip("/")
        self.client = httpx.AsyncClient(
            timeout=timeout,
            headers={"User-Agent": user_agent, "Accept": "application/json"},
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def _get(self, path: str, params: Optional[dict[str, str]] = None) -> Any:
        try:
            response = await self.client.get(f"{self.base_url}{path}", params=params)
            if response.status_code != 200:
                return None
            return response.json()
        except (httpx.HTTPError, ValueError):
            return None

    async def path_keys(self, packet_hash: str) -> Optional[dict[str, str]]:
        """Map path IDs to full public keys from the analyzer's resolved routes.

        Returns None when the packet isn't on the analyzer (yet). IDs that resolve
        to different keys in different observations are left out.
        """
        data = await self._get(f"/api/packets/{packet_hash}")
        packet = data.get("packet") if isinstance(data, dict) else None
        if not isinstance(packet, dict):
            return None
        seen: dict[str, set[str]] = {}
        for item in [packet, *(packet.get("observations") or [])]:
            if not isinstance(item, dict):
                continue
            try:
                hops = json.loads(item.get("path_json") or "[]")
            except (TypeError, ValueError):
                continue
            keys = item.get("resolved_path") or []
            if not isinstance(hops, list) or not isinstance(keys, list):
                continue
            for hop, key in zip(hops, keys):
                if isinstance(hop, str) and isinstance(key, str) and key:
                    seen.setdefault(hop.lower(), set()).add(key.lower())
        return {hop: next(iter(keys)) for hop, keys in seen.items() if len(keys) == 1}

    async def node_coordinates(self, public_key: str) -> Optional[tuple[float, float]]:
        data = await self._get(f"/api/nodes/{public_key}")
        node = data.get("node") if isinstance(data, dict) else None
        return analyzer_coordinates(node)

    async def coordinates_by_prefix(self, prefix: str) -> Optional[tuple[float, float]]:
        """Return coordinates for the one analyzer node whose key starts with prefix."""
        data = await self._get("/api/nodes/search", {"q": prefix})
        nodes = data.get("nodes") if isinstance(data, dict) else None
        matches = {
            str(node.get("public_key")).lower(): node for node in nodes or []
            if isinstance(node, dict)
            and str(node.get("public_key") or "").lower().startswith(prefix.lower())
        }
        if len(matches) != 1:
            return None
        return analyzer_coordinates(next(iter(matches.values())))


class WeatherService:
    """Resolve ZIPs, retrieve Open-Meteo data, and poll NWS alerts."""

    def __init__(self, user_agent: str, timeout: float = 15.0) -> None:
        self.timeout = timeout
        self.locations: dict[str, Location] = {}
        self.client = httpx.AsyncClient(
            timeout=timeout,
            headers={
                "User-Agent": user_agent,
                "Accept": "application/geo+json, application/json",
            },
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def _get_json(
        self, url: str, params: Optional[dict[str, str]] = None
    ) -> dict[str, Any]:
        try:
            response = await self.client.get(url, params=params)
            if response.status_code == 404:
                raise WeatherError("ZIP code was not found")
            response.raise_for_status()
            data = response.json()
        except WeatherError:
            raise
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code if exc.response is not None else "unknown"
            raise WeatherError(f"weather service returned HTTP {status}") from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise WeatherError("weather service is unavailable") from exc
        if not isinstance(data, dict):
            raise WeatherError("weather service returned invalid data")
        return data

    async def resolve_zip(self, zip_code: str) -> Location:
        zip_code = normalize_zip(zip_code)
        if zip_code in self.locations:
            return self.locations[zip_code]

        geo = await self._get_json(f"https://api.zippopotam.us/us/{zip_code}")
        places = geo.get("places") or []
        if not places:
            raise WeatherError("ZIP code was not found")
        place = places[0]
        try:
            latitude = float(place["latitude"])
            longitude = float(place["longitude"])
        except (KeyError, TypeError, ValueError) as exc:
            raise WeatherError("ZIP service returned invalid coordinates") from exc

        location = Location(
            zip_code=zip_code,
            latitude=latitude,
            longitude=longitude,
            city=str(place.get("place name") or zip_code),
            state=str(place.get("state abbreviation") or ""),
            station_url=None,
            hourly_url=None,
        )
        self.locations[zip_code] = location
        return location

    async def active_alerts(self, location: Location) -> list[dict[str, Any]]:
        data = await self._get_json(
            "https://api.weather.gov/alerts/active",
            params={"point": f"{location.latitude:.4f},{location.longitude:.4f}"},
        )
        return [item for item in (data.get("features") or []) if isinstance(item, dict)]

    async def weather_report(self, zip_code: str, unit: str = "F") -> str:
        location = await self.resolve_zip(zip_code)
        current, _hourly = await self._forecast(location)
        lines = [f"☀️ {location.city}, {location.state} {location.zip_code}"]
        temperature = number_or_none(current.get("temperature_2m"))
        description = open_meteo_weather_description(current.get("weather_code"))
        if temperature is not None:
            lines.append(f"🌡️ {format_temp(temperature, unit)} · {description}")
        else:
            lines.append(f"🌡️ {description}")
        stats: list[str] = []
        apparent = number_or_none(current.get("apparent_temperature"))
        if apparent is not None:
            stats.append(f"☀️ Feels like {format_temp(apparent, unit)}")
        humidity = number_or_none(current.get("relative_humidity_2m"))
        if humidity is not None:
            stats.append(f"💧 {round(humidity)}%")
        wind = open_meteo_wind(current)
        if wind:
            stats.append(f"💨 {wind}")
        if stats:
            lines.append(" · ".join(stats))
        return "\n".join(lines)

    async def weather_json(self, zip_code: str) -> dict[str, Any]:
        """Return the compact Open-Meteo summary shown in the text report."""
        location = await self.resolve_zip(zip_code)
        current, _hourly = await self._forecast(location)
        report: dict[str, Any] = {
            "z": location.zip_code,
            "l": f"{location.city}, {location.state}",
        }
        temperature = number_or_none(current.get("temperature_2m"))
        if temperature is not None:
            report["t"] = round(temperature)
        apparent = number_or_none(current.get("apparent_temperature"))
        if apparent is not None:
            report["i"] = round(apparent)
        report["c"] = open_meteo_weather_description(current.get("weather_code"))
        humidity = number_or_none(current.get("relative_humidity_2m"))
        if humidity is not None:
            report["h"] = round(humidity)
        wind = open_meteo_wind(current)
        if wind:
            report["w"] = wind
        return report

    async def weather_api_all(self, zip_code: str) -> dict[str, Any]:
        """Return the curated Open-Meteo data set used by the mesh API."""
        location = await self.resolve_zip(zip_code)
        conditions, periods = await self._forecast(location)
        current = open_meteo_current_data(conditions)
        now = datetime.now(tz=ZoneInfo("UTC"))
        hourly_data = [
            open_meteo_hourly_data(period, api_minutes_from(now, period.get("time")))
            for period in periods
        ]
        return {
            "k": "w",
            "z": location.zip_code,
            "g": int(now.timestamp()),
            "n": current,
            "h": hourly_data,
            "a": [],
        }

    async def _forecast(
        self, location: Location
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        data = await self._get_json(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": f"{location.latitude:.4f}",
                "longitude": f"{location.longitude:.4f}",
                "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m,wind_direction_10m",
                "hourly": "temperature_2m,weather_code,wind_speed_10m,wind_direction_10m,precipitation_probability",
                "forecast_hours": "5",
                "temperature_unit": "fahrenheit",
                "wind_speed_unit": "mph",
                "timeformat": "unixtime",
            },
        )
        current = data.get("current")
        hourly = data.get("hourly")
        if not isinstance(current, dict) or not isinstance(hourly, dict):
            raise WeatherError("weather service returned invalid data")
        times = hourly.get("time")
        if not isinstance(times, list):
            raise WeatherError("weather service returned invalid data")
        fields = (
            "temperature_2m",
            "weather_code",
            "wind_speed_10m",
            "wind_direction_10m",
            "precipitation_probability",
        )
        periods: list[dict[str, Any]] = []
        for index, timestamp in enumerate(times[:5]):
            period = {"time": timestamp}
            for field in fields:
                values = hourly.get(field)
                if isinstance(values, list) and index < len(values):
                    period[field] = values[index]
            periods.append(period)
        return current, periods


class WeatherBot:
    def __init__(self, config: BotConfig, weather: Optional[WeatherService] = None,
                 radar: Optional[RadarService] = None,
                 fishing: Optional[FishingService] = None,
                 analyzer: Optional[AnalyzerClient] = None) -> None:
        self.config = config
        self._owns_analyzer = analyzer is None
        self.analyzer = analyzer or AnalyzerClient(config.noaa_user_agent)
        self._owns_weather = weather is None
        self.weather = weather or WeatherService(
            config.noaa_user_agent, timeout=config.http_timeout_seconds
        )
        self._owns_radar = radar is None
        self.radar = radar or RadarService(
            config.noaa_user_agent, timeout=max(30.0, config.http_timeout_seconds)
        )
        self._owns_fishing = fishing is None
        self.fishing = fishing or FishingService(
            config.noaa_user_agent, timeout=config.http_timeout_seconds
        )
        self._advertised = False
        self._contacts: dict[str, dict[str, Any]] = {}
        self._bot_coordinates: Optional[tuple[float, float]] = None
        self._raw_channel_paths: deque[RawChannelMetadata] = deque(
            maxlen=RAW_PATH_CACHE_LIMIT
        )
        self._mesh_lock = asyncio.Lock()
        self._recent_acks: deque[str] = deque(maxlen=128)
        self._ack_signal = asyncio.Event()
        self._seen_requests: dict[tuple, float] = {}
        (
            self._seen_alerts,
            self._report_subscriptions,
            self._reported_alerts,
            self._user_settings,
        ) = self._load_state()

    async def run_forever(self) -> None:
        try:
            while True:
                mesh = None
                try:
                    LOG.info(
                        "Connecting to openHop companion at %s:%d",
                        self.config.repeater_host,
                        self.config.repeater_port,
                    )
                    mesh = await MeshCore.create_tcp(
                        self.config.repeater_host,
                        self.config.repeater_port,
                    )
                    if mesh is None:
                        raise MeshError("companion did not complete MeshCore startup")
                    await self._serve_connection(mesh)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOG.error("Bot connection cycle failed: %s", exc)
                finally:
                    if mesh is not None:
                        try:
                            await mesh.disconnect()
                        except Exception as exc:
                            LOG.debug("Error while closing companion connection: %s", exc)

                LOG.info("Reconnecting in %.1f seconds", self.config.reconnect_seconds)
                await asyncio.sleep(self.config.reconnect_seconds)
        finally:
            if self._owns_weather:
                await self.weather.close()
            if self._owns_radar:
                await self.radar.close()
            if self._owns_fishing:
                await self.fishing.close()
            if self._owns_analyzer:
                await self.analyzer.close()

    async def _serve_connection(self, mesh: Any) -> None:
        self._raw_channel_paths.clear()
        disconnected = asyncio.Event()

        def remember_ack(event: Any) -> None:
            code = str((event.payload or {}).get("code") or event.attributes.get("code") or "")
            if code:
                self._recent_acks.append(code.lower())
                self._ack_signal.set()

        def mark_disconnected(event: Any) -> None:
            payload = event.payload or {}
            reason = payload.get("reason") if isinstance(payload, dict) else payload
            LOG.warning("Companion connection disconnected: %s", reason or "unknown")
            disconnected.set()

        async def handle_dm(event: Any) -> None:
            payload = event.payload or {}
            message = InboundMessage(
                    text=str(payload.get("text") or ""),
                    sender_prefix=str(payload.get("pubkey_prefix") or "").lower(),
                    path=str(payload.get("path") or "") or None,
                    path_len=integer_or_none(payload.get("path_len")),
                    path_hash_mode=integer_or_none(payload.get("path_hash_mode")),
                    region=region_or_none(payload),
                    sender_timestamp=integer_or_none(payload.get("sender_timestamp")),
                    received_at=datetime.now(tz=ZoneInfo("UTC")),
                )
            await self._safe_handle_message(
                mesh,
                replace(message, approx_direct_miles=self._direct_distance_miles(message)),
            )

        async def handle_channel(event: Any) -> None:
            payload = event.payload or {}
            message = InboundMessage(
                    text=str(payload.get("text") or ""),
                    channel_index=int(payload.get("channel_idx", -1)),
                    path=str(payload.get("path") or "") or None,
                    path_len=integer_or_none(payload.get("path_len")),
                    path_hash_mode=integer_or_none(payload.get("path_hash_mode")),
                    region=region_or_none(payload),
                    message_type=route_type_or_none(payload),
                    sender_timestamp=integer_or_none(payload.get("sender_timestamp")),
                    received_at=datetime.now(tz=ZoneInfo("UTC")),
                )
            await self._safe_handle_message(mesh, self._attach_raw_channel_path(message))

        async def remember_raw_channel_path(event: Any) -> None:
            self._remember_raw_channel_event(event.payload or {})

        async def drain_waiting(_event: Any) -> None:
            try:
                await self._drain_messages(mesh)
            except Exception as exc:
                LOG.error("Could not fetch queued mesh messages: %s", exc)

        subscriptions = [
            mesh.subscribe(EventType.ACK, remember_ack),
            mesh.subscribe(EventType.DISCONNECTED, mark_disconnected),
            mesh.subscribe(EventType.CONTACT_MSG_RECV, handle_dm),
            mesh.subscribe(EventType.RX_LOG_DATA, remember_raw_channel_path),
            mesh.subscribe(
                EventType.CHANNEL_MSG_RECV,
                handle_channel,
                attribute_filters={"channel_idx": self.config.weather_channel_index},
            ),
            mesh.subscribe(EventType.MESSAGES_WAITING, drain_waiting),
        ]
        for channel_index in (
            self.config.api_channel_index,
            self.config.test_channel_index,
            self.config.fishing_channel_index,
        ):
            if channel_index is None:
                continue
            subscriptions.append(
                mesh.subscribe(
                    EventType.CHANNEL_MSG_RECV,
                    handle_channel,
                    attribute_filters={"channel_idx": channel_index},
                )
            )
        alert_task: Optional[asyncio.Task[Any]] = None
        message_poll_task: Optional[asyncio.Task[Any]] = None
        try:
            await self._prepare_mesh(mesh)
            await self._drain_messages(mesh)
            message_poll_task = asyncio.create_task(
                self._message_poll_loop(mesh, disconnected),
                name="weatherbot-message-poll",
            )
            alert_task = asyncio.create_task(
                self._alert_loop(mesh), name="weatherbot-alerts"
            )
            await disconnected.wait()
        finally:
            for task in (message_poll_task, alert_task):
                if task is None:
                    continue
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            for subscription in subscriptions:
                mesh.unsubscribe(subscription)

    async def _prepare_mesh(self, mesh: Any) -> None:
        async with self._mesh_lock:
            self._bot_coordinates = coordinates_or_none(
                getattr(mesh, "self_info", {}) or {}
            ) or coordinates_or_none({
                "adv_lat": self.config.bot_latitude, "adv_lon": self.config.bot_longitude,
            })
            if self._bot_coordinates is None:
                LOG.warning(
                    "Bot location unknown: set a location on the companion or "
                    "bot_latitude/bot_longitude in config.json for distance lines"
                )
            self._require_event(
                await mesh.commands.set_name(self.config.bot_name),
                EventType.OK,
                "setting the bot name",
            )
            self._require_event(
                await mesh.commands.set_path_hash_mode(1),
                EventType.OK,
                "setting two-byte path hashes",
            )
            path_hash_mode = await mesh.commands.get_path_hash_mode()
            if path_hash_mode != 1:
                raise MeshError(
                    "verifying two-byte path hashes failed: "
                    f"companion reported mode {path_hash_mode!r}, expected 1"
                )
            LOG.info("Companion path hash mode set to 1 (two bytes per hop)")
            # Probe both modes before any application messages can be sent.
            for api in (False, True):
                async with self._flood_scope_unlocked(mesh, api=api):
                    pass
            if not self.config.region_codes:
                LOG.info("Region codes are disabled: accepting and sending unscoped")
            elif self.config.fishing_channel_index is not None:
                async with self._flood_scope_unlocked(
                    mesh, region=self.config.fishing_region
                ):
                    pass
            if self.config.weather_channel_key:
                secret = decode_channel_key(self.config.weather_channel_key)
                self._require_event(
                    await mesh.commands.set_channel(
                        self.config.weather_channel_index,
                        self.config.weather_channel_name,
                        secret,
                    ),
                    EventType.OK,
                    "configuring #Weather",
                )
            if self.config.api_channel_key:
                secret = decode_channel_key(self.config.api_channel_key)
                self._require_event(
                    await mesh.commands.set_channel(
                        self.config.api_channel_index,
                        self.config.api_channel_name,
                        secret,
                    ),
                    EventType.OK,
                    "configuring the API channel",
                )

            channel = self._require_event(
                await mesh.commands.get_channel(self.config.weather_channel_index),
                EventType.CHANNEL_INFO,
                "reading #Weather",
            )
            actual = str(channel.payload.get("channel_name") or "").lstrip("#")
            expected = self.config.weather_channel_name.lstrip("#")
            if actual.casefold() != expected.casefold():
                raise MeshError(
                    f"channel {self.config.weather_channel_index} is "
                    f"{actual or 'unconfigured'!r}, not {expected!r}"
                )

            api_channel = self._require_event(
                await mesh.commands.get_channel(self.config.api_channel_index),
                EventType.CHANNEL_INFO,
                "reading the API channel",
            )
            actual_api = str(api_channel.payload.get("channel_name") or "").lstrip("#")
            expected_api = self.config.api_channel_name.lstrip("#")
            if actual_api.casefold() != expected_api.casefold():
                raise MeshError(
                    f"channel {self.config.api_channel_index} is "
                    f"{actual_api or 'unconfigured'!r}, not {expected_api!r}"
                )

            test_channel = self._require_event(
                await mesh.commands.get_channel(self.config.test_channel_index),
                EventType.CHANNEL_INFO,
                "reading #test",
            )
            actual_test = str(test_channel.payload.get("channel_name") or "").lstrip("#")
            expected_test = self.config.test_channel_name.lstrip("#")
            if actual_test.casefold() != expected_test.casefold():
                raise MeshError(
                    f"channel {self.config.test_channel_index} is "
                    f"{actual_test or 'unconfigured'!r}, not {expected_test!r}"
                )

            if self.config.fishing_channel_index is not None:
                await self._ensure_fishing_channel_unlocked(mesh)

            # MeshCore otherwise keeps RF logs encrypted and exposes only the
            # companion's hop count.  With the verified channel keys loaded,
            # it can correlate raw channel packets with delivered messages.
            mesh.set_decrypt_channel_logs(True)

            await self._refresh_contacts_unlocked(mesh)
            if not self._advertised:
                self._require_event(
                    await mesh.commands.send_advert(flood=True),
                    EventType.OK,
                    "advertising the bot",
                )
                self._advertised = True
        LOG.info("Weather bot is ready on #%s; API channel #%s", actual, actual_api)
        if self.config.fishing_channel_index is None:
            LOG.info("#fishing is disabled (set fishing_channel_index to enable it)")
        else:
            LOG.info(
                "#fishing is ready on channel %d (requires region %s)",
                self.config.fishing_channel_index,
                self.config.fishing_region if self.config.region_codes else "none",
            )

    async def _ensure_fishing_channel_unlocked(self, mesh: Any) -> None:
        """Add #fishing to the companion if needed, then verify it.

        Without a configured key the channel is a public hashtag channel, whose
        key MeshCore derives from SHA256("#fishing").  An empty slot is filled
        automatically; a slot holding a different channel is never overwritten.
        """
        index = self.config.fishing_channel_index
        expected = self.config.fishing_channel_name.lstrip("#")

        async def read() -> str:
            channel = self._require_event(
                await mesh.commands.get_channel(index),
                EventType.CHANNEL_INFO,
                "reading #fishing",
            )
            return str(channel.payload.get("channel_name") or "").lstrip("#")

        if self.config.fishing_channel_key:
            name, secret = expected, decode_channel_key(self.config.fishing_channel_key)
        else:
            actual = await read()
            if actual.casefold() == expected.casefold():
                return
            if actual:
                raise MeshError(
                    f"channel {index} is {actual!r}, not {expected!r}; "
                    "choose a free fishing_channel_index"
                )
            name, secret = f"#{expected}", None
        self._require_event(
            await mesh.commands.set_channel(index, name, secret),
            EventType.OK,
            "configuring #fishing",
        )
        actual = await read()
        if actual.casefold() != expected.casefold():
            raise MeshError(
                f"channel {index} is {actual or 'unconfigured'!r} after setup, "
                f"not {expected!r}"
            )
        LOG.info("Configured channel %d as #%s", index, expected)

    def _channel_region(self, channel_index: Optional[int]) -> Optional[str]:
        """Return the region a channel's commands must carry; None means exempt."""
        if channel_index is None or not self.config.region_codes:
            return None
        if channel_index == self.config.fishing_channel_index:
            return self.config.fishing_region
        if channel_index in (
            self.config.weather_channel_index, self.config.test_channel_index
        ):
            return REGION
        return None

    def _remember_raw_channel_event(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        name = str(payload.get("chan_name") or "").lstrip("#").casefold()
        channels = {
            self.config.weather_channel_name.casefold(): self.config.weather_channel_index,
            self.config.test_channel_name.casefold(): self.config.test_channel_index,
        }
        if self.config.fishing_channel_index is not None:
            channels[self.config.fishing_channel_name.casefold()] = (
                self.config.fishing_channel_index
            )
        index = channels.get(name)
        timestamp = integer_or_none(payload.get("sender_timestamp"))
        text = payload.get("message")
        hash_size = integer_or_none(payload.get("path_hash_size"))
        if index is None or timestamp is None or not isinstance(text, str) or not text:
            return
        if hash_size not in (1, 2, 3):
            return
        self._remember_raw_channel_path(
            timestamp, text, str(payload.get("path") or ""), hash_size - 1,
            route_type_or_none(payload), channel_index=index,
            required_region_match=raw_region_match(
                payload, self._channel_region(index) or REGION
            ),
            packet_hash=meshcore_packet_hash(payload.get("payload")),
        )

    def _remember_raw_channel_path(
        self,
        sender_timestamp: int,
        text: str,
        path: str,
        path_hash_mode: int,
        message_type: Optional[str] = None,
        *,
        channel_index: int,
        required_region_match: Optional[bool] = None,
        packet_hash: Optional[str] = None,
    ) -> None:
        now = time.monotonic()
        self._raw_channel_paths = deque(
            (item for item in self._raw_channel_paths
             if item.received >= now - RAW_PATH_CACHE_SECONDS),
            maxlen=RAW_PATH_CACHE_LIMIT,
        )
        self._raw_channel_paths.append(RawChannelMetadata(
            now, channel_index, sender_timestamp, text, path,
            path_hash_mode, message_type, required_region_match, packet_hash,
        ))

    def _attach_raw_channel_path(self, message: InboundMessage) -> InboundMessage:
        """Match channel, timestamp and full sender-prefixed text; never guess DMs."""
        if not message.is_channel or message.sender_timestamp is None:
            return message
        now = time.monotonic()
        self._raw_channel_paths = deque(
            (item for item in self._raw_channel_paths
             if item.received >= now - RAW_PATH_CACHE_SECONDS),
            maxlen=RAW_PATH_CACHE_LIMIT,
        )
        matches = [item for item in self._raw_channel_paths
                   if item.channel_index == message.channel_index
                   and item.timestamp == message.sender_timestamp
                   and item.text == message.text]
        if not matches:
            return message
        # Keep metadata for duplicate deliveries; conflicting observations are unknown.
        match = matches[-1]
        statuses = {item.required_region_match for item in matches}
        status = match.required_region_match if len(statuses) == 1 else None
        region = message.region
        if status is not None:
            region = self._channel_region(message.channel_index) if status else None
        if len(statuses) > 1:
            region = None
        return replace(
            message, path=match.path, path_hash_mode=match.path_hash_mode,
            message_type=match.message_type or message.message_type,
            required_region_match=status, region=region,
            packet_hash=match.packet_hash or message.packet_hash,
        )

    def _direct_distance_miles(self, message: InboundMessage) -> Optional[float]:
        if not message.sender_prefix or self._bot_coordinates is None:
            return None
        contact = self._contacts.get(message.sender_prefix[:12].lower())
        sender_coordinates = coordinates_or_none(contact or {})
        if sender_coordinates is None:
            return None
        return haversine_miles(self._bot_coordinates, sender_coordinates)

    async def _drain_messages(self, mesh: Any) -> None:
        async with self._mesh_lock:
            while mesh.connection_manager.is_connected:
                result = await mesh.commands.get_msg()
                if result.type == EventType.NO_MORE_MSGS:
                    return
                if result.type == EventType.ERROR:
                    raise MeshError(
                        "fetching queued messages failed: "
                        + str((result.payload or {}).get("reason") or result.payload)
                    )
                if result.type not in (
                    EventType.CONTACT_MSG_RECV,
                    EventType.CHANNEL_MSG_RECV,
                ):
                    raise MeshError(f"unexpected queued-message response: {result.type}")

    async def _message_poll_loop(self, mesh: Any, disconnected: asyncio.Event) -> None:
        """Periodically issue CMD_SYNC_NEXT_MESSAGE for companions without wake pushes."""
        while not disconnected.is_set():
            try:
                await asyncio.wait_for(
                    disconnected.wait(), timeout=self.config.message_poll_seconds
                )
                return
            except asyncio.TimeoutError:
                pass
            try:
                await self._drain_messages(mesh)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning("Companion message sync failed: %s", exc)

    async def _safe_handle_message(self, mesh: Any, message: InboundMessage) -> None:
        try:
            command = command_text(message.text, message.is_channel)
            LOG.debug(
                "Received %s message%s (%d characters; command=%s)",
                "channel" if message.is_channel else "DM",
                (
                    f" on channel {message.channel_index}"
                    if message.is_channel
                    else f" from {message.sender_prefix[:12]}"
                    if message.sender_prefix
                    else ""
                ),
                len(message.text),
                "yes"
                if (
                    PING_COMMAND.fullmatch(command)
                    or WX_HELP_COMMAND.fullmatch(command)
                    or WX_VERSION_COMMAND.fullmatch(command)
                    or WX_REPORT_COMMAND.fullmatch(command)
                    or WX_COMMAND.fullmatch(command)
                    or FISH_COMMAND.fullmatch(command)
                    or FISH_HELP_COMMAND.fullmatch(command)
                )
                else "no",
            )
            await self.handle_message(mesh, message)
        except Exception as exc:
            LOG.error("Could not handle mesh message: %s", exc)

    def _request_key(self, message: InboundMessage) -> Optional[tuple]:
        """Return a stable identity for one received packet, if MeshCore supplied it."""
        if message.sender_timestamp is None:
            return None
        text_digest = hashlib.sha256(message.text.encode("utf-8")).hexdigest()
        if message.is_channel:
            if message.channel_index is None:
                return None
            return ("channel", message.channel_index, message.sender_timestamp, text_digest)
        if not message.sender_prefix:
            return None
        return ("dm", message.sender_prefix[:12], message.sender_timestamp, text_digest)

    def _note_seen(self, request_key: tuple) -> None:
        self._seen_requests = {
            key: expiry
            for key, expiry in self._seen_requests.items()
            if expiry > time.monotonic()
        }
        self._seen_requests[request_key] = time.monotonic() + self.config.request_dedup_seconds

    def _is_seen(self, request_key: tuple) -> bool:
        expiry = self._seen_requests.get(request_key)
        return expiry is not None and expiry > time.monotonic()

    async def handle_message(self, mesh: Any, message: InboundMessage) -> bool:
        if message.is_channel and message.channel_index not in (
            self.config.weather_channel_index,
            self.config.api_channel_index,
            self.config.test_channel_index,
            self.config.fishing_channel_index,
        ):
            return False
        region = self._channel_region(message.channel_index)
        if region is not None and not has_required_region(message, region):
            if BOT_COMMAND_WORD.match(command_text(message.text, True)):
                # Say why for whoever runs the bot; only #fishing tells the sender.
                LOG.info(
                    "Ignoring command on channel %d: region %s, requires %s",
                    message.channel_index,
                    "unverified" if message.required_region_match is None
                    and not message.region else
                    "mismatch" if message.required_region_match is False
                    else repr(message.region),
                    region,
                )
                if message.channel_index == self.config.fishing_channel_index:
                    return await self._reply_region_required(mesh, message, region)
            return False
        if not has_required_path_hash(message):
            if not BOT_COMMAND_WORD.match(command_text(message.text, message.is_channel)):
                return False
            LOG.info(
                "Ignoring command %s: 1-byte path hashes, requires 2+",
                f"on channel {message.channel_index}" if message.is_channel
                else f"from {(message.sender_prefix or 'unknown')[:12]}",
            )
            if message.is_channel and message.channel_index == self.config.api_channel_index:
                # A plain-text hint would confuse JSON/API v2 clients.
                return True
            return await self._reply_path_hash_required(mesh, message)
        command = command_text(message.text, message.is_channel)
        # Explicit opt-in only; the original message remains the deduplication key.
        if re.search(r"\s+api2\s*$", command, re.IGNORECASE):
            if message.is_channel and message.channel_index != self.config.api_channel_index:
                return False
            command = re.sub(r"\s+api2\s*$", "", command, flags=re.IGNORECASE).strip()
            message = replace(message, api_version=2)
            if re.fullmatch(r"ping", command, re.IGNORECASE):
                command = "ping json"
            else:
                if re.fullmatch(r"bot|wx\s+help", command, re.IGNORECASE):
                    await self._reply_v2(mesh, message, {
                        "type": "discovery", "cmd": 255,
                        "lim": [140, api_v2.MAX_PARTS], "u": ["F", "mph", "%"],
                    })
                    return True
                match = re.fullmatch(r"wx\s+(\d{5})(?:-\d{4})?\s+all", command, re.IGNORECASE)
                if match:
                    key = self._request_key(message)
                    if key is not None:
                        if self._is_seen(key):
                            return True
                        self._note_seen(key)
                    try:
                        data, clipped = _compact_api_object(await self.weather.weather_api_all(match.group(1)))
                        if clipped:
                            data["x"] = True
                    except WeatherError as exc:
                        data = {"type": "error", "command": "wx", "zip_code": match.group(1),
                                "error": api_error_code(exc)}
                    await self._reply_v2(mesh, message, data)
                    return True
                if re.match(r"wx\s+radar(?:\s|$)", command, re.IGNORECASE):
                    try:
                        radar_request = parse_radar_request(command)
                        if radar_request is None:
                            raise RadarError("invalid radar request", 5)
                        key = self._request_key(message)
                        if key is not None:
                            if self._is_seen(key):
                                return True
                            self._note_seen(key)
                        data = await self.radar.snapshot(*radar_request)
                    except RadarError as exc:
                        data = {"type": "error", "command": "radar", "error": exc.code}
                    await self._reply_v2(mesh, message, data)
                    return True
                if not re.fullmatch(r"wx\s+(?:\d{5}(?:-\d{4})?|version|report\s+(?:\d{5}(?:-\d{4})?|stop))", command, re.IGNORECASE):
                    await self._reply_v2(mesh, message, {"type": "error", "command": "api2", "error": 5})
                    return True
                command += " json"
        ping_match = PING_COMMAND.fullmatch(command)
        if ping_match:
            if message.is_channel:
                expected_channel = (
                    self.config.api_channel_index
                    if message.api_version == 2
                    else self.config.test_channel_index
                )
                if message.channel_index != expected_channel:
                    return False
            modifier = (ping_match.group(1) or "").lower()
            if modifier == "json":
                response: str | dict[str, Any] = ping_response_data(message)
            else:
                message = await self._with_ping_sender_name(mesh, message)
                message = await self._with_route_distance(message)
                response = format_ping_response(message, link=modifier == "link")
            await self._reply(mesh, message, response)
            return True

        bot_api_match = BOT_API_COMMAND.fullmatch(command)
        if bot_api_match:
            if message.is_channel and message.channel_index != self.config.api_channel_index:
                return False
            await self._reply_api(mesh, message, api_discovery_parts())
            return True

        all_api_match = WX_ALL_API_COMMAND.fullmatch(command)
        if all_api_match:
            if message.is_channel and message.channel_index != self.config.api_channel_index:
                return False
            zip_code = all_api_match.group(1)
            request_key = self._request_key(message)
            if request_key is not None:
                if self._is_seen(request_key):
                    LOG.info("Ignoring duplicate API weather request for %s", zip_code)
                    return True
                self._note_seen(request_key)
            try:
                await self._reply_api(mesh, message, api_weather_parts(await self.weather.weather_api_all(zip_code)))
            except WeatherError as exc:
                await self._reply_api(
                    mesh,
                    message,
                    [{"k": "e", "c": 1, "z": zip_code, "e": api_error_code(exc)}],
                )
            return True

        if message.api_version != 2 and (
            not message.is_channel
            or message.channel_index == self.config.fishing_channel_index
        ):
            if FISH_HELP_COMMAND.fullmatch(command):
                await self._reply(mesh, message, FISH_HELP_TEXT)
                return True
            fish_match = FISH_COMMAND.fullmatch(command)
            if fish_match:
                await self._handle_fish(mesh, message, fish_match)
                return True

        if message.is_channel:
            expected_channel = (
                self.config.api_channel_index
                if message.api_version == 2
                else self.config.weather_channel_index
            )
            if message.channel_index != expected_channel:
                return False
        help_match = WX_HELP_COMMAND.fullmatch(command)
        if help_match:
            response: str | dict[str, Any] = (
                help_response_data() if help_match.group(1) else HELP_TEXT
            )
            await self._reply(mesh, message, response)
            return True

        version_match = WX_VERSION_COMMAND.fullmatch(command)
        if version_match:
            version = git_commit()
            response = {"type": "version", "git_commit": version} if version_match.group(1) else f"Gulf Coast Mesh Bot version: {version}"
            await self._reply(mesh, message, response)
            return True

        report_match = WX_REPORT_COMMAND.fullmatch(command)
        if report_match:
            if message.is_channel:
                response: str | dict[str, Any] = (
                    {
                        "type": "error",
                        "command": "wx report",
                        "error": "run this command in a DM",
                    }
                    if report_match.group(3)
                    else "Please run wx report ZIPCODE or wx report stop in a DM."
                )
                await self._reply(mesh, message, response)
                return True
            if not message.sender_prefix:
                raise MeshError("a queued DM did not include its sender key prefix")
            requested = report_match.group(1).casefold()
            wants_json = bool(report_match.group(3))
            prefix = message.sender_prefix[:12].lower()
            if requested == "stop":
                removed = self._report_subscriptions.pop(prefix, [])
                self._reported_alerts.pop(prefix, None)
                self._save_state()
                reply: str | dict[str, Any] = (
                    {"type": "report", "status": "stopped", "zip_codes": removed}
                    if wants_json
                    else (
                        "WX reports stopped."
                        if removed
                        else "You do not have any active WX reports."
                    )
                )
            else:
                zip_code = normalize_zip(requested)
                subscriptions = self._report_subscriptions.setdefault(prefix, [])
                if zip_code not in subscriptions:
                    subscriptions.append(zip_code)
                    subscriptions.sort()
                    self._save_state()
                reply = (
                    {
                        "type": "report",
                        "status": "enabled",
                        "zip_code": zip_code,
                        "stop_command": "wx report stop",
                    }
                    if wants_json
                    else f"WX reports enabled for {zip_code}. {REPORT_STOP_TEXT}"
                )
            await self._reply(mesh, message, reply)
            return True

        settings_match = WX_SETTINGS_COMMAND.fullmatch(command)
        if settings_match:
            await self._reply(mesh, message, await self._handle_settings(mesh, message, settings_match))
            return True

        request = parse_wx_request(command)
        default_match = None if request else WX_DEFAULT_COMMAND.fullmatch(command)
        prefs: dict[str, str] = {}
        if message.api_version != 2 and (request or default_match):
            # Only a bare `wx` justifies asking the companion for fresh contacts.
            prefix = await self._settings_prefix(
                mesh, message, refresh=default_match is not None
            )
            if prefix is not None:
                prefs = self._user_settings.get(prefix, {})
        if request is None:
            if default_match is None or message.api_version == 2:
                return False
            if "zip" not in prefs:
                await self._reply(mesh, message, DEFAULT_ZIP_HINT)
                return True
            request = (prefs["zip"], bool(default_match.group(1)))
        zip_code, wants_json = request
        unit = prefs.get("temp", "F")

        request_key = self._request_key(message)
        if request_key is not None:
            if self._is_seen(request_key):
                LOG.info(
                    "Ignoring duplicate %s request for %s (retry or repeated packet)",
                    "channel" if message.is_channel else "DM",
                    zip_code,
                )
                return True
            self._note_seen(request_key)

        LOG.info(
            "Weather request for %s via %s",
            zip_code,
            "channel" if message.is_channel else "DM",
        )
        try:
            report: str | dict[str, Any] = (
                await self.weather.weather_json(zip_code)
                if wants_json
                else await self.weather.weather_report(zip_code, unit=unit)
            )
        except WeatherError as exc:
            report = (
                {"type": "error", "command": "wx", "zip_code": zip_code, "error": str(exc)}
                if wants_json
                else f"WX {zip_code}: lookup failed: {exc}."
            )

        await self._reply(mesh, message, report)
        return True

    async def _settings_prefix(
        self, mesh: Any, message: InboundMessage, refresh: bool = True
    ) -> Optional[str]:
        """Key a sender's settings: DM key prefix, or a unique contact name match."""
        if not message.is_channel:
            return message.sender_prefix[:12].lower() if message.sender_prefix else None
        if ": " not in message.text:
            return None
        name = message.text.split(": ", 1)[0].strip().casefold()
        if not name:
            return None

        def matches() -> list[str]:
            return [
                prefix for prefix, contact in self._contacts.items()
                if str(contact.get("adv_name") or "").strip().casefold() == name
            ]

        found = matches()
        if not found and refresh:
            try:
                async with self._mesh_lock:
                    await self._refresh_contacts_unlocked(mesh)
            except MeshError as exc:
                LOG.warning("Could not refresh contacts for settings lookup: %s", exc)
                return None
            found = matches()
        return found[0] if len(found) == 1 else None

    async def _handle_settings(
        self, mesh: Any, message: InboundMessage, match: re.Match[str]
    ) -> str:
        prefix = await self._settings_prefix(mesh, message)
        if prefix is None:
            return SETTINGS_UNKNOWN_SENDER
        if match.group(4):
            removed = self._user_settings.pop(prefix, None)
            if removed:
                self._save_state()
            return "WX settings cleared." if removed else "You have no WX settings."
        if match.group(1):
            field = match.group(2).casefold()
            value = match.group(3)
            entry = dict(self._user_settings.get(prefix, {}))
            if field == "temp":
                unit = value.upper().lstrip("°")
                if unit not in ("C", "F"):
                    return "Temperature must be C or F: wx settings set temp C"
                entry["temp"] = unit
                reply = f"Temperature will show in °{unit}."
            else:
                if not re.fullmatch(r"\d{5}(?:-\d{4})?", value):
                    return "ZIP must be 5 digits: wx settings set defaultzip ZIPCODE"
                try:
                    location = await self.weather.resolve_zip(normalize_zip(value))
                except WeatherError as exc:
                    return f"Could not set default ZIP: {exc}."
                entry["zip"] = location.zip_code
                reply = (
                    f"Default ZIP set to {location.zip_code} "
                    f"({location.city}, {location.state}). Send wx for weather."
                )
            self._user_settings[prefix] = entry
            self._save_state()
            return reply
        entry = self._user_settings.get(prefix, {})
        return (
            f"Your WX settings: temp °{entry.get('temp', 'F')}, "
            f"default ZIP {entry.get('zip', 'none')}"
        )

    async def _handle_fish(
        self, mesh: Any, message: InboundMessage, match: re.Match[str]
    ) -> None:
        kind = (match.group(1) or "summary").lower()
        kind = "tides" if kind == "tide" else kind
        zip_code = match.group(2)
        request_key = self._request_key(message)
        if request_key is not None:
            if self._is_seen(request_key):
                LOG.info("Ignoring duplicate fishing request for %s", zip_code)
                return
            self._note_seen(request_key)
        LOG.info(
            "Fishing %s request for %s via %s",
            kind, zip_code, "channel" if message.is_channel else "DM",
        )
        try:
            location = await self.weather.resolve_zip(zip_code)
            label = fishing_label(location)
            report = await getattr(self.fishing, kind)(
                location.latitude, location.longitude, label
            )
        except (WeatherError, FishingError) as exc:
            report = f"FISH {zip_code}: lookup failed: {exc}."
        await self._reply(mesh, message, report)

    async def _reply_region_required(
        self, mesh: Any, message: InboundMessage, region: str
    ) -> bool:
        """Tell a #fishing sender which region code their command needs."""
        request_key = self._request_key(message)
        if request_key is not None:
            if self._is_seen(request_key):
                return True
            self._note_seen(request_key)
        # Use the bot's usual scope: the sender is not on the required one yet.
        await self.send_channel(
            mesh, REGION_REQUIRED_TEXT.format(region=region),
            message.channel_index, region=REGION,
        )
        return True

    async def _reply_path_hash_required(
        self, mesh: Any, message: InboundMessage
    ) -> bool:
        """Tell a 1-byte-hash sender to switch to 2-byte path hashes."""
        request_key = self._request_key(message)
        if request_key is not None:
            if self._is_seen(request_key):
                return True
            self._note_seen(request_key)
        await self._reply(mesh, message, PATH_HASH_REQUIRED_TEXT)
        return True

    async def _reply(
        self, mesh: Any, message: InboundMessage, response: str | dict[str, Any]
    ) -> None:
        if message.api_version == 2:
            if not isinstance(response, dict):
                raise MeshError("API v2 requires a structured response")
            data = dict(response)
            if "type" not in data:
                data["type"] = "current"
            if data.get("type") == "error":
                data["error"] = (4 if data.get("command") == "wx report"
                                 else api_error_code(WeatherError(str(data.get("error", "")))))
            await self._reply_v2(mesh, message, data)
            return
        if not message.is_channel:
            if not message.sender_prefix:
                raise MeshError("a queued DM did not include its sender key prefix")
            if not await self._has_contact(mesh, message.sender_prefix):
                response = (
                    {**response, "delivery_warning": UNKNOWN_SENDER_NOTICE}
                    if isinstance(response, dict)
                    else f"{response}\n\n{UNKNOWN_SENDER_NOTICE}"
                )
        chunks = (
            split_mesh_json(response)
            if isinstance(response, dict)
            else split_mesh_text(response)
        )
        if message.is_channel:
            for chunk in chunks:
                await self.send_channel(mesh, chunk, message.channel_index)
            return
        if not message.sender_prefix:
            raise MeshError("a queued DM did not include its sender key prefix")
        for chunk in chunks:
            LOG.debug("Sending DM chunk (%d bytes) to %s", len(chunk.encode("utf-8")), message.sender_prefix[:12])
            await self.send_dm_with_fallback(mesh, message.sender_prefix, chunk)

    async def _with_ping_sender_name(
        self, mesh: Any, message: InboundMessage
    ) -> InboundMessage:
        """Attach a DM sender's advertised name when the companion knows it."""
        if message.is_channel or not message.sender_prefix:
            return message
        contact = await self._find_contact_unlocked(mesh, message.sender_prefix)
        if contact is None:
            return message
        name = str(contact.get("adv_name") or "").strip()
        return replace(message, sender_name=name or None)

    async def _with_route_distance(self, message: InboundMessage) -> InboundMessage:
        """Attach the distance from the first to the last repeater in the path.

        Repeater locations come from companion contacts first, then the analyzer.
        """
        try:
            hops = path_hashes(message)
            if not hops or len(hops) < 2:
                LOG.info("Route distance skipped: fewer than two repeaters in the path")
                return message
            points = [self._contact_coordinates_by_prefix(hop) for hop in hops]
            if None in points and message.packet_hash:
                try:
                    points = await asyncio.wait_for(
                        self._fill_from_analyzer(message.packet_hash, hops, points),
                        ANALYZER_TIMEOUT_SECONDS,
                    )
                except asyncio.TimeoutError:
                    LOG.info("Analyzer lookup timed out for packet %s", message.packet_hash)
            if None in points:
                LOG.info(
                    "Route distance skipped: no unique location for hop(s) %s",
                    ", ".join(hop.upper() for hop, point in zip(hops, points) if point is None),
                )
                return message
            route = [point for point in points if point is not None]
            miles = sum(haversine_miles(a, b) for a, b in zip(route, route[1:]))
            return replace(message, route_miles=miles)
        except Exception:
            LOG.exception("Could not compute route distance")
            return message

    async def _fill_from_analyzer(
        self,
        packet_hash: str,
        hops: list[str],
        points: list[Optional[tuple[float, float]]],
    ) -> list[Optional[tuple[float, float]]]:
        points = list(points)
        keys = await self.analyzer.path_keys(packet_hash)
        if keys is None:  # The analyzer may not have ingested it yet.
            await asyncio.sleep(ANALYZER_RETRY_DELAY_SECONDS)
            keys = await self.analyzer.path_keys(packet_hash)
        keys = keys or {}
        missing = [i for i, point in enumerate(points) if point is None]
        # Hops only the bot heard aren't in the packet record; try the key prefix.
        found = await asyncio.gather(*(
            self.analyzer.node_coordinates(keys[hops[i]]) if hops[i] in keys
            else self.analyzer.coordinates_by_prefix(hops[i])
            for i in missing
        ))
        for index, coordinates in zip(missing, found):
            points[index] = coordinates
        return points

    def _contact_coordinates_by_prefix(self, prefix: str) -> Optional[tuple[float, float]]:
        """Coordinates of the one contact whose key starts with a path ID."""
        matches = {
            str(contact.get("public_key")).lower(): contact
            for key, contact in self._contacts.items() if key.startswith(prefix)
        }
        if len(matches) != 1:
            return None
        return coordinates_or_none(next(iter(matches.values())))

    async def _reply_v2(self, mesh: Any, message: InboundMessage, data: dict[str, Any]) -> None:
        flood_warning = False
        if not message.is_channel:
            if not message.sender_prefix:
                raise MeshError("a queued DM did not include its sender key prefix")
            flood_warning = not await self._has_contact(mesh, message.sender_prefix)
        try:
            chunks = api_v2.encode(data, flood_warning=flood_warning)
        except (ValueError, TypeError, KeyError, OverflowError):
            LOG.exception("Could not encode API v2 response")
            chunks = api_v2.encode({"type": "error", "command": "api2", "error": 3},
                                   flood_warning=flood_warning)
        for chunk in chunks:
            if message.is_channel:
                await self.send_channel(mesh, chunk, message.channel_index, api=True)
            else:
                await self.send_dm_with_fallback(mesh, message.sender_prefix, chunk, api=True)

    async def _reply_api(
        self, mesh: Any, message: InboundMessage, parts: list[dict[str, Any]]
    ) -> None:
        """Send API v1 fragments, each of which is a complete JSON document."""
        flood_warning = False
        if not message.is_channel:
            if not message.sender_prefix:
                raise MeshError("a queued DM did not include its sender key prefix")
            flood_warning = not await self._has_contact(mesh, message.sender_prefix)
        chunks = api_mesh_envelopes(parts, flood_warning=flood_warning)
        if message.is_channel:
            for chunk in chunks:
                await self.send_channel(mesh, chunk, message.channel_index, api=True)
            return
        if not message.sender_prefix:
            raise MeshError("a queued DM did not include its sender key prefix")
        for chunk in chunks:
            await self.send_dm_with_fallback(mesh, message.sender_prefix, chunk, api=True)

    def flood_scope(self, *, api: bool = False, region: str = REGION) -> str:
        """Return the outgoing scope; "*" forces unscoped flood delivery."""
        return "*" if api or not self.config.region_codes else f"#{region}"

    @asynccontextmanager
    async def _flood_scope_unlocked(
        self, mesh: Any, *, api: bool = False, region: str = REGION
    ):
        """Select temporary scope while the caller holds the mesh lock."""
        scope = self.flood_scope(api=api, region=region)
        failed = False
        try:
            self._require_event(
                await mesh.commands.set_flood_scope(scope),
                EventType.OK,
                f"selecting outgoing flood scope {scope}",
            )
            yield
        except BaseException:
            failed = True
            raise
        finally:
            try:
                self._require_event(
                    await mesh.commands.set_flood_scope(None),
                    EventType.OK,
                    "clearing outgoing flood scope override",
                )
            except Exception as exc:
                LOG.error("Could not clear outgoing flood scope override: %s", exc)
                if not failed:
                    raise

    async def send_channel(
        self, mesh: Any, text: str, channel_index: Optional[int] = None, *,
        api: bool = False, region: Optional[str] = None,
    ) -> None:
        channel_index = self.config.weather_channel_index if channel_index is None else channel_index
        region = region or self._channel_region(channel_index) or REGION
        async with self._mesh_lock, self._flood_scope_unlocked(mesh, api=api, region=region):
            self._require_event(
                await mesh.commands.send_chan_msg(channel_index, text),
                EventType.OK,
                "sending channel message",
            )

    async def send_dm_with_fallback(
        self, mesh: Any, sender_prefix: str | bytes, text: str, *, api: bool = False
    ) -> bool:
        """Refresh the route from the newest advert path, then retry, then flood."""
        prefix = (
            sender_prefix.hex() if isinstance(sender_prefix, bytes) else sender_prefix
        ).lower()
        timestamp = int(time.time())

        async with self._mesh_lock, self._flood_scope_unlocked(mesh, api=api):
            contact = await self._find_contact_unlocked(mesh, prefix)
            if contact is None:
                result = self._require_event(
                    await mesh.commands.send_msg(
                        prefix, text, timestamp=timestamp, attempt=0
                    ),
                    EventType.MSG_SENT,
                    "flooding a DM to an unknown sender",
                )
                if int(result.payload.get("type", 0)) != 1:
                    raise MeshError("companion did not flood the unknown-sender DM")
                LOG.warning("Flood-sent DM to unknown sender %s", prefix)
                return True
            await self._refresh_path_unlocked(mesh, contact, prefix)
            for attempt in range(self.config.direct_retries + 1):
                result = await mesh.commands.send_msg(
                    contact, text, timestamp=timestamp, attempt=attempt
                )
                if result.type == EventType.ERROR:
                    LOG.warning(
                        "Companion rejected DM to %s on attempt %d: %s",
                        prefix,
                        attempt + 1,
                        result.payload,
                    )
                    continue
                result = self._require_event(
                    result, EventType.MSG_SENT, "sending a routed DM"
                )
                if int(result.payload.get("type", 0)) == 1:
                    LOG.info("DM to %s used flood because no stored path exists", prefix)
                    return True

                expected_ack = result.payload.get("expected_ack", b"")
                ack_code = (
                    expected_ack.hex()
                    if isinstance(expected_ack, bytes)
                    else str(expected_ack)
                ).lower()
                suggested = max(
                    0.1, float(result.payload.get("suggested_timeout", 1000)) / 1000
                )
                timeout = min(suggested, self.config.ack_timeout_seconds)
                if await self._wait_for_ack(ack_code, timeout):
                    LOG.info("Routed DM to %s acknowledged", prefix)
                    return True
                LOG.warning(
                    "No ACK for routed DM to %s (attempt %d/%d)",
                    prefix,
                    attempt + 1,
                    self.config.direct_retries + 1,
                )

            self._require_event(
                await mesh.commands.reset_path(contact),
                EventType.OK,
                "resetting the failed contact path",
            )
            result = self._require_event(
                await mesh.commands.send_msg(
                    contact,
                    text,
                    timestamp=timestamp,
                    attempt=self.config.direct_retries + 1,
                ),
                EventType.MSG_SENT,
                "flooding a DM after routed retries",
            )
            if int(result.payload.get("type", 0)) != 1:
                raise MeshError("companion did not switch the failed route to flood")
            LOG.warning("Routed retries exhausted; flood-sent DM to %s", prefix)
            return True

    async def _refresh_path_unlocked(
        self, mesh: Any, contact: dict[str, Any], prefix: str
    ) -> None:
        """Refresh the contact's route from its newest advert path before sending."""
        try:
            result = await mesh.commands.get_advert_path(contact)
        except Exception as exc:
            LOG.warning("get_advert_path failed for %s: %s", prefix, exc)
            return
        if result is None or result.type == EventType.ERROR:
            LOG.warning(
                "get_advert_path returned %s for %s: %s",
                "no response" if result is None else "error",
                prefix,
                (result.payload or {}).get("reason") if result is not None else "",
            )
            return
        payload = result.payload or {}
        path = str(payload.get("path") or "")
        path_len = payload.get("path_len")
        path_hash_mode = payload.get("path_hash_mode")
        LOG.info(
            "Advert path for %s: len=%s mode=%s path=%s",
            prefix,
            path_len,
            path_hash_mode,
            path or "(none)",
        )
        if path_len is None or path_len < 0 or not path:
            LOG.info(
                "No routed advert path for %s; leaving the stored route unchanged",
                prefix,
            )
            return
        try:
            self._require_event(
                await mesh.commands.change_contact_path(contact, path, path_hash_mode),
                EventType.OK,
                "applying the advert path",
            )
            LOG.info("Applied advert path to %s (len=%s)", prefix, path_len)
        except Exception as exc:
            LOG.warning("Could not apply advert path to %s: %s", prefix, exc)

    async def _wait_for_ack(self, code: str, timeout: float) -> bool:
        if not code:
            return False
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            try:
                self._recent_acks.remove(code)
                return True
            except ValueError:
                pass
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            self._ack_signal.clear()
            try:
                self._recent_acks.remove(code)
                return True
            except ValueError:
                pass
            try:
                await asyncio.wait_for(self._ack_signal.wait(), remaining)
            except asyncio.TimeoutError:
                return False

    async def _has_contact(self, mesh: Any, prefix: str | bytes) -> bool:
        normalized = (prefix.hex() if isinstance(prefix, bytes) else prefix).lower()
        async with self._mesh_lock:
            return await self._find_contact_unlocked(mesh, normalized) is not None

    async def _find_contact_unlocked(
        self, mesh: Any, prefix: str
    ) -> Optional[dict[str, Any]]:
        contact = self._contacts.get(prefix[:12])
        if contact is None:
            await self._refresh_contacts_unlocked(mesh)
            contact = self._contacts.get(prefix[:12])
        return contact

    async def _refresh_contacts_unlocked(self, mesh: Any) -> None:
        result = self._require_event(
            await mesh.commands.get_contacts(),
            EventType.CONTACTS,
            "reading companion contacts",
        )
        contacts: dict[str, dict[str, Any]] = {}
        for contact in (result.payload or {}).values():
            if isinstance(contact, dict) and contact.get("public_key"):
                contacts[str(contact["public_key"]).lower()[:12]] = contact
        self._contacts = contacts

    @staticmethod
    def _require_event(result: Any, expected: EventType, action: str) -> Any:
        if result is None:
            raise MeshError(f"{action} failed: no response")
        if result.type == EventType.ERROR:
            payload = result.payload or {}
            reason = payload.get("reason") if isinstance(payload, dict) else payload
            raise MeshError(f"{action} failed: {reason or payload}")
        if result.type != expected:
            raise MeshError(f"{action} returned {result.type}, expected {expected}")
        return result

    async def _alert_loop(self, mesh: Any) -> None:
        while True:
            try:
                await self.poll_alerts(mesh)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.error("Scheduled alert check failed: %s", exc)
            await asyncio.sleep(self.config.alert_poll_seconds)

    async def poll_alerts(self, mesh: Any) -> int:
        monitored_zips = set(self.config.alert_zip_codes)
        for zip_codes in self._report_subscriptions.values():
            monitored_zips.update(zip_codes)
        if not monitored_zips:
            return 0
        grouped: dict[str, tuple[dict[str, Any], list[str]]] = {}
        for zip_code in sorted(monitored_zips):
            try:
                location = await self.weather.resolve_zip(zip_code)
                alerts = await self.weather.active_alerts(location)
            except WeatherError as exc:
                LOG.error("Alert check failed for %s: %s", zip_code, exc)
                continue
            for alert in alerts:
                key = alert_key(alert)
                if key in grouped:
                    grouped[key][1].append(zip_code)
                else:
                    grouped[key] = (alert, [zip_code])

        sent = 0
        for key, (alert, zip_codes) in grouped.items():
            channel_zips = sorted(set(zip_codes) & set(self.config.alert_zip_codes))
            if channel_zips and key not in self._seen_alerts:
                try:
                    for chunk in split_mesh_text(format_channel_alert(alert, channel_zips)):
                        await self.send_channel(mesh, chunk)
                except MeshError as exc:
                    LOG.error("Could not send NWS alert: %s", exc)
                else:
                    self._seen_alerts[key] = int(time.time())
                    self._save_state()
                    sent += 1
                    LOG.info("Sent new NWS alert for ZIP(s) %s", ", ".join(channel_zips))

            for prefix, subscriptions in self._report_subscriptions.items():
                matching_zips = sorted(set(zip_codes) & set(subscriptions))
                delivered = self._reported_alerts.get(prefix, {})
                if not matching_zips or key in delivered:
                    continue
                personal_alert = f"{format_channel_alert(alert, matching_zips)}\n{REPORT_STOP_TEXT}"
                try:
                    for chunk in split_mesh_text(personal_alert):
                        await self.send_dm_with_fallback(mesh, prefix, chunk)
                except MeshError as exc:
                    LOG.error("Could not send NWS report alert to %s: %s", prefix, exc)
                    continue
                self._reported_alerts.setdefault(prefix, {})[key] = int(time.time())
                self._save_state()
                sent += 1
                LOG.info("Sent NWS report alert to %s for ZIP(s) %s", prefix, ", ".join(matching_zips))
        return sent

    def _load_state(self) -> tuple[
        dict[str, int], dict[str, list[str]], dict[str, dict[str, int]],
        dict[str, dict[str, str]],
    ]:
        try:
            with self.config.state_file.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
            seen = data.get("seen_alerts", {})
            seen_alerts = (
                {str(key): int(value) for key, value in seen.items()}
                if isinstance(seen, dict)
                else {}
            )
            subscriptions: dict[str, list[str]] = {}
            for prefix, values in (data.get("report_subscriptions") or {}).items():
                if not isinstance(values, list):
                    continue
                try:
                    subscriptions[str(prefix).lower()[:12]] = sorted(
                        set(normalize_zip(value) for value in values)
                    )
                except WeatherError:
                    continue
            reported: dict[str, dict[str, int]] = {}
            for prefix, values in (data.get("reported_alerts") or {}).items():
                if isinstance(values, dict):
                    reported[str(prefix).lower()[:12]] = {
                        str(key): int(value) for key, value in values.items()
                    }
            settings: dict[str, dict[str, str]] = {}
            for prefix, values in (data.get("user_settings") or {}).items():
                if not isinstance(values, dict):
                    continue
                entry: dict[str, str] = {}
                temp = str(values.get("temp") or "").upper()
                if temp in ("C", "F"):
                    entry["temp"] = temp
                if values.get("zip"):
                    try:
                        entry["zip"] = normalize_zip(str(values["zip"]))
                    except WeatherError:
                        pass
                if entry:
                    settings[str(prefix).lower()[:12]] = entry
            return seen_alerts, subscriptions, reported, settings
        except FileNotFoundError:
            pass
        except (AttributeError, OSError, ValueError, TypeError) as exc:
            LOG.warning("Ignoring unreadable alert state: %s", exc)
        return {}, {}, {}, {}

    def _save_state(self) -> None:
        self._seen_alerts = dict(list(self._seen_alerts.items())[-2000:])
        self._reported_alerts = {
            prefix: dict(list(alerts.items())[-2000:])
            for prefix, alerts in self._reported_alerts.items()
        }
        path = self.config.state_file
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(
                {
                    "seen_alerts": self._seen_alerts,
                    "report_subscriptions": self._report_subscriptions,
                    "reported_alerts": self._reported_alerts,
                    "user_settings": self._user_settings,
                },
                handle,
                indent=2,
                sort_keys=True,
            )
            handle.write("\n")
        os.replace(temporary, path)


def command_text(text: str, channel_message: bool = False) -> str:
    """Remove the sender label openHop prepends to channel text."""
    if channel_message and ": " in text:
        return text.split(": ", 1)[1]
    return text


def parse_wx_request(text: str) -> Optional[tuple[str, bool]]:
    match = WX_COMMAND.fullmatch(text)
    if match:
        return match.group(1), bool(match.group(2))
    return None


def parse_wx_command(text: str, channel_message: bool = False) -> Optional[str]:
    request = parse_wx_request(command_text(text, channel_message))
    return request[0] if request else None


def float_or_none(value: Any) -> Optional[float]:
    try:
        return float(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def integer_or_none(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def meshcore_packet_hash(raw: Any) -> Optional[str]:
    """Return the packet ID used by analyzer.gulfcoastmesh.org (CoreScope).

    SHA-256 over the header byte followed by the payload (transport codes and
    path excluded), truncated to 8 bytes and written as lowercase hex.
    """
    try:
        frame = bytes.fromhex(raw) if isinstance(raw, str) else raw
        if not isinstance(frame, (bytes, bytearray)) or len(frame) < 2:
            return None
        path_offset = 5 if (frame[0] & 3) in (0, 3) else 1
        if len(frame) <= path_offset:
            return None
        path_byte = frame[path_offset]
        hash_size = (path_byte >> 6) + 1
        path_bytes = (path_byte & 63) * hash_size
        if hash_size == 4 or path_bytes > 64:
            return None
        payload_start = path_offset + 1 + path_bytes
        if len(frame) < payload_start:
            return None
        data = bytes(frame[:1]) + bytes(frame[payload_start:])
        return hashlib.sha256(data).digest()[:8].hex()
    except (ValueError, TypeError):
        return None


def raw_region_match(payload: Any, region: str = REGION) -> Optional[bool]:
    """Verify the first transport code as RegionMap::findMatch does in MeshCore.

    RX_LOG_DATA.payload is the complete RF frame, not its decrypted text.
    Unknown/malformed frames must not be confused with proven unscoped packets.
    """
    if not isinstance(payload, dict):
        return None
    raw = payload.get("payload")
    try:
        frame = bytes.fromhex(raw) if isinstance(raw, str) else raw
        if not isinstance(frame, bytes) or len(frame) < 2:
            return None
        route = frame[0] & 3
        payload_type = (frame[0] >> 2) & 15
        if payload_type != 5 or frame[0] >> 6 != 0:
            return None
        scoped = route in (0, 3)
        path_offset = 5 if scoped else 1
        if len(frame) <= path_offset:
            return None
        path_byte = frame[path_offset]
        hash_size = (path_byte >> 6) + 1
        path_bytes = (path_byte & 63) * hash_size
        if hash_size == 4 or path_bytes > 64:
            return None
        encrypted = frame[path_offset + 1 + path_bytes:]
        # Channel hash, two-byte MAC, and AES blocks containing the message.
        if len(encrypted) < 19 or (len(encrypted) - 3) % 16:
            return None
        if not scoped:
            return False
        key = hashlib.sha256(f"#{region}".encode("utf-8")).digest()[:16]
        digest = hmac.digest(key, bytes([payload_type]) + encrypted, "sha256")
        code = int.from_bytes(digest[:2], "little")
        code = 1 if code == 0 else 65534 if code == 65535 else code
        return frame[1:3] == code.to_bytes(2, "little")
    except (ValueError, TypeError):
        return None


def has_required_region(message: InboundMessage, region: str = REGION) -> bool:
    if message.required_region_match is not None:
        return message.required_region_match
    return (message.region or "").strip().removeprefix("#") == region


def has_required_path_hash(message: InboundMessage) -> bool:
    """Reject only a known 1-byte hash; direct-routed (-1) or unknown size passes."""
    mode = message.path_hash_mode
    return mode is None or mode < 0 or mode >= MIN_PATH_HASH_MODE


def region_or_none(payload: Any) -> Optional[str]:
    """Return an already-resolved MeshCore region name, if supplied by a companion."""
    if not isinstance(payload, dict):
        return None
    for key in ("region", "region_name"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def route_type_or_none(payload: Any) -> Optional[str]:
    """Return a verified MeshCore RF route type when an event supplies one."""
    if not isinstance(payload, dict):
        return None
    value = str(payload.get("route_typename") or "").upper()
    return value if value in {"FLOOD", "DIRECT", "TC_FLOOD", "TC_DIRECT"} else None


def coordinates_or_none(data: dict[str, Any]) -> Optional[tuple[float, float]]:
    """Return usable advertised coordinates, treating the default as unavailable."""
    try:
        latitude = float(data.get("adv_lat"))
        longitude = float(data.get("adv_lon"))
    except (TypeError, ValueError):
        return None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    if latitude == 0 and longitude == 0:
        return None
    return latitude, longitude


def analyzer_coordinates(node: Any) -> Optional[tuple[float, float]]:
    if not isinstance(node, dict):
        return None
    return coordinates_or_none({"adv_lat": node.get("lat"), "adv_lon": node.get("lon")})


def path_hashes(message: InboundMessage) -> Optional[list[str]]:
    """Split the received path into lowercase per-hop IDs, first repeater first."""
    if not message.path:
        return None
    width = ((message.path_hash_mode or 0) + 1) * 2
    if width <= 0 or len(message.path) % width:
        return None
    return [message.path[i : i + width].lower() for i in range(0, len(message.path), width)]


def haversine_miles(
    first: tuple[float, float], second: tuple[float, float]
) -> float:
    first_latitude, first_longitude = map(math.radians, first)
    second_latitude, second_longitude = map(math.radians, second)
    latitude_delta = second_latitude - first_latitude
    longitude_delta = second_longitude - first_longitude
    value = (
        math.sin(latitude_delta / 2) ** 2
        + math.cos(first_latitude)
        * math.cos(second_latitude)
        * math.sin(longitude_delta / 2) ** 2
    )
    return 3958.7613 * 2 * math.asin(math.sqrt(value))


def route_description(message: InboundMessage) -> str:
    if message.path:
        hash_size = (message.path_hash_mode or 0) + 1
        if hash_size > 0 and len(message.path) % (hash_size * 2) == 0:
            return "-".join(
                message.path[index : index + hash_size * 2].upper()
                for index in range(0, len(message.path), hash_size * 2)
            )
        return message.path.upper()
    if message.path_len is not None and message.path_len >= 0 and message.path_len != 255:
        return f"{message.path_len} hops"
    return "unavailable"


def hop_count(message: InboundMessage) -> Optional[int]:
    """Return a trustworthy received hop count, when the companion supplied one."""
    if message.path_len is not None and 0 <= message.path_len != 255:
        return message.path_len
    if not message.path:
        return None
    hash_size = (message.path_hash_mode or 0) + 1
    hash_width = hash_size * 2
    if hash_size <= 0 or len(message.path) % hash_width:
        return None
    return len(message.path) // hash_width


def requester_mention(message: InboundMessage) -> str:
    """Return a MeshCore client-recognized requester mention."""
    name = message.sender_name
    if message.is_channel and ": " in message.text:
        name = message.text.split(": ", 1)[0]
    if not name and message.sender_prefix:
        name = message.sender_prefix[:12]
    name = " ".join((name or "user").strip("[]").split())
    return f"@[{name}]"


def ping_response_data(message: InboundMessage) -> dict[str, Any]:
    received = message.received_at or datetime.now(tz=ZoneInfo("UTC"))
    data: dict[str, Any] = {
        "type": "pong",
        "received_at": received.astimezone(ZoneInfo("UTC")).isoformat(),
        "path": route_description(message),
    }
    if message.approx_direct_miles is not None:
        data["approx_direct_miles"] = round(message.approx_direct_miles, 1)
    return data


def format_ping_response(message: InboundMessage, link: bool = False) -> str:
    """Format a pong; `link` replies with only the pong and the analyzer URL."""
    response = f"{requester_mention(message)} 🏓 Pong\n"
    if link:
        if message.packet_hash:
            return response + ANALYZER_PACKET_URL.format(message.packet_hash)
        return response + "Link: unavailable (DMs and unmatched packets)"
    data = ping_response_data(message)
    received = message.received_at or datetime.now(tz=ZoneInfo("UTC"))
    received_time = received.astimezone(ZoneInfo("UTC")).strftime("%H:%M:%S.%f")[:12]
    response += f"Received: {received_time} UTC\n"
    response += f"Path: {data['path']}"
    if message.region:
        response += f"\nRegion: {message.region}"
    count = hop_count(message)
    if count is not None:
        response += f"\nHops: {count}"
    if "approx_direct_miles" in data:
        response += f"\nApprox. direct distance: {data['approx_direct_miles']:.1f} mi"
    if message.route_miles is not None:
        response += f"\nRoute distance: {message.route_miles:.1f} mi"
    return response


def help_response_data() -> dict[str, Any]:
    return {
        "type": "help",
        "service": "Gulf Coast Mesh Bot",
        "attribution": "Designed by ScarlettOSA",
        "commands": [
            "wx ZIPCODE",
            "wx report ZIPCODE",
            "wx report stop",
            "wx version",
            "ping",
            "ping link",
        ],
        "json_modifier": "Append json to a command for a structured response.",
    }


def git_commit() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).resolve().parent,
            check=True,
            capture_output=True,
            text=True,
            timeout=2,
        )
        return result.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def normalize_zip(value: str) -> str:
    match = re.fullmatch(r"\s*(\d{5})(?:-\d{4})?\s*", str(value))
    if not match:
        raise WeatherError("expected a five-digit US ZIP code")
    return match.group(1)


def decode_channel_key(encoded: str) -> bytes:
    try:
        secret = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise MeshError("weather_channel_key is not valid Base64") from exc
    if len(secret) != 16:
        raise MeshError("weather_channel_key must decode to exactly 16 bytes")
    return secret


def clean_text(value: str) -> str:
    return " ".join(value.replace("\x00", " ").split())


def api_clip(value: Any, byte_limit: int) -> tuple[str, bool]:
    """Return a UTF-8-safe compact string and whether information was removed."""
    text = clean_text(str(value))
    if len(text.encode("utf-8")) <= byte_limit:
        return text, False
    clipped = text.encode("utf-8")[:byte_limit].decode("utf-8", errors="ignore").rstrip()
    return clipped, True


def api_minutes_from(now: datetime, start_time: Any) -> int:
    try:
        if isinstance(start_time, (int, float)):
            return max(0, round((float(start_time) - now.timestamp()) / 60))
        start = datetime.fromisoformat(str(start_time).replace("Z", "+00:00"))
        if start.tzinfo is None:
            return 0
        return max(0, round((start.astimezone(ZoneInfo("UTC")) - now).total_seconds() / 60))
    except (TypeError, ValueError):
        return 0


def number_or_none(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def open_meteo_weather_description(value: Any) -> str:
    code = integer_or_none(value)
    descriptions = {
        0: "Clear sky",
        1: "Mostly clear",
        2: "Partly cloudy",
        3: "Overcast",
        45: "Fog",
        48: "Rime fog",
        51: "Light drizzle",
        53: "Drizzle",
        55: "Heavy drizzle",
        56: "Freezing drizzle",
        57: "Heavy freezing drizzle",
        61: "Light rain",
        63: "Rain",
        65: "Heavy rain",
        66: "Freezing rain",
        67: "Heavy freezing rain",
        71: "Light snow",
        73: "Snow",
        75: "Heavy snow",
        77: "Snow grains",
        80: "Rain showers",
        81: "Heavy rain showers",
        82: "Violent rain showers",
        85: "Snow showers",
        86: "Heavy snow showers",
        95: "Thunderstorm",
        96: "Thunderstorm with hail",
        99: "Severe thunderstorm with hail",
    }
    return descriptions.get(code, "Unknown conditions")


def format_temp(value_f: float, unit: str = "F") -> str:
    """Format a Fahrenheit reading in the requested unit."""
    if unit.upper() == "C":
        return f"{round((value_f - 32) * 5 / 9)}°C"
    return f"{round(value_f)}°F"


def open_meteo_wind(data: dict[str, Any]) -> str:
    speed = number_or_none(data.get("wind_speed_10m"))
    if speed is None:
        return ""
    if speed < 1:
        return "calm"
    direction = number_or_none(data.get("wind_direction_10m"))
    compass = degrees_to_compass(direction) if direction is not None else ""
    return f"{compass} {round(speed)} mph".strip()


def open_meteo_current_data(data: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {"c": open_meteo_weather_description(data.get("weather_code"))}
    temperature = number_or_none(data.get("temperature_2m"))
    if temperature is not None:
        result["t"] = round(temperature)
    apparent = number_or_none(data.get("apparent_temperature"))
    if apparent is not None:
        result["i"] = round(apparent)
    humidity = number_or_none(data.get("relative_humidity_2m"))
    if humidity is not None:
        result["h"] = round(humidity)
    wind = open_meteo_wind(data)
    if wind:
        result["w"] = wind
    return result


def open_meteo_hourly_data(period: dict[str, Any], minutes: int) -> dict[str, Any]:
    result: dict[str, Any] = {
        "m": minutes,
        "c": open_meteo_weather_description(period.get("weather_code")),
    }
    temperature = number_or_none(period.get("temperature_2m"))
    if temperature is not None:
        result["t"] = round(temperature)
    wind = open_meteo_wind(period)
    if wind:
        result["w"] = wind
    precipitation = number_or_none(period.get("precipitation_probability"))
    if precipitation is not None:
        result["p"] = round(precipitation)
    return result


def api_period_data(period: dict[str, Any], minutes: int) -> dict[str, Any]:
    """Normalize one NWS hourly period into the API's named compact fields."""
    result: dict[str, Any] = {"m": minutes}
    temperature = period.get("temperature")
    if temperature is not None:
        value = float(temperature)
        if str(period.get("temperatureUnit") or "F").upper() == "C":
            value = value * 9 / 5 + 32
        result["t"] = round(value)
    forecast = clean_text(str(period.get("shortForecast") or ""))
    if forecast:
        result["c"] = forecast
    wind = clean_text(f"{period.get('windDirection') or ''} {period.get('windSpeed') or ''}")
    if wind:
        result["w"] = wind
    probability = quantity(period.get("probabilityOfPrecipitation"))
    if probability is not None:
        result["p"] = round(probability)
    return result


def api_weather_code(value: Any) -> int:
    text = clean_text(str(value)).casefold()
    if any(word in text for word in ("thunder", "t-storm")):
        return 6
    if any(word in text for word in ("snow", "sleet", "blizzard", "ice")):
        return 7
    if any(word in text for word in ("rain", "shower", "drizzle")):
        return 5
    if any(word in text for word in ("fog", "mist", "haze", "smoke")):
        return 8
    if "wind" in text:
        return 9
    if any(word in text for word in ("clear", "sunny")):
        return 1
    if "partly" in text:
        return 2
    if "mostly" in text:
        return 3
    if any(word in text for word in ("cloud", "overcast")):
        return 4
    return 0


def api_direction_degrees(value: Any) -> Optional[int]:
    text = clean_text(str(value)).upper()
    compass = {"N": 0, "NE": 45, "E": 90, "SE": 135, "S": 180, "SW": 225, "W": 270, "NW": 315}
    for token in text.replace("-", " ").split():
        if token in compass:
            return compass[token]
        try:
            return round(float(token)) % 360
        except ValueError:
            pass
    return None


def api_wind_values(value: Any) -> tuple[Optional[int], Optional[int]]:
    direction = api_direction_degrees(value)
    match = re.search(r"(-?\d+(?:\.\d+)?)", clean_text(str(value)))
    speed = round(float(match.group(1))) if match else None
    return direction, speed


def api_alert_code(value: Any) -> int:
    text = clean_text(str(value)).casefold()
    for code, words in ((1, ("tornado",)), (2, ("thunder", "lightning")), (3, ("flood",)), (4, ("wind",)), (5, ("winter", "snow", "ice", "freeze")), (6, ("heat",)), (7, ("hurricane", "tropical",)), (8, ("fire", "red flag")), (9, ("air quality",))):
        if any(word in text for word in words):
            return code
    return 0


def api_severity_code(value: Any) -> int:
    return {"minor": 1, "moderate": 2, "severe": 3, "extreme": 4}.get(clean_text(str(value)).casefold(), 0)


def api_error_code(error: WeatherError) -> int:
    text = str(error).casefold()
    if "zip code was not found" in text:
        return 1
    if "unavailable" in text:
        return 2
    if "invalid" in text:
        return 3
    return 0


def _compact_api_object(data: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Apply deterministic field caps needed to fit a three-message mesh reply."""
    clipped = False
    result = dict(data)
    current = dict(result.get("n") or {})
    wind_direction, wind_speed = api_wind_values(current.get("w"))
    result["n"] = [
        current.get("t"),
        api_weather_code(current.get("c")),
        current.get("h"),
        wind_direction,
        wind_speed,
        current.get("i"),
    ]
    hourly = []
    for original in result.get("h") or []:
        item = dict(original)
        direction, speed = api_wind_values(item.get("w"))
        hourly.append([item.get("m", 0), item.get("t"), api_weather_code(item.get("c")), direction, speed, item.get("p")])
    result["h"] = hourly[:5]
    if len(hourly) > 5:
        clipped = True
    alerts = []
    for original in (result.get("a") or [])[:5]:
        alerts.append([api_alert_code(original[0] if original else ""), api_severity_code(original[1] if len(original) > 1 else "")])
    if len(result.get("a") or []) > 5:
        clipped = True
    result["a"] = alerts
    return result, clipped


def api_weather_parts(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Partition the complete weather response into mergeable API fragment data."""
    compact, clipped = _compact_api_object(data)
    hourly = compact.pop("h")
    alerts = compact.pop("a")
    parts = [compact]
    hourly_rows = hourly
    if hourly_rows:
        parts.append({"h": hourly_rows[:3]})
        final: dict[str, Any] = {"h": hourly_rows[3:]}
        if alerts:
            final["a"] = alerts
        if clipped:
            final["x"] = True
        if final["h"] or "a" in final or clipped:
            parts.append(final)
    else:
        final = {"a": alerts}
        if clipped:
            final["x"] = True
        parts.append(final)
    return parts


def api_discovery_parts() -> list[dict[str, Any]]:
    return [{
        "k": "b",
        "cmd": 3,
        "lim": [140, 3],
        "u": ["F", "mph", "%"],
    }]


def api_mesh_envelopes(
    parts: list[dict[str, Any]], flood_warning: bool = False, byte_limit: int = 140
) -> list[str]:
    """Encode a v1 API reply as independently parseable, mergeable JSON objects."""
    if not 1 <= len(parts) <= 3:
        raise MeshError("API reply exceeds the three-message mesh limit")
    response_id = hashlib.sha256(f"{time.time_ns()}:{parts}".encode()).hexdigest()[:6]
    total = len(parts)
    encoded = []
    for number, data in enumerate(parts, 1):
        envelope: dict[str, Any] = {"v": 1, "i": response_id, "p": number, "n": total, "d": data}
        if flood_warning:
            envelope["w"] = 1
        item = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False)
        if len(item.encode("utf-8")) > byte_limit:
            raise MeshError("API reply cannot fit in the mesh message limit")
        encoded.append(item)
    return encoded


def clean_lines(text: str) -> str:
    lines = [clean_text(line) for line in text.replace("\x00", " ").splitlines()]
    return "\n".join(line for line in lines if line)


def quantity(value: Any) -> Optional[float]:
    if not isinstance(value, dict) or value.get("value") is None:
        return None
    try:
        return float(value["value"])
    except (TypeError, ValueError):
        return None


def unit_code(value: Any) -> str:
    return str(value.get("unitCode") or "") if isinstance(value, dict) else ""


def to_fahrenheit(value: float, unit: str) -> float:
    return value * 9 / 5 + 32 if "degC" in unit else value


def observation_heat_index(observation: dict[str, Any]) -> Optional[float]:
    """Return the NWS-provided heat index normalized to Fahrenheit."""
    heat_index = observation.get("heatIndex")
    value = quantity(heat_index)
    if value is None:
        return None
    return to_fahrenheit(value, unit_code(heat_index))


def to_mph(value: float, unit: str) -> float:
    if "km_h" in unit:
        return value * 0.621371
    if "m_s" in unit:
        return value * 2.23694
    if "knot" in unit:
        return value * 1.15078
    return value


def degrees_to_compass(degrees: float) -> str:
    points = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
    return points[int((degrees + 22.5) // 45) % 8]


def format_alert_time(value: Any, timezone: Optional[str] = None) -> str:
    if not value:
        return ""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if timezone and parsed.tzinfo is not None:
            try:
                parsed = parsed.astimezone(ZoneInfo(timezone))
            except (KeyError, ValueError, TypeError):
                pass
        return parsed.strftime("%b %d %I:%M %p %Z").replace(" 0", " ").strip()
    except ValueError:
        return clean_text(str(value))[:40]


def alert_key(alert: dict[str, Any]) -> str:
    properties = alert.get("properties") or {}
    raw = "|".join(
        str(value or "")
        for value in (
            alert.get("id")
            or properties.get("id")
            or properties.get("@id")
            or properties.get("headline"),
            properties.get("sent") or properties.get("effective"),
            properties.get("messageType"),
        )
    )
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()


def format_channel_alert(alert: dict[str, Any], zip_codes: Sequence[str]) -> str:
    properties = alert.get("properties") or {}
    event = clean_text(str(properties.get("event") or "Weather Alert"))
    severity = clean_text(str(properties.get("severity") or "Unknown"))
    urgency = clean_text(str(properties.get("urgency") or "Unknown"))
    ends = format_alert_time(
        properties.get("ends") or properties.get("expires"),
        str(properties.get("timeZone") or ""),
    )
    description = clean_text(str(properties.get("description") or ""))
    headline = clean_text(str(properties.get("headline") or ""))
    instruction = clean_text(str(properties.get("instruction") or ""))
    timing = f", until {ends}" if ends else ""
    zips = ",".join(sorted(set(zip_codes)))
    lines = [f"🚨 NWS ALERT: {zips}", f"⚠️ {event} ({severity}, {urgency}{timing})"]
    body = description or headline or event
    if instruction and instruction.casefold() not in body.casefold():
        body = f"{body} {instruction}" if body else instruction
    if body:
        lines.append(body[:2000].rstrip())
    return "\n".join(lines)


def _cut_utf8(text: str, byte_limit: int) -> tuple[str, str]:
    if len(text.encode("utf-8")) <= byte_limit:
        return text, ""
    prefix = text.encode("utf-8")[:byte_limit].decode("utf-8", errors="ignore")
    split_at = max(prefix.rfind(" "), prefix.rfind("\n"))
    if split_at >= byte_limit // 3:
        prefix = prefix[:split_at]
    prefix = prefix.rstrip() or text[0]
    return prefix, text[len(prefix) :].lstrip()


def split_mesh_text(text: str, byte_limit: int = 140) -> list[str]:
    """Split text on line/word boundaries, leaving room for part numbers."""
    cleaned = clean_lines(text)
    if cleaned and len(cleaned.encode("utf-8")) <= byte_limit:
        return [cleaned]  # Single message: no part marker needed.
    body_limit = byte_limit - 10
    lines = cleaned.split("\n")
    chunks: list[str] = []
    current = ""
    for line in lines:
        if not line:
            continue
        while len(line.encode("utf-8")) > body_limit:
            piece, line = _cut_utf8(line, body_limit)
            if current:
                chunks.append(current)
                current = ""
            chunks.append(piece)
        candidate = f"{current}\n{line}" if current else line
        if len(candidate.encode("utf-8")) <= body_limit:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = line
    if current:
        chunks.append(current)
    if len(chunks) <= 1:
        return chunks
    total = len(chunks)
    return [f"[{index}/{total}] {chunk}" for index, chunk in enumerate(chunks, 1)]


def split_mesh_json(data: dict[str, Any], byte_limit: int = 140) -> list[str]:
    """Encode JSON compactly and split without adding non-JSON part markers.

    MeshCore messages are limited in size. Concatenating these chunks in order always
    reconstructs the original JSON document.
    """
    encoded = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    chunks: list[str] = []
    remaining = encoded
    while remaining:
        piece, remaining = _cut_utf8(remaining, byte_limit)
        chunks.append(piece)
    return chunks or ["{}"]


def load_config(path: Path) -> BotConfig:
    try:
        with path.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError as exc:
        raise SystemExit(
            f"Config file not found: {path} (copy config.json.example first)"
        ) from exc
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Could not read config {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise SystemExit("Config root must be a JSON object")

    state = Path(str(raw.get("state_file", ".weatherbot_state.json")))
    if not state.is_absolute():
        state = path.resolve().parent / state
    try:
        zip_codes = [normalize_zip(value) for value in raw.get("alert_zip_codes", [])]
    except WeatherError as exc:
        raise SystemExit(f"Invalid alert_zip_codes: {exc}") from exc

    config = BotConfig(
        repeater_host=str(raw.get("repeater_host", "127.0.0.1")),
        repeater_port=int(raw.get("repeater_port", 5001)),
        bot_name=str(raw.get("bot_name", "WeatherBot")),
        weather_channel_index=int(raw.get("weather_channel_index", 1)),
        weather_channel_name=str(raw.get("weather_channel_name", "Weather")).lstrip("#"),
        weather_channel_key=str(raw.get("weather_channel_key", "")),
        api_channel_index=int(raw.get("api_channel_index", 3)),
        api_channel_name=str(raw.get("api_channel_name", "wx-bot-hidden")).lstrip("#"),
        api_channel_key=str(raw.get("api_channel_key", "")),
        test_channel_index=int(raw.get("test_channel_index", 2)),
        test_channel_name=str(raw.get("test_channel_name", "test")).lstrip("#"),
        alert_zip_codes=list(dict.fromkeys(zip_codes)),
        alert_poll_seconds=int(raw.get("alert_poll_seconds", 60)),
        message_poll_seconds=float(raw.get("message_poll_seconds", 2)),
        direct_retries=int(raw.get("direct_retries", 3)),
        ack_timeout_seconds=float(raw.get("ack_timeout_seconds", 5)),
        reconnect_seconds=float(raw.get("reconnect_seconds", 5)),
        request_dedup_seconds=float(raw.get("request_dedup_seconds", 120)),
        http_timeout_seconds=float(raw.get("http_timeout_seconds", 15)),
        noaa_user_agent=str(raw.get("noaa_user_agent", "")).strip(),
        state_file=state,
        log_level=str(raw.get("log_level", "INFO")).upper(),
        fishing_channel_index=(
            None if raw.get("fishing_channel_index") is None
            else int(raw["fishing_channel_index"])
        ),
        fishing_channel_name=str(raw.get("fishing_channel_name", "fishing")).lstrip("#"),
        fishing_channel_key=str(raw.get("fishing_channel_key", "")),
        fishing_region=str(raw.get("fishing_region", "us-gc")).strip().lstrip("#"),
        region_codes=raw.get("region_codes", True),
        bot_latitude=float_or_none(raw.get("bot_latitude")),
        bot_longitude=float_or_none(raw.get("bot_longitude")),
    )
    if not isinstance(config.region_codes, bool):
        raise SystemExit("region_codes must be true or false")
    if not 1 <= config.repeater_port <= 65535:
        raise SystemExit("repeater_port must be between 1 and 65535")
    if not 0 <= config.weather_channel_index <= 39:
        raise SystemExit("weather_channel_index must be between 0 and 39")
    if not config.weather_channel_name:
        raise SystemExit("weather_channel_name cannot be empty")
    if not 0 <= config.api_channel_index <= 39:
        raise SystemExit("api_channel_index must be between 0 and 39")
    if not config.api_channel_name:
        raise SystemExit("api_channel_name cannot be empty")
    if not 0 <= config.test_channel_index <= 39:
        raise SystemExit("test_channel_index must be between 0 and 39")
    if not config.test_channel_name:
        raise SystemExit("test_channel_name cannot be empty")
    if len({config.weather_channel_index, config.api_channel_index,
            config.test_channel_index}) != 3:
        raise SystemExit("weather, API, and test channel indexes must differ")
    if config.fishing_channel_index is not None:
        if not 0 <= config.fishing_channel_index <= 39:
            raise SystemExit("fishing_channel_index must be between 0 and 39")
        if config.fishing_channel_index in (
            config.weather_channel_index, config.api_channel_index,
            config.test_channel_index,
        ):
            raise SystemExit("fishing_channel_index must differ from the other channels")
        if not config.fishing_channel_name:
            raise SystemExit("fishing_channel_name cannot be empty")
        if not config.fishing_region:
            raise SystemExit("fishing_region cannot be empty")
    if not config.bot_name or len(config.bot_name.encode("utf-8")) > 31:
        raise SystemExit("bot_name must be 1-31 UTF-8 bytes")
    if config.alert_poll_seconds < 30:
        raise SystemExit("alert_poll_seconds must be at least 30")
    if config.message_poll_seconds <= 0:
        raise SystemExit("message_poll_seconds must be positive")
    if not 0 <= config.direct_retries <= 10:
        raise SystemExit("direct_retries must be between 0 and 10")
    if config.ack_timeout_seconds <= 0 or config.reconnect_seconds <= 0:
        raise SystemExit("ack_timeout_seconds and reconnect_seconds must be positive")
    if config.request_dedup_seconds <= 0:
        raise SystemExit("request_dedup_seconds must be positive")
    if config.http_timeout_seconds <= 0:
        raise SystemExit("http_timeout_seconds must be positive")
    if not config.noaa_user_agent:
        raise SystemExit("noaa_user_agent is required by api.weather.gov")
    if config.weather_channel_key:
        try:
            decode_channel_key(config.weather_channel_key)
        except MeshError as exc:
            raise SystemExit(str(exc)) from exc
    if config.api_channel_key:
        try:
            decode_channel_key(config.api_channel_key)
        except MeshError as exc:
            raise SystemExit(str(exc)) from exc
    if config.fishing_channel_key:
        try:
            decode_channel_key(config.fishing_channel_key)
        except MeshError as exc:
            raise SystemExit(str(exc)) from exc
    return config


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-c", "--config", default="config.json", help="JSON config path")
    parser.add_argument(
        "--weather",
        metavar="ZIP",
        help="print one live weather report without connecting to the repeater",
    )
    parser.add_argument(
        "--fish",
        metavar="ZIP",
        help="print one live fishing report without connecting to the repeater",
    )
    parser.add_argument(
        "--simulate",
        metavar="TEXT",
        help="run TEXT through the bot's command handling and print the replies "
        "instead of sending them (never connects to the repeater)",
    )
    parser.add_argument(
        "--channel",
        default="fishing",
        help="with --simulate: configured channel name the message arrives on, "
        "or 'dm' (default: fishing)",
    )
    parser.add_argument(
        "--region",
        help="with --simulate: region the message carries; default is the region "
        "the channel requires, and 'none' sends it unscoped",
    )
    parser.add_argument(
        "--no-region-codes",
        action="store_true",
        help="turn region codes off for this run: accept commands from any region "
        "and send unscoped (overrides region_codes in the config; also applies to "
        "--simulate)",
    )
    return parser.parse_args(argv)


async def print_weather(config: BotConfig, zip_code: str) -> int:
    service = WeatherService(config.noaa_user_agent, config.http_timeout_seconds)
    try:
        print(await service.weather_report(zip_code))
        return 0
    except WeatherError as exc:
        LOG.error("Weather lookup failed: %s", exc)
        return 1
    finally:
        await service.close()


def fishing_label(location: Location) -> str:
    """Short header for fishing replies; the ZIP already identifies the place."""
    city = shorten(location.city, 20)
    return f"{city} {location.zip_code}" if city != location.zip_code else city


async def print_fishing(config: BotConfig, zip_code: str) -> int:
    weather = WeatherService(config.noaa_user_agent, config.http_timeout_seconds)
    fishing = FishingService(config.noaa_user_agent, config.http_timeout_seconds)
    try:
        location = await weather.resolve_zip(zip_code)
        label = fishing_label(location)
        for kind in ("summary", "tides", "water", "wind", "moon"):
            try:
                print(await getattr(fishing, kind)(location.latitude, location.longitude, label))
            except FishingError as exc:
                print(f"fish {kind}: lookup failed: {exc}")
            print()
        return 0
    except WeatherError as exc:
        LOG.error("Fishing lookup failed: %s", exc)
        return 1
    finally:
        await weather.close()
        await fishing.close()


class SimulatedCommands:
    """Companion stand-in that prints outgoing messages instead of transmitting."""

    def __init__(self, bot: "WeatherBot") -> None:
        self.bot = bot
        self.scope: Optional[str] = None
        self.sent = 0

    async def set_flood_scope(self, scope: Optional[str]) -> Any:
        self.scope = scope
        return _SimulatedEvent(EventType.OK)

    async def send_chan_msg(self, index: int, text: str) -> Any:
        names = {
            self.bot.config.weather_channel_index: self.bot.config.weather_channel_name,
            self.bot.config.api_channel_index: self.bot.config.api_channel_name,
            self.bot.config.test_channel_index: self.bot.config.test_channel_name,
            self.bot.config.fishing_channel_index: self.bot.config.fishing_channel_name,
        }
        self.sent += 1
        print(f"--- reply on #{names.get(index, index)} (channel {index}), "
              f"flood scope {self.scope} ---\n{text}", flush=True)
        return _SimulatedEvent(EventType.OK)


@dataclass
class _SimulatedEvent:
    type: Any
    payload: Any = None


async def simulate_message(
    config: BotConfig, text: str, channel: str, region: Optional[str]
) -> int:
    """Handle one message as if it arrived from the mesh, printing the replies."""
    configured = [
        (config.weather_channel_name, config.weather_channel_index),
        (config.api_channel_name, config.api_channel_index),
        (config.test_channel_name, config.test_channel_index),
    ]
    if config.fishing_channel_index is not None:
        configured.append((config.fishing_channel_name, config.fishing_channel_index))
    channels = {label.casefold(): index for label, index in configured}
    name = channel.lstrip("#").casefold()
    if name == "dm":
        index = None
    elif name in channels:
        index = channels[name]
    else:
        print(f"Unknown channel {channel!r}; configured: "
              f"{', '.join('#' + label for label, _ in configured)}, dm")
        if name == config.fishing_channel_name.casefold():
            print("#fishing is disabled: set fishing_channel_index in the config.")
        return 2

    with tempfile.TemporaryDirectory() as directory:
        # Commands such as wx report write state; keep the real state file untouched.
        state = Path(directory) / "state.json"
        if config.state_file.exists():
            state.write_bytes(config.state_file.read_bytes())
        bot = WeatherBot(replace(config, state_file=state))
        commands = SimulatedCommands(bot)
        mesh = type("SimulatedMesh", (), {"commands": commands})()
        if region is None:
            region = bot._channel_region(index)
        elif region.casefold() == "none":
            region = None
        now = datetime.now(tz=ZoneInfo("UTC"))
        if index is None:
            message = InboundMessage(
                text, sender_prefix="000000000000", received_at=now,
                sender_timestamp=int(now.timestamp()),
            )

            async def print_dm(_mesh: Any, _prefix: Any, chunk: str, *, api: bool = False) -> bool:
                commands.sent += 1
                print(f"--- DM reply, flood scope {bot.flood_scope(api=api)} "
                      f"if flooded ---\n{chunk}", flush=True)
                return True

            bot.send_dm_with_fallback = print_dm
            bot._has_contact = lambda *_args: _true()
            where = "DM"
        else:
            message = InboundMessage(
                f"Simulator: {text}", channel_index=index, region=region,
                received_at=now, sender_timestamp=int(now.timestamp()),
            )
            where = f"#{channel.lstrip('#')} (channel {index})"
        print(f"=== {text!r} on {where}, region {region or 'none'}"
              f"{'' if config.region_codes else ', regions off'} ===", flush=True)
        try:
            handled = await bot.handle_message(mesh, message)
        finally:
            await bot.weather.close()
            await bot.radar.close()
            await bot.fishing.close()
    if not handled:
        print("=== ignored: the bot would not reply (see any log line above) ===")
        return 1
    print(f"=== handled: {commands.sent} message(s) would be sent ===")
    return 0


async def _true() -> bool:
    return True


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    config = load_config(Path(args.config))
    if args.no_region_codes:
        config = replace(config, region_codes=False)
    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.weather:
        return asyncio.run(print_weather(config, args.weather))
    if args.fish:
        return asyncio.run(print_fishing(config, args.fish))
    if args.simulate:
        # Show why a message is ignored without the HTTP request noise.
        LOG.setLevel(min(LOG.getEffectiveLevel(), logging.INFO))
        logging.getLogger("httpx").setLevel(logging.WARNING)
        return asyncio.run(
            simulate_message(config, args.simulate, args.channel, args.region)
        )
    try:
        asyncio.run(WeatherBot(config).run_forever())
    except KeyboardInterrupt:
        LOG.info("Stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""EZVIZ Cloud: live view of EZVIZ cameras through the EZVIZ Open Platform or the EZVIZ app account."""

from __future__ import annotations

import hashlib
import logging
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from aiohttp import web
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http.server import StaticPathConfig
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.http import HomeAssistantView
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .account import Account, AppAccount, OpenPlatformAccount
from .api import Camera, EzvizCloudApi, EzvizCloudAuthError, EzvizCloudError
from .const import (
    CARD_FILENAME,
    CARD_URL,
    CONF_ACCOUNT,
    CONF_APP_KEY,
    CONF_APP_SECRET,
    CONF_CODES,
    CONF_MAX_PER_CAMERA,
    CONF_REGION,
    CONF_RETENTION_DAYS,
    CONF_STREAM_TOKEN,
    DATA_RECORDER,
    DEFAULT_MAX_PER_CAMERA,
    DEFAULT_RETENTION_DAYS,
    DOMAIN,
    MODE_VIEW,
    PLAYER_URL,
    REGIONS,
    TROUBLESHOOTING_URL,
    signal_recorded,
    wrong_code_issue,
)
from .live import LiveStream, LiveStreamView
from .recording import RecordingSessions, RecordingStore, RecordingUploadView
from .token import TokenManager
from .websocket import async_register_commands

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BUTTON, Platform.CAMERA, Platform.NUMBER, Platform.SELECT, Platform.SENSOR]


def _files(root: Path) -> dict[str, Path]:
    return {p.relative_to(root).as_posix(): p for p in root.rglob("*") if p.is_file()}


class PlayerFilesView(HomeAssistantView):
    """Serves the bundled player and its decoders to the card.

    The player runs in a sandboxed iframe, whose origin isn't Home Assistant's, and
    fetches its WebAssembly decoders from there: that needs CORS, which a static
    path doesn't send. Only the files bundled with the integration are served.
    """

    url = f"{PLAYER_URL}/{{filename:.+}}"
    name = f"{DOMAIN}:player"
    requires_auth = False
    cors_allowed = True

    def __init__(self, files: dict[str, Path]) -> None:
        """Keep the list of files, read once at startup."""
        self._files = files

    async def get(self, _request: web.Request, filename: str) -> web.FileResponse:
        """Send one file; anything not bundled is a 404."""
        if (file := self._files.get(filename)) is None:
            raise web.HTTPNotFound
        headers = {"Cache-Control": "public, max-age=2678400"}
        if file.suffix == ".wasm":
            headers["Content-Type"] = "application/wasm"
        return web.FileResponse(file, headers=headers)


@dataclass
class EzvizCloudData:
    """What an entry keeps at runtime."""

    account: Account
    cameras: list[Camera]
    # Recording mode per serial; the select entities own and restore it.
    modes: dict[str, str]
    # Clip length per serial; the number entities own and restore it.
    clip_seconds: dict[str, int] = field(default_factory=dict)
    # The shared live stream per serial, read by the live camera and the buttons.
    streams: dict[str, LiveStream] = field(default_factory=dict)


type EzvizCloudConfigEntry = ConfigEntry[EzvizCloudData]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, _config: ConfigType) -> bool:
    """Serve the card, register the websocket commands and start the recorder."""
    card = Path(__file__).parent / "frontend" / CARD_FILENAME
    content = await hass.async_add_executor_job(card.read_bytes)
    await hass.http.async_register_static_paths([StaticPathConfig(CARD_URL, str(card), True)])
    # The file is served with a month-long cache, so the URL carries a hash of its
    # content: any change to the card reaches browsers on the next page load.
    add_extra_js_url(hass, f"{CARD_URL}?v={hashlib.sha256(content).hexdigest()[:12]}")
    player = Path(__file__).parent / "frontend" / "ezuikit"
    hass.http.register_view(PlayerFilesView(await hass.async_add_executor_job(_files, player)))
    async_register_commands(hass)

    media_root = Path(hass.config.media_dirs.get("local") or hass.config.path("media"))
    store = RecordingStore(media_root)
    if recovered := await hass.async_add_executor_job(store.recover):
        _LOGGER.info("Closed %s recording(s) left open by a restart", recovered)
    sessions = RecordingSessions(hass, store)
    hass.data[DATA_RECORDER] = sessions
    hass.http.register_view(RecordingUploadView())
    hass.http.register_view(LiveStreamView())

    async def _expire(_now: datetime) -> None:
        await sessions.expire()

    async_track_time_interval(hass, _expire, timedelta(seconds=10))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: EzvizCloudConfigEntry) -> bool:
    """Validate the credentials, list the cameras and set up their entities."""
    account: Account
    if CONF_ACCOUNT in entry.data:
        account = AppAccount(hass, entry.data[CONF_ACCOUNT])
    else:
        api = EzvizCloudApi(
            async_get_clientsession(hass),
            REGIONS[entry.data[CONF_REGION]],
            entry.data[CONF_APP_KEY],
            entry.data[CONF_APP_SECRET],
        )
        account = OpenPlatformAccount(
            hass, TokenManager(api, lambda: entry.async_start_reauth(hass))
        )
    try:
        listed = await account.async_cameras()
    except EzvizCloudAuthError as err:
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN,
            translation_key="invalid_auth",
            translation_placeholders={"error": str(err)},
        ) from err
    except EzvizCloudError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"error": str(err)},
        ) from err

    # A camera shared with another configured account stays with that one: its
    # entities, recordings and folder are keyed by serial.
    taken = {
        c.serial
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.entry_id != entry.entry_id and e.state is ConfigEntryState.LOADED
        for c in e.runtime_data.cameras
    }
    # One device per serial: a multi-channel device shares a single code and folder.
    cameras: dict[str, Camera] = {}
    for camera in listed:
        if camera.serial in taken:
            _LOGGER.info("%s is already set up from another EZVIZ Cloud account", camera.serial)
            continue
        cameras.setdefault(camera.serial, camera)
    entry.runtime_data = EzvizCloudData(
        account, list(cameras.values()), dict.fromkeys(cameras, MODE_VIEW)
    )
    stream_token: str | None = entry.options.get(CONF_STREAM_TOKEN)
    if stream_token is None:
        stream_token = secrets.token_urlsafe(24)
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_STREAM_TOKEN: stream_token}
        )
    for camera in cameras.values():

        def _code(serial: str = camera.serial) -> str | None:
            code: str | None = entry.options.get(CONF_CODES, {}).get(serial)
            return code

        def _on_code_checked(readable: bool, camera: Camera = camera) -> None:
            if readable:
                ir.async_delete_issue(hass, DOMAIN, wrong_code_issue(entry.entry_id, camera.serial))
                return
            ir.async_create_issue(
                hass,
                DOMAIN,
                wrong_code_issue(entry.entry_id, camera.serial),
                is_fixable=False,
                learn_more_url=TROUBLESHOOTING_URL,
                severity=ir.IssueSeverity.WARNING,
                translation_key="wrong_code",
                translation_placeholders={"name": camera.name, "serial": camera.serial},
            )

        entry.runtime_data.streams[camera.serial] = LiveStream(
            hass, account, camera, _code, stream_token, _on_code_checked
        )
    # 0.10.0 gave each device the official ezviz integration's identifier too, to
    # share its device; Home Assistant keeps devices per integration, so drop it.
    registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        own = {i for i in device.identifiers if i[0] == DOMAIN}
        # A camera gone from the account, or now set up from another one, keeps no
        # device here. An empty list is more likely a hiccup than an empty account.
        if listed and own and not any(serial in cameras for _, serial in own):
            registry.async_remove_device(device.id)
        elif own and own != device.identifiers:
            registry.async_update_device(device.id, new_identifiers=own)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    store = hass.data[DATA_RECORDER].store

    async def _cleanup(serial: str) -> None:
        removed = await hass.async_add_executor_job(
            store.cleanup,
            serial,
            int(entry.options.get(CONF_RETENTION_DAYS, DEFAULT_RETENTION_DAYS)),
            int(entry.options.get(CONF_MAX_PER_CAMERA, DEFAULT_MAX_PER_CAMERA)),
            dt_util.now(),
        )
        if removed:
            _LOGGER.debug("Deleted %s old recording(s) of %s", removed, serial)
            async_dispatcher_send(hass, signal_recorded(serial))

    async def _cleanup_all(_now: datetime | None = None) -> None:
        for serial in cameras:
            await _cleanup(serial)

    for serial in cameras:

        async def _on_recorded(serial: str = serial) -> None:
            await _cleanup(serial)

        entry.async_on_unload(async_dispatcher_connect(hass, signal_recorded(serial), _on_recorded))
    entry.async_on_unload(async_track_time_interval(hass, _cleanup_all, timedelta(hours=24)))
    await _cleanup_all()
    return True


async def async_remove_config_entry_device(
    _hass: HomeAssistant, entry: EzvizCloudConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Let the user delete a device whose camera the account no longer lists."""
    serials = {c.serial for c in entry.runtime_data.cameras}
    return not any(domain == DOMAIN and serial in serials for domain, serial in device.identifiers)


async def async_unload_entry(hass: HomeAssistant, entry: EzvizCloudConfigEntry) -> bool:
    """Remove the entities and close the live streams; upload sessions close on their own."""
    for stream in entry.runtime_data.streams.values():
        await stream.async_close()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: EzvizCloudConfigEntry) -> None:
    """Drop the wrong-code repairs of a deleted account.

    Not done on unload: a reload would bring back a repair the user ignored.
    """
    for serial in entry.options.get(CONF_CODES, {}):
        ir.async_delete_issue(hass, DOMAIN, wrong_code_issue(entry.entry_id, serial))

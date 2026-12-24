"""ezviz_cloud/token and ezviz_cloud/devices websocket commands."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import Unauthorized

from custom_components.ezviz_cloud.account import OpenPlatformAccount
from custom_components.ezviz_cloud.api import AccessToken, Camera, EzvizCloudError
from custom_components.ezviz_cloud.const import DATA_RECORDER
from custom_components.ezviz_cloud.token import TokenManager
from custom_components.ezviz_cloud.websocket import (
    async_register_commands,
    schedule_reload_if_new,
    ws_get_devices,
    ws_get_token,
    ws_recording_start,
    ws_recording_stop,
)

EXPIRY = datetime(2026, 10, 11, tzinfo=UTC)


def _entry(
    entry_id: str, state: ConfigEntryState = ConfigEntryState.LOADED, codes: dict | None = None
) -> MagicMock:
    entry = MagicMock(entry_id=entry_id, state=state, options={"codes": codes or {}})
    manager = TokenManager(MagicMock())
    manager.api.domain = "https://ieuopen.ezvizlife.com"
    manager.api.ezopen_host = "open.ezviz.com"
    manager.async_get_token = AsyncMock(return_value=AccessToken("at.x", EXPIRY))
    entry.runtime_data.account = OpenPlatformAccount(MagicMock(), manager)
    entry.runtime_data.modes = {}
    return entry


async def _call(  # type: ignore[no-untyped-def]
    entries: list[MagicMock], msg: dict, handler=ws_get_token, admin: bool = True
) -> MagicMock:
    hass = MagicMock()
    hass.config_entries.async_entries.return_value = entries
    connection = MagicMock()
    connection.user.is_admin = admin
    # Through the command's schema, as Home Assistant does: a key it lacks is refused.
    # A command that takes nothing but its type has no schema to check.
    msg = {"id": 1, "type": handler._ws_command, **msg}
    handler(hass, connection, handler._ws_schema(msg) if handler._ws_schema else msg)
    await hass.async_create_background_task.call_args.args[0]
    return connection


async def test_returns_token_of_the_only_loaded_entry() -> None:
    conn = await _call([_entry("a", ConfigEntryState.SETUP_ERROR), _entry("b")], {})
    conn.send_result.assert_called_once_with(
        1,
        {
            "access_token": "at.x",
            "domain": "https://ieuopen.ezvizlife.com",
            "ezopen_host": "open.ezviz.com",
            "expires_at": EXPIRY.isoformat(),
        },
    )


async def test_picks_requested_entry() -> None:
    first, second = _entry("a"), _entry("b")
    await _call([first, second], {"entry_id": "b"})
    first.runtime_data.account.manager.async_get_token.assert_not_awaited()
    second.runtime_data.account.manager.async_get_token.assert_awaited_once()


async def test_a_token_the_player_was_refused_is_asked_for_again() -> None:
    entry = _entry("a")
    await _call([entry], {"rejected_token": "at.old"})
    entry.runtime_data.account.manager.async_get_token.assert_awaited_once_with(rejected="at.old")


async def test_errors_without_loaded_entry() -> None:
    conn = await _call([], {})
    assert conn.send_error.call_args.args[:2] == (1, "not_found")


async def test_reports_token_failure() -> None:
    entry = _entry("a")
    entry.runtime_data.account.manager.async_get_token = AsyncMock(
        side_effect=EzvizCloudError("down")
    )
    conn = await _call([entry], {})
    assert conn.send_error.call_args.args[:2] == (1, "token_error")


@pytest.mark.parametrize("handler", [ws_get_devices, ws_recording_start, ws_recording_stop])
def test_devices_and_recording_are_admin_only(handler) -> None:  # type: ignore[no-untyped-def]
    hass = MagicMock()
    connection = MagicMock()
    connection.user.is_admin = False
    with pytest.raises(Unauthorized):
        handler(hass, connection, {"id": 1})
    hass.async_create_background_task.assert_not_called()


async def test_open_platform_token_is_admin_only() -> None:
    entry = _entry("a")
    conn = await _call([entry], {}, admin=False)
    conn.send_error.assert_called_once_with(1, "unauthorized", "Unauthorized")
    conn.send_result.assert_not_called()
    entry.runtime_data.account.manager.async_get_token.assert_not_awaited()


def test_registers_command() -> None:
    hass = MagicMock()
    with patch("custom_components.ezviz_cloud.websocket.async_register_command") as register:
        async_register_commands(hass)
    assert [c.args for c in register.call_args_list] == [
        (hass, ws_get_token),
        (hass, ws_get_devices),
        (hass, ws_recording_start),
        (hass, ws_recording_stop),
    ]


async def test_token_includes_stored_code_from_the_account_that_has_it() -> None:
    first, second = _entry("a"), _entry("b", codes={"BK1": "ABCDEF"})
    conn = await _call([first, second], {"serial": "BK1"})
    assert conn.send_result.call_args.args[1]["code"] == "ABCDEF"
    first.runtime_data.account.manager.async_get_token.assert_not_awaited()


async def test_token_without_stored_code_has_no_code() -> None:
    conn = await _call([_entry("a", codes={"OTHER": "X"})], {"serial": "BK1"})
    assert "code" not in conn.send_result.call_args.args[1]


async def test_devices_lists_cameras_of_every_account() -> None:
    entry = _entry("a", codes={"BK1": "ABCDEF"})
    entry.runtime_data.account.manager.api.async_get_cameras = AsyncMock(
        return_value=[Camera("BK1", 1, "Door", True), Camera("BK2", 1, "Yard", False)]
    )
    conn = await _call([entry, _entry("b", ConfigEntryState.SETUP_ERROR)], {}, ws_get_devices)
    entry.runtime_data.account.manager.api.async_get_cameras.assert_awaited_once_with("at.x")
    conn.send_result.assert_called_once_with(
        1,
        [
            {
                "entry_id": "a",
                "serial": "BK1",
                "channel": 1,
                "name": "Door",
                "encrypted": True,
                "has_code": True,
            },
            {
                "entry_id": "a",
                "serial": "BK2",
                "channel": 1,
                "name": "Yard",
                "encrypted": False,
                "has_code": False,
            },
        ],
    )


def test_new_camera_reloads_the_account() -> None:
    hass, entry = MagicMock(), _entry("a")
    entry.runtime_data.cameras = [Camera("BK1", 1, "Door", True)]
    schedule_reload_if_new(hass, entry, [Camera("BK1", 2, "Door 2", True)])
    hass.config_entries.async_schedule_reload.assert_not_called()
    schedule_reload_if_new(
        hass, entry, [Camera("BK1", 1, "Door", True), Camera("BK9", 1, "New", False)]
    )
    hass.config_entries.async_schedule_reload.assert_called_once_with("a")


async def test_devices_reports_api_failure() -> None:
    entry = _entry("a")
    entry.runtime_data.account.manager.api.async_get_cameras = AsyncMock(
        side_effect=EzvizCloudError("down")
    )
    conn = await _call([entry], {}, ws_get_devices)
    assert conn.send_error.call_args.args[:2] == (1, "api_error")


def _rec_hass(entries: list[MagicMock], sessions: MagicMock) -> MagicMock:
    hass = MagicMock()
    hass.config_entries.async_entries.return_value = entries
    hass.data = {DATA_RECORDER: sessions}
    return hass


def _rec_entry(mode: str = "record") -> MagicMock:
    entry = _entry("a")
    entry.runtime_data.cameras = [Camera("BK1", 1, "Door", True)]
    entry.runtime_data.modes = {"BK1": mode}
    return entry


def test_start_opens_session_in_record_mode() -> None:
    sessions = MagicMock()
    sessions.start.return_value = "sid"
    conn = MagicMock()
    ws_recording_start(
        _rec_hass([_rec_entry()], sessions), conn, {"id": 1, "type": "x", "serial": "BK1"}
    )
    conn.send_result.assert_called_once_with(1, {"session_id": "sid"})


@pytest.mark.parametrize(("mode", "serial"), [("view", "BK1"), ("record", "UNKNOWN")])
def test_start_without_recording(mode: str, serial: str) -> None:
    sessions = MagicMock()
    conn = MagicMock()
    ws_recording_start(
        _rec_hass([_rec_entry(mode)], sessions), conn, {"id": 1, "type": "x", "serial": serial}
    )
    conn.send_result.assert_called_once_with(1, {"session_id": None})
    sessions.start.assert_not_called()


def test_start_returns_null_when_busy() -> None:
    sessions = MagicMock()
    sessions.start.return_value = None
    conn = MagicMock()
    ws_recording_start(
        _rec_hass([_rec_entry()], sessions), conn, {"id": 1, "type": "x", "serial": "BK1"}
    )
    conn.send_result.assert_called_once_with(1, {"session_id": None})


async def _run(handler, hass: MagicMock, msg: dict) -> MagicMock:  # type: ignore[no-untyped-def]
    conn = MagicMock()
    handler(hass, conn, {"id": 1, "type": "x", **msg})
    await hass.async_create_background_task.call_args.args[0]
    return conn


async def test_stop_closes_session() -> None:
    sessions = MagicMock()
    sessions.stop = AsyncMock()
    conn = await _run(ws_recording_stop, _rec_hass([], sessions), {"session_id": "sid"})
    sessions.stop.assert_awaited_once_with("sid")
    conn.send_result.assert_called_once_with(1)


def test_manual_start_records_in_view_mode() -> None:
    sessions = MagicMock()
    sessions.start.return_value = "sid"
    conn = MagicMock()
    hass = _rec_hass([_rec_entry("view")], sessions)
    ws_recording_start(hass, conn, {"id": 1, "type": "x", "serial": "BK1", "manual": True})
    conn.send_result.assert_called_once_with(1, {"session_id": "sid"})
    conn = MagicMock()
    ws_recording_start(hass, conn, {"id": 1, "type": "x", "serial": "UNKNOWN", "manual": True})
    conn.send_result.assert_called_once_with(1, {"session_id": None})


async def test_app_account_token_names_the_live_camera_and_clip_button() -> None:
    entry = _entry("a")
    entry.runtime_data.account = MagicMock()
    entry.runtime_data.modes = {"BK1": "record", "BK2": "view"}
    with patch("custom_components.ezviz_cloud.websocket.er.async_get") as registry:
        registry.return_value.async_get_entity_id = lambda domain, _platform, uid: f"{domain}.{uid}"
        conn = await _call([_entry("op"), entry], {"serial": "BK1"})
        default = await _call([entry], {})
    conn.send_result.assert_called_once_with(
        1,
        {"live_entity": "camera.BK1_live", "record_entity": "button.BK1_record", "record": True},
    )
    # Without a serial, the account's first camera.
    assert default.send_result.call_args.args[1]["live_entity"] == "camera.BK1_live"


async def test_app_account_token_needs_no_admin() -> None:
    # It only names entities; Home Assistant's own permissions guard those.
    entry = _entry("a")
    entry.runtime_data.account = MagicMock()
    entry.runtime_data.modes = {"BK1": "view"}
    with patch("custom_components.ezviz_cloud.websocket.er.async_get") as registry:
        registry.return_value.async_get_entity_id = lambda domain, _platform, uid: f"{domain}.{uid}"
        conn = await _call([entry], {"serial": "BK1"}, admin=False)
    conn.send_error.assert_not_called()
    assert conn.send_result.call_args.args[1]["live_entity"] == "camera.BK1_live"

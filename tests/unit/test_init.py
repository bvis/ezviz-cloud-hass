"""Setup: card registration and credential handling."""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components import ezviz_cloud
from custom_components.ezviz_cloud.api import (
    AccessToken,
    Camera,
    EzvizCloudAuthError,
    EzvizCloudError,
)
from custom_components.ezviz_cloud.const import CARD_URL, DATA_RECORDER, PLAYER_URL
from custom_components.ezviz_cloud.live import LiveStream, LiveStreamView
from custom_components.ezviz_cloud.recording import RecordingSessions, RecordingUploadView

DATA = {"region": "eu", "app_key": "key", "app_secret": "secret"}


async def test_setup_serves_card_with_content_hash_url() -> None:
    hass = MagicMock()
    hass.http.async_register_static_paths = AsyncMock()
    hass.async_add_executor_job = AsyncMock(side_effect=lambda fn, *args: fn(*args))
    hass.config.media_dirs = {"local": "/media"}
    hass.data = {}
    hass.http.register_view = MagicMock()
    with (
        patch.object(ezviz_cloud, "add_extra_js_url") as add_js,
        patch.object(ezviz_cloud, "async_register_commands") as register_ws,
        patch.object(ezviz_cloud, "async_track_time_interval") as track_expire,
        patch.object(ezviz_cloud.RecordingStore, "recover", return_value=2),
    ):
        assert await ezviz_cloud.async_setup(hass, {})
    assert isinstance(hass.data[DATA_RECORDER], RecordingSessions)
    views = [c.args[0] for c in hass.http.register_view.call_args_list]
    assert [type(v) for v in views] == [
        ezviz_cloud.PlayerFilesView,
        RecordingUploadView,
        LiveStreamView,
    ]
    assert views[0].url == f"{PLAYER_URL}/{{filename:.+}}"
    assert views[0].cors_allowed
    assert not views[0].requires_auth
    assert {"ezuikit.js", "LICENSE"} <= set(views[0]._files)
    assert track_expire.call_args.args[2] == timedelta(seconds=10)
    with patch.object(RecordingSessions, "expire", AsyncMock()) as expire:
        await track_expire.call_args.args[1](None)
    expire.assert_awaited_once()
    (path_cfg,) = hass.http.async_register_static_paths.await_args.args[0]
    assert path_cfg.url_path == CARD_URL
    assert path_cfg.path.endswith("frontend/ezviz-cloud-live-card.js")
    digest = hashlib.sha256(Path(path_cfg.path).read_bytes()).hexdigest()[:12]
    add_js.assert_called_once_with(hass, f"{CARD_URL}?v={digest}")
    register_ws.assert_called_once_with(hass)


async def test_player_view_serves_only_bundled_files(tmp_path: Path) -> None:
    (tmp_path / "ezuikit.js").write_text("js")
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "Decoder.wasm").write_bytes(b"wasm")
    view = ezviz_cloud.PlayerFilesView(ezviz_cloud._files(tmp_path))
    assert set(view._files) == {"ezuikit.js", "d/Decoder.wasm"}

    wasm = await view.get(MagicMock(), "d/Decoder.wasm")
    assert wasm.headers["Content-Type"] == "application/wasm"
    assert "max-age" in wasm.headers["Cache-Control"]
    js = await view.get(MagicMock(), "ezuikit.js")
    assert "Content-Type" not in js.headers
    for name in ("../__init__.py", "missing.js", "d"):
        with pytest.raises(web.HTTPNotFound):
            await view.get(MagicMock(), name)


CAMERAS = [
    Camera("BK1", 1, "Door", True),
    Camera("BK1", 2, "Door 2", True),
    Camera("BK2", 1, "Yard", False),
]


def _hass() -> MagicMock:
    hass = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)

    async def run(fn, *args):  # type: ignore[no-untyped-def]
        return fn(*args)

    hass.async_add_executor_job = run
    hass.data = {}
    return hass


async def _setup_entry(
    side_effect: Exception | None = None,
    cameras_effect: Exception | None = None,
    others: list[MagicMock] | None = None,
    devices: list[MagicMock] | None = None,
    cameras: list[Camera] | None = None,
    options: dict | None = None,
    data: dict | None = None,
) -> tuple[MagicMock, MagicMock]:
    hass = _hass()
    hass.config_entries.async_entries.return_value = others or []
    recorder = MagicMock()
    recorder.store.cleanup.return_value = 0
    hass.data[DATA_RECORDER] = recorder
    entry = MagicMock(entry_id="this", data=data or DATA, options=options or {})
    with (
        patch.object(ezviz_cloud, "async_get_clientsession"),
        patch.object(ezviz_cloud, "EzvizCloudApi") as api_cls,
        patch.object(ezviz_cloud, "async_track_time_interval") as track,
        patch.object(ezviz_cloud, "async_dispatcher_connect") as connect,
        patch.object(ezviz_cloud, "async_dispatcher_send") as send,
        patch.object(ezviz_cloud, "dr") as dr,
    ):
        dr.async_entries_for_config_entry.return_value = devices or []
        hass.device_registry = dr.async_get.return_value
        api = api_cls.return_value
        api.async_get_token = AsyncMock(
            side_effect=side_effect,
            return_value=AccessToken("at.x", dt_util.utcnow() + timedelta(days=7)),
        )
        api.async_get_cameras = AsyncMock(
            side_effect=cameras_effect, return_value=CAMERAS if cameras is None else cameras
        )
        assert await ezviz_cloud.async_setup_entry(hass, entry)
        serials = [c.serial for c in entry.runtime_data.cameras]
        assert track.call_args.args[2] == timedelta(hours=24)
        assert [c.args[1] for c in connect.call_args_list] == [
            f"ezviz_cloud_recorded_{s}" for s in serials
        ]
        # Setup cleans every camera; a saved recording cleans only its own camera.
        assert [c.args[0] for c in recorder.store.cleanup.call_args_list] == serials
        send.assert_not_called()
        if serials:
            recorder.store.cleanup.reset_mock()
            # Deleting old recordings refreshes that camera's entities.
            recorder.store.cleanup.return_value = 1
            await connect.call_args_list[-1].args[2]()
            assert [c.args[0] for c in recorder.store.cleanup.call_args_list] == serials[-1:]
            send.assert_called_once_with(hass, f"ezviz_cloud_recorded_{serials[-1]}")
    return hass, entry


async def test_setup_entry_keeps_data_and_forwards_platforms() -> None:
    hass, entry = await _setup_entry()
    data = entry.runtime_data
    assert [c.serial for c in data.cameras] == ["BK1", "BK2"]
    assert data.modes == {"BK1": "view", "BK2": "view"}
    assert all(isinstance(s, LiveStream) for s in data.streams.values())
    assert [s.camera.serial for s in data.streams.values()] == ["BK1", "BK2"]
    # Each stream reads its camera's code from the options when it opens.
    entry.options = {"codes": {"BK2": "SECRET"}}
    assert data.streams["BK2"]._code() == "SECRET"
    assert data.streams["BK1"]._code() is None
    hass.config_entries.async_forward_entry_setups.assert_awaited_once()


async def test_credentials_rejected_later_start_a_reauth() -> None:
    hass, entry = await _setup_entry()
    entry.async_start_reauth.assert_not_called()
    manager = entry.runtime_data.account.manager
    manager.api.async_get_token.side_effect = EzvizCloudAuthError("10030")
    with pytest.raises(EzvizCloudAuthError):
        await manager.async_get_token(rejected="at.x")
    entry.async_start_reauth.assert_called_once_with(hass)


async def test_setup_entry_on_the_app_account() -> None:
    with patch.object(ezviz_cloud, "AppAccount") as app_cls:
        app_cls.return_value.async_cameras = AsyncMock(return_value=CAMERAS)
        hass, entry = await _setup_entry(data={"account": "me@x"})
    app_cls.assert_called_once_with(hass, "me@x")
    assert entry.runtime_data.account is app_cls.return_value
    assert [c.serial for c in entry.runtime_data.cameras] == ["BK1", "BK2"]


async def test_setup_entry_drops_the_identifier_0_10_0_borrowed() -> None:
    borrowed = MagicMock(id="d1", identifiers={("ezviz_cloud", "BK1"), ("ezviz", "BK1")})
    clean = MagicMock(id="d2", identifiers={("ezviz_cloud", "BK2")})
    foreign = MagicMock(id="d3", identifiers={("other", "X")})
    hass, _ = await _setup_entry(devices=[borrowed, clean, foreign])
    hass.device_registry.async_update_device.assert_called_once_with(
        "d1", new_identifiers={("ezviz_cloud", "BK1")}
    )


async def test_setup_entry_removes_devices_of_cameras_no_longer_listed() -> None:
    gone = MagicMock(id="d1", identifiers={("ezviz_cloud", "OLD")})
    kept = MagicMock(id="d2", identifiers={("ezviz_cloud", "BK1")})
    hass, _ = await _setup_entry(devices=[gone, kept])
    hass.device_registry.async_remove_device.assert_called_once_with("d1")


async def test_setup_entry_keeps_devices_when_the_list_comes_back_empty() -> None:
    gone = MagicMock(id="d1", identifiers={("ezviz_cloud", "OLD")})
    hass, entry = await _setup_entry(devices=[gone], cameras=[])
    hass.device_registry.async_remove_device.assert_not_called()
    assert entry.runtime_data.cameras == []


@pytest.mark.parametrize(("serial", "removable"), [("BK1", False), ("OLD", True)])
async def test_only_unlisted_devices_can_be_deleted(serial: str, removable: bool) -> None:
    entry = MagicMock()
    entry.runtime_data.cameras = CAMERAS
    device = MagicMock(identifiers={("ezviz_cloud", serial)})
    assert (
        await ezviz_cloud.async_remove_config_entry_device(MagicMock(), entry, device) is removable
    )


async def test_setup_entry_skips_cameras_of_another_account() -> None:
    other = MagicMock(entry_id="other", state=ConfigEntryState.LOADED)
    other.runtime_data.cameras = [Camera("BK1", 1, "Door", True)]
    not_loaded = MagicMock(entry_id="broken", state=ConfigEntryState.SETUP_ERROR)
    _, entry = await _setup_entry(others=[other, not_loaded])
    assert [c.serial for c in entry.runtime_data.cameras] == ["BK2"]


@pytest.mark.parametrize(
    ("kwargs", "raised"),
    [
        ({"side_effect": EzvizCloudAuthError("bad")}, ConfigEntryAuthFailed),
        ({"side_effect": EzvizCloudError("down")}, ConfigEntryNotReady),
        ({"cameras_effect": EzvizCloudError("down")}, ConfigEntryNotReady),
    ],
)
async def test_setup_entry_errors(kwargs: dict, raised: type[Exception]) -> None:
    with pytest.raises(raised):
        await _setup_entry(**kwargs)


async def test_setup_entry_auth_failure_is_translated() -> None:
    with pytest.raises(ConfigEntryAuthFailed) as raised:
        await _setup_entry(side_effect=EzvizCloudAuthError("bad"))
    assert raised.value.translation_key == "invalid_auth"
    assert raised.value.translation_placeholders == {"error": "bad"}


async def test_setup_entry_not_ready_is_translated() -> None:
    with pytest.raises(ConfigEntryNotReady) as raised:
        await _setup_entry(side_effect=EzvizCloudError("down"))
    assert raised.value.translation_key == "cannot_connect"
    assert raised.value.translation_placeholders == {"error": "down"}


async def test_unload() -> None:
    hass = _hass()
    entry = MagicMock()
    stream = MagicMock(async_close=AsyncMock())
    entry.runtime_data.streams = {"BK1": stream}
    assert await ezviz_cloud.async_unload_entry(hass, entry)
    stream.async_close.assert_awaited_once()
    hass.config_entries.async_unload_platforms.assert_awaited_once()


async def test_setup_entry_keeps_the_stream_token_across_restarts() -> None:
    hass, entry = await _setup_entry()
    # First start: a token is made, stored and given to every stream.
    stored = hass.config_entries.async_update_entry.call_args.kwargs["options"]["stream_token"]
    assert {s.token for s in entry.runtime_data.streams.values()} == {stored}
    # Later starts reuse it, so the addresses other apps hold keep working.
    hass, entry = await _setup_entry(options={"stream_token": "kept"})
    hass.config_entries.async_update_entry.assert_not_called()
    assert {s.token for s in entry.runtime_data.streams.values()} == {"kept"}


def _issues(hass: MagicMock) -> ir.IssueRegistry:
    """Home Assistant's own repairs registry, without its file."""
    registry = hass.data[ir.DATA_REGISTRY] = ir.IssueRegistry(hass)
    registry._store = MagicMock()
    return registry


async def test_a_code_that_does_not_fit_shows_a_repair_until_the_video_reads() -> None:
    hass, entry = await _setup_entry(options={"codes": {"BK1": "WRONG1", "BK2": "OTHER2"}})
    registry = _issues(hass)
    streams = entry.runtime_data.streams
    for stream in streams.values():
        stream._on_code_checked(False)
    assert {i for _, i in registry.issues} == {"wrong_code_this_BK1", "wrong_code_this_BK2"}
    issue = registry.async_get_issue("ezviz_cloud", "wrong_code_this_BK1")
    assert issue is not None
    assert issue.translation_placeholders == {
        "name": streams["BK1"].camera.name,
        "serial": "BK1",
    }
    # Only the camera whose video reads again loses its repair.
    streams["BK1"]._on_code_checked(True)
    assert {i for _, i in registry.issues} == {"wrong_code_this_BK2"}


async def test_an_ignored_repair_stays_ignored_until_the_entry_is_removed() -> None:
    hass, entry = await _setup_entry(options={"codes": {"BK1": "WRONG1"}})
    registry = _issues(hass)
    told = entry.runtime_data.streams["BK1"]._on_code_checked
    told(False)
    with patch("homeassistant.helpers.issue_registry.ha_version", "2026.12.0"):
        registry.async_ignore("ezviz_cloud", "wrong_code_this_BK1", True)
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    await ezviz_cloud.async_unload_entry(hass, entry)
    told(False)  # opened again after a reload, still with the same code
    issue = registry.async_get_issue("ezviz_cloud", "wrong_code_this_BK1")
    assert issue is not None
    assert issue.dismissed_version
    # Another account that lists the same camera leaves this one's repair alone.
    other = MagicMock(entry_id="other", options=entry.options)
    await ezviz_cloud.async_remove_entry(hass, other)
    assert registry.issues
    await ezviz_cloud.async_remove_entry(hass, entry)
    assert not registry.issues


@pytest.mark.parametrize(
    "path", sorted((Path(ezviz_cloud.__file__).parent / "translations").glob("*.json"))
)
def test_the_repair_text_uses_only_what_it_is_given(path: Path) -> None:
    text = json.loads(path.read_text())["issues"]["wrong_code"]
    assert "Door" in text["title"].format(name="Door", serial="BK1")
    assert "Door (BK1)" in text["description"].format(name="Door", serial="BK1")

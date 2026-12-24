"""Where cameras and video come from: the Open Platform app or the EZVIZ app account."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.util import dt as dt_util

from custom_components.ezviz_cloud import account
from custom_components.ezviz_cloud.account import AppAccount, OpenPlatformAccount
from custom_components.ezviz_cloud.api import (
    AccessToken,
    Camera,
    EzvizCloudError,
    EzvizCloudTokenError,
)
from custom_components.ezviz_cloud.token import TokenManager

CAM = Camera("BK1", 1, "Door", True)


async def test_open_platform_lists_and_streams() -> None:
    manager = TokenManager(MagicMock())
    manager.async_get_token = AsyncMock(return_value=MagicMock(token="at.x"))
    manager.api.async_get_cameras = AsyncMock(return_value=[CAM])
    manager.api.async_live_url = AsyncMock(return_value="wss://x/live?a=1")
    source = OpenPlatformAccount(MagicMock(), manager)
    assert await source.async_cameras() == [CAM]
    manager.api.async_get_cameras.assert_awaited_once_with("at.x")

    async def fake_stream(_session: object, url: str):  # type: ignore[no-untyped-def]
        assert url == "wss://x/live?a=1"
        yield b"ps"

    with (
        patch.object(account, "async_iter_stream", fake_stream),
        patch.object(account, "async_get_clientsession"),
    ):
        assert [d async for d in source.async_stream(CAM, "CODE")] == [b"ps"]
    manager.api.async_live_url.assert_awaited_once_with("at.x", "BK1", 1, "CODE")


async def test_open_platform_asks_for_another_token_when_ezviz_refuses_it() -> None:
    later = dt_util.utcnow() + timedelta(days=6)
    api = MagicMock()
    api.async_get_token = AsyncMock(side_effect=[AccessToken(f"at.{n}", later) for n in (1, 2, 3)])
    api.async_get_cameras = AsyncMock(side_effect=[EzvizCloudTokenError("10002"), [CAM]])
    api.async_live_url = AsyncMock(side_effect=[EzvizCloudTokenError("10002"), "wss://x/live?a=1"])
    source = OpenPlatformAccount(MagicMock(), TokenManager(api))
    assert await source.async_cameras() == [CAM]
    assert [c.args for c in api.async_get_cameras.await_args_list] == [("at.1",), ("at.2",)]
    assert api.async_get_token.await_count == 2

    async def fake_stream(_session: object, _url: str):  # type: ignore[no-untyped-def]
        yield b"ps"

    with (
        patch.object(account, "async_iter_stream", fake_stream),
        patch.object(account, "async_get_clientsession"),
    ):
        assert [d async for d in source.async_stream(CAM, None)] == [b"ps"]
    assert [c.args[0] for c in api.async_live_url.await_args_list] == ["at.2", "at.3"]
    assert api.async_get_token.await_count == 3


def _app(
    state: ConfigEntryState = ConfigEntryState.LOADED, data: dict | None = None
) -> tuple[AppAccount, MagicMock]:
    hass = MagicMock()
    entry = MagicMock(state=state)
    entry.runtime_data.data = data
    hass.config_entries.async_entry_for_domain_unique_id.return_value = entry
    return AppAccount(hass, "me@x"), entry


async def test_app_account_lists_the_official_integrations_cameras() -> None:
    source, _ = _app(
        data={"BK1": {"name": "Door", "encrypted": True}, "BK2": {"name": None}},
    )
    assert await source.async_cameras() == [
        CAM,
        Camera("BK2", 1, "BK2", False),
    ]
    source._hass.config_entries.async_entry_for_domain_unique_id.assert_called_with("ezviz", "me@x")
    assert await _app(data=None)[0].async_cameras() == []


async def test_app_account_needs_the_official_integration_loaded() -> None:
    source, _ = _app(ConfigEntryState.SETUP_RETRY)
    with pytest.raises(EzvizCloudError, match="not loaded"):
        await source.async_cameras()
    source._hass.config_entries.async_entry_for_domain_unique_id.return_value = None
    with pytest.raises(EzvizCloudError, match="not loaded"):
        await source.async_cameras()


class _FakeVtm:
    """Stands in for the library's stream client, read from the worker thread."""

    def __init__(self, payloads: list[bytes], error: Exception | None = None) -> None:
        self.payloads = payloads
        self.error = error
        self.closed = threading.Event()
        self.started = False

    def __enter__(self) -> _FakeVtm:
        return self

    def __exit__(self, *_args: object) -> None:
        self.closed.set()

    def start(self) -> None:
        self.started = True

    def close(self) -> None:
        self.closed.set()

    def iter_payloads(self) -> Iterator[bytes]:
        yield from self.payloads
        if self.error is not None:
            raise self.error


@contextlib.contextmanager
def _vtm(fake: _FakeVtm) -> Iterator[MagicMock]:
    opener = MagicMock(return_value=fake)
    with patch("pyezvizapi.open_cloud_stream", opener, create=True):
        yield opener


async def test_app_account_streams_what_the_camera_sends() -> None:
    source, entry = _app()
    fake = _FakeVtm([b"a", b"", b"b"])
    with _vtm(fake) as opener:
        assert [d async for d in source.async_stream(CAM, "CODE")] == [b"a", b"b"]
    opener.assert_called_once_with(
        entry.runtime_data.ezviz_client, "BK1", channel=None, timeout=20.0
    )
    assert fake.started
    assert fake.closed.wait(1)


async def test_app_account_asks_for_another_channel_by_number() -> None:
    source, entry = _app()
    with _vtm(_FakeVtm([b"a"])) as opener:
        assert [d async for d in source.async_stream(replace(CAM, channel=2), None)] == [b"a"]
    opener.assert_called_once_with(entry.runtime_data.ezviz_client, "BK1", channel=2, timeout=20.0)


@pytest.mark.parametrize(
    ("fake", "message"),
    [
        (_FakeVtm([b"a"], OSError("reset")), "Live stream failed: reset"),
        (_FakeVtm([]), "No video received"),
    ],
)
async def test_app_account_stream_errors(fake: _FakeVtm, message: str) -> None:
    source, _ = _app()
    got: list[bytes] = []
    with _vtm(fake), pytest.raises(EzvizCloudError, match=message):
        async for data in source.async_stream(CAM, None):
            got.append(data)
    assert got == fake.payloads


async def test_app_account_closing_the_stream_stops_the_reader() -> None:
    source, _ = _app()
    release = threading.Event()

    class _Endless(_FakeVtm):
        def iter_payloads(self) -> Iterator[bytes]:
            yield b"a"
            # Blocks like a socket read until the stream is closed from the loop.
            self.closed.wait(5)
            release.set()
            yield b"late"  # arrived as the close landed: dropped

    fake = _Endless([])
    with _vtm(fake):
        stream = source.async_stream(CAM, None)
        assert await anext(stream) == b"a"
        await stream.aclose()
    # The reader wakes up and ends quietly: closing was on purpose.
    assert release.wait(1)


def test_pyezvizapi_still_has_the_stream_we_call() -> None:
    import inspect

    from pyezvizapi import open_cloud_stream  # type: ignore[attr-defined]

    # Called as open_cloud_stream(client, serial, channel=..., timeout=...).
    signature = inspect.signature(open_cloud_stream)
    signature.bind(object(), "BK1", channel=2, timeout=20.0)
    returned = signature.return_annotation
    if not inspect.isclass(returned):
        returned = getattr(inspect.getmodule(open_cloud_stream), returned)
    stream = returned
    for method in ("start", "iter_payloads", "close", "__enter__", "__exit__"):
        assert callable(getattr(stream, method))

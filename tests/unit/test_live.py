"""The shared live stream: one open per camera, keyframe starts, linger, cooldown, the view."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from collections.abc import AsyncIterator, Callable
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web

from custom_components.ezviz_cloud import live
from custom_components.ezviz_cloud.api import Camera, EzvizCloudError
from custom_components.ezviz_cloud.live import (
    EzvizCloudCooldownError,
    LiveStream,
    LiveStreamView,
    async_grab_jpeg,
    async_read,
    ffmpeg_binary,
    find_stream,
)

from .test_snapshot import CLEAR_SET, IMKH, NOISE_SET, PACK, _gop, _pes, _psm

CAM = Camera("BK1", 1, "Door", True)
KEY, FRAME = _gop(b"key"), PACK + _pes(b"p")


def _hass() -> MagicMock:
    hass = MagicMock()
    hass.async_create_background_task = lambda coro, _name: asyncio.create_task(coro)

    async def run(fn, *args):  # type: ignore[no-untyped-def]
        return fn(*args)

    hass.async_add_executor_job = run
    return hass


def _stream(
    code: str | None = None, on_code_checked: Callable[[bool], None] | None = None
) -> LiveStream:
    account = MagicMock()
    account.async_stream = lambda camera, code: _Upstream.current(camera, code)
    return LiveStream(_hass(), account, CAM, lambda: code, on_code_checked=on_code_checked)


class _Upstream:
    """Stands in for the account's stream: yields what the test feeds it."""

    current: _Upstream

    def __init__(self) -> None:
        self.queue: asyncio.Queue[bytes | Exception | None] = asyncio.Queue()
        self.opens = 0
        self.closed = 0
        self.args: list[tuple[Camera, str | None]] = []

    async def __call__(self, camera: Camera, code: str | None) -> AsyncIterator[bytes]:
        self.opens += 1
        self.args.append((camera, code))
        try:
            while (item := await self.queue.get()) is not None:
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            self.closed += 1


@pytest.fixture
def upstream() -> _Upstream:
    _Upstream.current = fake = _Upstream()
    return fake


async def _take(frames: AsyncIterator[bytes], n: int) -> list[bytes]:
    return [await anext(frames) for _ in range(n)]


async def test_readers_share_one_stream_and_start_at_a_keyframe(upstream: _Upstream) -> None:
    stream = _stream()
    first = stream.frames()
    pending = asyncio.ensure_future(_take(first, 2))
    await asyncio.sleep(0)
    upstream.queue.put_nowait(IMKH + FRAME + KEY + FRAME + PACK)
    # A pack before the first keyframe is never handed out.
    assert await pending == [KEY, FRAME]
    assert stream.active

    second = stream.frames()
    late = asyncio.ensure_future(_take(second, 1))
    await asyncio.sleep(0)
    # The pack left open by the trailing PACK above completes into FRAME.
    upstream.queue.put_nowait(_pes(b"p") + KEY + PACK)
    assert await anext(first) == FRAME
    assert await late == [KEY]  # the second reader waits for the next keyframe
    assert upstream.opens == 1
    assert upstream.args == [(CAM, None)]
    await first.aclose()
    await second.aclose()
    await stream.async_close()


async def test_stream_lingers_after_the_last_reader_then_closes(
    upstream: _Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live, "LINGER", 0.01)
    stream = _stream()
    async with contextlib.aclosing(stream.frames()) as frames:
        pending = asyncio.ensure_future(anext(frames))
        await asyncio.sleep(0)
        upstream.queue.put_nowait(KEY + PACK)
        assert await pending == KEY
    assert stream.active  # still open: a reader arriving now reuses it
    async with contextlib.aclosing(stream.frames()) as frames:
        pending = asyncio.ensure_future(anext(frames))
        await asyncio.sleep(0)
        upstream.queue.put_nowait(FRAME + KEY + PACK)
        assert await pending == KEY
    assert upstream.opens == 1
    await asyncio.sleep(0.05)
    assert not stream.active
    assert upstream.closed == 1


async def test_linger_stop_without_a_keyframe_cools_down(
    upstream: _Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    # HA's stream worker gave up waiting for a picture and left (#24): its retries
    # must not wake the camera again.
    monkeypatch.setattr(live, "LINGER", 0.01)
    stream = _stream()
    stream.no_video_listeners.add(listener := MagicMock())
    frames = stream.frames()
    pending = asyncio.ensure_future(anext(frames))
    await asyncio.sleep(0)
    upstream.queue.put_nowait(FRAME + PACK)  # packs, but never a keyframe
    await asyncio.sleep(0.01)
    pending.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await pending
    await frames.aclose()
    await asyncio.sleep(0.05)
    assert not stream.active
    assert stream._cooldown_until > 0
    listener.assert_called_once_with()
    with pytest.raises(EzvizCloudCooldownError):
        await anext(stream.frames())
    assert upstream.opens == 1


async def test_linger_stop_after_video_does_not_cool_down(
    upstream: _Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live, "LINGER", 0.01)
    stream = _stream()
    stream.no_video_listeners.add(listener := MagicMock())
    async with contextlib.aclosing(stream.frames()) as frames:
        pending = asyncio.ensure_future(anext(frames))
        await asyncio.sleep(0)
        upstream.queue.put_nowait(KEY + PACK)
        assert await pending == KEY
    await asyncio.sleep(0.05)
    assert not stream.active
    assert stream._cooldown_until == 0
    listener.assert_not_called()


async def test_failed_open_reaches_readers_and_starts_a_cooldown(upstream: _Upstream) -> None:
    stream = _stream()
    upstream.queue.put_nowait(EzvizCloudError("5405"))
    stream.no_video_listeners.add(listener := MagicMock())
    with pytest.raises(EzvizCloudError, match="5405"):
        await anext(stream.frames())
    with pytest.raises(EzvizCloudCooldownError, match="a moment ago"):
        await anext(stream.frames())
    assert upstream.opens == 1
    listener.assert_called_once_with()


async def test_a_failed_open_again_after_a_cut_leaves_the_workers(upstream: _Upstream) -> None:
    # The reader that had video is still connected, and so is the stream worker
    # reading it: only the cooldown applies.
    stream = _stream()
    upstream.queue.put_nowait(EzvizCloudError("5405"))
    stream.no_video_listeners.add(listener := MagicMock())
    with pytest.raises(EzvizCloudError, match="5405"):
        await anext(stream.frames(again=True))
    assert stream._cooldown_until > 0
    listener.assert_not_called()


async def test_stream_without_video_also_cools_down(upstream: _Upstream) -> None:
    stream = _stream()
    upstream.queue.put_nowait(IMKH)
    upstream.queue.put_nowait(None)
    with pytest.raises(EzvizCloudError, match="no video"):
        await anext(stream.frames())
    assert stream._cooldown_until > 0


async def test_stream_that_ends_after_video_ends_its_readers(upstream: _Upstream) -> None:
    stream = _stream()
    frames = stream.frames()
    pending = asyncio.ensure_future(anext(frames))
    await asyncio.sleep(0)
    upstream.queue.put_nowait(KEY + PACK)
    assert await pending == KEY
    upstream.queue.put_nowait(None)
    with pytest.raises(StopAsyncIteration):
        await anext(frames)
    assert stream._cooldown_until == 0


async def test_report_shows_what_waits_while_no_frame_came(
    upstream: _Upstream, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=live.__name__)
    monkeypatch.setattr(live, "_REPORT_EVERY", 0)
    stream = _stream()
    frames = stream.frames()
    pending = asyncio.ensure_future(anext(frames))
    await asyncio.sleep(0)
    upstream.queue.put_nowait(PACK + _psm())
    upstream.queue.put_nowait(None)
    with pytest.raises(EzvizCloudError):
        await pending
    assert "no frame yet" in caplog.text
    assert "bytes waiting, stream ids [ba bc]" in caplog.text
    # With a code the first group is dropped, so one group is still no frame.
    caplog.clear()
    stream = _stream("ABCDEF")
    frames = stream.frames()
    pending = asyncio.ensure_future(anext(frames))
    await asyncio.sleep(0)
    upstream.queue.put_nowait(KEY + PACK)
    upstream.queue.put_nowait(None)
    with pytest.raises(EzvizCloudError):
        await pending
    assert "1 groups" in caplog.text
    assert "no frame yet" in caplog.text


async def test_close_stops_the_stream_without_a_cooldown(upstream: _Upstream) -> None:
    stream = _stream()
    frames = stream.frames()
    pending = asyncio.ensure_future(anext(frames))
    await asyncio.sleep(0)
    await stream.async_close()
    with pytest.raises(StopAsyncIteration):
        await pending
    assert stream._cooldown_until == 0
    assert not stream.active
    await stream.async_close()  # nothing open: no-op


async def test_video_track_hands_on_one_of_two_video_streams(
    upstream: _Upstream, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=live.__name__)
    monkeypatch.setattr(live, "_REPORT_EVERY", 0)
    first, second = _pes(b"lens1"), _pes(b"lens2", 0xE1)
    both = PACK + _psm() + first + second
    stream = _stream()
    assert stream.track == 0
    async with contextlib.aclosing(stream.frames()) as frames:
        upstream.queue.put_nowait(both + PACK)
        assert await anext(frames) == both  # as the camera sent it
    await stream.async_close()

    stream.track = 2
    async with contextlib.aclosing(stream.frames()) as frames:
        upstream.queue.put_nowait(both + PACK)
        assert await anext(frames) == PACK + _psm() + second
    await stream.async_close()
    # Two readers of one stream, each with its own lens: the camera opens once.
    stream.track = 1
    async with (
        contextlib.aclosing(stream.frames()) as lens1,
        contextlib.aclosing(stream.frames(live.OTHER_TRACK)) as lens2,
    ):
        # Both readers wait before anything arrives.
        waiting = [asyncio.ensure_future(anext(lens1)), asyncio.ensure_future(anext(lens2))]
        await asyncio.sleep(0)
        upstream.queue.put_nowait(both + PACK)
        assert await asyncio.gather(*waiting) == [PACK + _psm() + first, PACK + _psm() + second]
        # The setting changes: each reader swaps lens without reconnecting.
        stream.track = 2
        upstream.queue.put_nowait(both + PACK)
        # The pack left open by the first batch comes first, then the new one.
        assert await _take(lens1, 2) == [PACK, PACK + _psm() + second]
        assert await _take(lens2, 2) == [PACK, PACK + _psm() + first]
    await stream.async_close()
    assert upstream.opens == 3
    assert "video track as sent" in caplog.text
    assert "video track 2" in caplog.text
    assert "so far" in caplog.text
    assert "e1: 1 packets" in caplog.text


async def test_code_decrypts_and_skips_the_first_group(upstream: _Upstream) -> None:
    stream = _stream("SECRET")
    calls = []

    def fake_decrypt(
        packs: list[bytes], code: str, codec: str, header: int | None = None
    ) -> list[bytes]:
        calls.append((code, codec))
        return [p.upper() for p in packs]

    with patch.object(live, "decrypt_packs", fake_decrypt):
        frames = stream.frames()
        pending = asyncio.ensure_future(anext(frames))
        await asyncio.sleep(0)
        upstream.queue.put_nowait(IMKH + _gop(b"stale") + KEY + PACK)
        assert await pending == KEY.upper()
        await frames.aclose()
    assert calls == [("SECRET", "hevc")]
    await stream.async_close()


async def _first_frame(stream: LiveStream, upstream: _Upstream, data: bytes) -> bytes:
    frames = stream.frames()
    pending = asyncio.ensure_future(anext(frames))
    await asyncio.sleep(0)
    upstream.queue.put_nowait(data)
    try:
        return await pending
    finally:
        await frames.aclose()
        await stream.async_close()


async def test_a_code_on_video_that_is_not_encrypted_is_left_out(
    upstream: _Upstream, caplog: pytest.LogCaptureFixture
) -> None:
    """Decrypting clear video turns it into noise: it is handed on as it came."""
    caplog.set_level(logging.DEBUG)
    stream = _stream("SECRET")
    key, later = _gop(CLEAR_SET), PACK + _pes(b"later")

    def garble(
        packs: list[bytes], code: str | None, codec: str, header: int | None = None
    ) -> list[bytes]:
        return [p.replace(CLEAR_SET, NOISE_SET).upper() if code else p for p in packs]

    with patch.object(live, "decrypt_packs", garble):
        frames = stream.frames()
        pending = asyncio.ensure_future(anext(frames))
        await asyncio.sleep(0)
        upstream.queue.put_nowait(IMKH + _gop(b"stale") + key + later + PACK)
        assert await pending == key
        # The rest of this open is not decrypted either.
        assert await anext(frames) == later
        await frames.aclose()
        await stream.async_close()
        assert await _first_frame(stream, upstream, IMKH + _gop(b"stale") + key + PACK) == key
    assert "as sent: yes, after decrypting with the code: no" in caplog.text
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1  # once, not at every open
    assert "Door (BK1) sends video that is not encrypted" in warnings[0].getMessage()


async def test_the_code_is_tried_on_the_first_keyframe_that_has_a_parameter_set(
    upstream: _Upstream,
) -> None:
    """A keyframe without one (its track was filtered out) doesn't end the check."""
    stream = _stream("SECRET")
    bare, key = _gop(b"bare"), _gop(CLEAR_SET)

    def garble(
        packs: list[bytes], code: str | None, codec: str, header: int | None = None
    ) -> list[bytes]:
        return [p.replace(CLEAR_SET, NOISE_SET) if code else p for p in packs]

    with patch.object(live, "decrypt_packs", garble):
        frames = stream.frames()
        pending = asyncio.ensure_future(anext(frames))
        await asyncio.sleep(0)
        upstream.queue.put_nowait(IMKH + _gop(b"stale") + bare + key + PACK)
        assert await pending == bare
        assert await anext(frames) == key
        await frames.aclose()
    await stream.async_close()


async def test_a_code_that_does_not_fit_is_reported(
    upstream: _Upstream, caplog: pytest.LogCaptureFixture
) -> None:
    stream = _stream("WRONG")
    key = _gop(NOISE_SET)
    with patch.object(live, "decrypt_packs", lambda packs, code, codec, header: packs):
        assert await _first_frame(stream, upstream, IMKH + _gop(b"stale") + key + PACK) == key
    assert "saved for Door (BK1) does not decrypt its video" in caplog.text


async def test_a_code_that_fits_says_nothing(
    upstream: _Upstream, caplog: pytest.LogCaptureFixture
) -> None:
    stream = _stream("RIGHT")
    key = _gop(NOISE_SET)

    def decrypt(
        packs: list[bytes], code: str | None, codec: str, header: int | None = None
    ) -> list[bytes]:
        return [p.replace(NOISE_SET, CLEAR_SET) for p in packs]

    with patch.object(live, "decrypt_packs", decrypt):
        assert await _first_frame(stream, upstream, IMKH + _gop(b"stale") + key + PACK) == _gop(
            CLEAR_SET
        )
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]


async def test_an_encrypted_nal_header_is_found_at_the_first_keyframe(
    upstream: _Upstream, caplog: pytest.LogCaptureFixture
) -> None:
    """The DB1 doorbell encrypts the H.264 NAL header too: nothing reads as sent."""
    caplog.set_level(logging.DEBUG)
    stream = _stream("RIGHT")
    hidden, clear = b"\x00\x00\x01\x9c\x3b\x51\xe0", b"\x00\x00\x01\x67\x64\x00\x1f"
    key, later = _gop(hidden, 0x1B), PACK + _pes(b"later")
    sizes: list[tuple[bytes, str, str]] = []
    headers: list[int | None] = []

    def size(pack: bytes, code: str, codec: str) -> int:
        sizes.append((pack, code, codec))
        return 0

    def decrypt(
        packs: list[bytes], code: str | None, codec: str, header: int | None = None
    ) -> list[bytes]:
        headers.append(header)
        return [p.replace(hidden, clear) for p in packs]

    with (
        patch.object(live, "nal_header_size", size),
        patch.object(live, "decrypt_packs", decrypt),
    ):
        frames = stream.frames()
        pending = asyncio.ensure_future(anext(frames))
        await asyncio.sleep(0)
        upstream.queue.put_nowait(IMKH + _gop(b"stale", 0x1B) + key + later + PACK)
        assert await pending == _gop(clear, 0x1B)
        assert await anext(frames) == later
        await frames.aclose()
    await stream.async_close()
    assert sizes == [(key, "RIGHT", "h264")]  # asked once, at the first keyframe
    assert headers
    assert set(headers) == {0}
    assert "0 clear NAL header bytes" in caplog.text
    assert "as sent: no, after decrypting with the code: yes" in caplog.text
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]


@pytest.mark.parametrize(
    ("sent", "decrypted", "readable"),
    [
        (NOISE_SET, NOISE_SET, [False]),  # wrong code
        (NOISE_SET, CLEAR_SET, [True]),  # right code
        (CLEAR_SET, NOISE_SET, [True]),  # not encrypted: it plays without the code
        (b"no parameter set", b"no parameter set", []),  # nothing to judge by
    ],
)
async def test_each_open_tells_whether_the_video_can_be_read(
    upstream: _Upstream, sent: bytes, decrypted: bytes, readable: list[bool]
) -> None:
    told: list[bool] = []
    stream = _stream("CODE", told.append)
    with patch.object(
        live, "decrypt_packs", lambda packs, *_: [p.replace(sent, decrypted) for p in packs]
    ):
        await _first_frame(stream, upstream, IMKH + _gop(b"stale") + _gop(sent) + PACK)
    assert told == readable


async def test_a_code_changed_while_it_was_tried_is_not_told(upstream: _Upstream) -> None:
    told: list[bool] = []
    stream = _stream("OLD", told.append)

    def decrypt(
        packs: list[bytes], code: str | None, codec: str, header: int | None = None
    ) -> list[bytes]:
        stream._code = lambda: None  # removed in the options meanwhile
        return packs

    with patch.object(live, "decrypt_packs", decrypt):
        await _first_frame(stream, upstream, IMKH + _gop(b"stale") + _gop(NOISE_SET) + PACK)
    assert told == []


async def test_without_a_code_nothing_is_told(upstream: _Upstream) -> None:
    told: list[bool] = []
    await _first_frame(
        _stream(None, told.append), upstream, IMKH + _gop(b"stale") + _gop(NOISE_SET) + PACK
    )
    assert told == []


async def test_a_reader_that_falls_behind_is_dropped(
    upstream: _Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live, "_MAX_BACKLOG", 2)
    stream = _stream()
    frames = stream.frames()
    pending = asyncio.ensure_future(anext(frames))
    await asyncio.sleep(0)
    upstream.queue.put_nowait(KEY + FRAME + FRAME + FRAME + PACK)
    with pytest.raises(EzvizCloudError, match="fell behind"):
        await pending
        await _take(frames, 3)
    await stream.async_close()


async def test_read_collects_seconds_of_video(upstream: _Upstream) -> None:
    stream = _stream()
    reading = asyncio.ensure_future(async_read(stream, 0, 1_000_000))
    await asyncio.sleep(0)
    upstream.queue.put_nowait(KEY + FRAME + PACK)
    assert await reading == KEY  # zero seconds: the keyframe only
    await stream.async_close()


async def test_read_stops_at_max_bytes(upstream: _Upstream) -> None:
    stream = _stream()
    reading = asyncio.ensure_future(async_read(stream, 60, 1))
    await asyncio.sleep(0)
    upstream.queue.put_nowait(KEY + FRAME + PACK)
    assert await reading == KEY
    await stream.async_close()


async def test_read_errors(upstream: _Upstream, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live, "_STALL_MARGIN", 0.01)
    stream = _stream()
    with pytest.raises(EzvizCloudError, match="asleep"):
        await async_read(stream, 0, 10)
    await stream.async_close()

    stream = _stream()
    upstream.queue.put_nowait(KEY)  # a keyframe that never completes, then the end
    upstream.queue.put_nowait(None)
    with pytest.raises(EzvizCloudError, match="no video"):
        await async_read(stream, 5, 10)


async def test_read_keeps_what_arrived_before_a_stall(
    upstream: _Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live, "_STALL_MARGIN", 0.01)
    stream = _stream()
    reading = asyncio.ensure_future(async_read(stream, 0.05, 1_000_000))
    await asyncio.sleep(0)
    upstream.queue.put_nowait(KEY + PACK)  # then nothing more: the stream stalls
    assert await reading == KEY
    await stream.async_close()


async def test_read_of_a_stream_that_ends_before_a_keyframe(upstream: _Upstream) -> None:
    stream = _stream()
    reading = asyncio.ensure_future(async_read(stream, 60, 1_000_000))
    await asyncio.sleep(0)
    upstream.queue.put_nowait(FRAME + PACK)
    upstream.queue.put_nowait(None)
    # Packs without a keyframe are no video at all.
    with pytest.raises(EzvizCloudError, match="no video"):
        await reading

    # A reader that joins after the keyframe and sees the stream end first.
    stream = _stream()
    async with contextlib.aclosing(stream.frames()) as frames:
        pending = asyncio.ensure_future(anext(frames))
        await asyncio.sleep(0)
        upstream.queue.put_nowait(KEY + PACK)
        assert await pending == KEY
        late = asyncio.ensure_future(async_read(stream, 60, 1_000_000))
        await asyncio.sleep(0)
        upstream.queue.put_nowait(_pes(b"p") + FRAME + PACK)
        upstream.queue.put_nowait(None)
        with pytest.raises(EzvizCloudError, match="before its first keyframe"):
            await late


async def test_read_ends_with_the_stream(upstream: _Upstream) -> None:
    stream = _stream()
    reading = asyncio.ensure_future(async_read(stream, 60, 1_000_000))
    await asyncio.sleep(0)
    upstream.queue.put_nowait(KEY + PACK)
    upstream.queue.put_nowait(None)
    assert await reading == KEY


async def test_grab_jpeg_decodes_the_first_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    read = AsyncMock(return_value=b"ps")
    to_jpeg = AsyncMock(return_value=b"\xff\xd8")
    monkeypatch.setattr(live, "async_read", read)
    monkeypatch.setattr(live, "async_ps_to_jpeg", to_jpeg)
    monkeypatch.setattr(live, "ffmpeg_binary", lambda _hass: "/ffmpeg")
    stream = MagicMock()
    assert await async_grab_jpeg(MagicMock(), stream) == b"\xff\xd8"
    read.assert_awaited_once_with(stream, 1, 700_000)
    to_jpeg.assert_awaited_once_with(b"ps", "/ffmpeg")


def test_ffmpeg_binary_comes_from_ha_ffmpeg_manager() -> None:
    fake = MagicMock()
    fake.get_ffmpeg_manager.return_value.binary = "/opt/ffmpeg"
    with patch.dict(sys.modules, {"homeassistant.components.ffmpeg": fake}):
        assert ffmpeg_binary(MagicMock()) == "/opt/ffmpeg"


def test_find_stream_looks_in_loaded_entries() -> None:
    hass = MagicMock()
    stream = MagicMock()
    entry = MagicMock()
    entry.runtime_data.streams = {"BK1": stream}
    hass.config_entries.async_loaded_entries.return_value = [entry]
    assert find_stream(hass, "BK1") is stream
    assert find_stream(hass, "BK9") is None
    hass.config_entries.async_loaded_entries.assert_called_with("ezviz_cloud")


# Two MPEG-TS packets, as ffmpeg writes them.
TS_A = b"\x47" + b"a" * 187
TS_B = b"\x47" + b"b" * 187


class _Proc:
    """A fake ffmpeg: echoes stdin to stdout, ``split`` bytes at a time, until stdin closes."""

    def __init__(self, split: int = 0) -> None:
        self.returncode: int | None = None
        self.stdin_data = bytearray()
        self._out: asyncio.Queue[bytes] = asyncio.Queue()
        self.killed = False
        proc = self

        class _Stdin:
            def write(self, data: bytes) -> None:
                proc.stdin_data += data
                if split:
                    proc._out.put_nowait(data[:split])
                    data = data[split:]
                proc._out.put_nowait(data)

            async def drain(self) -> None:
                return None

            def close(self) -> None:
                proc._out.put_nowait(b"")

        class _Stdout:
            async def read(self, _n: int) -> bytes:
                return await proc._out.get()

        class _Stderr:
            def __init__(self) -> None:
                self.lines = [b"pipe:0: Invalid data\n", b""]

            async def readline(self) -> bytes:
                return self.lines.pop(0)

        self.stderr = _Stderr()

        self.stdin = _Stdin()
        self.stdout = _Stdout()

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        self.returncode = self.returncode if self.returncode is not None else -9
        return self.returncode


def _request(hass: MagicMock, token: str, param: str = "token") -> MagicMock:
    request = MagicMock()
    request.app = {live.KEY_HASS: hass}
    request.query = {param: token}
    return request


async def _serve(  # type: ignore[no-untyped-def]
    stream: object,
    token: str,
    proc: _Proc | None = None,
    param: str = "token",
    found: int = 1,
    write=None,
):
    """Serve the view; the stream stays findable for ``found`` lookups (the first is the token check)."""
    hass = MagicMock()
    written: list[bytes] = []
    response = MagicMock()
    response.prepare = AsyncMock()
    response.write = AsyncMock(side_effect=write or written.append)
    with (
        patch.object(live, "find_stream", side_effect=[stream] * found + [None] * 10),
        patch.object(live, "ffmpeg_binary", return_value="/ffmpeg"),
        patch.object(live.web, "StreamResponse", return_value=response),
        patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc or _Proc())) as spawn,
    ):
        result = await LiveStreamView().get(_request(hass, token, param), "BK1")
    return result, written, spawn


async def test_view_remuxes_the_stream_to_mpegts(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=live.__name__)

    async def frames(_track: int | None = None, **_kw: bool) -> AsyncIterator[bytes]:
        yield TS_A
        yield TS_B

    stream = MagicMock(token="tok", frames=frames)
    proc = _Proc()
    _, written, spawn = await _serve(stream, "tok", proc)
    assert written == [TS_A, TS_B]
    args = spawn.await_args.args
    assert args[0] == "/ffmpeg"
    assert args[args.index("-c") + 1] == "copy"
    assert args[-2:] == ("mpegts", "pipe:1")
    assert proc.killed
    assert "Live stream of BK1: ffmpeg: pipe:0: Invalid data" in caplog.text


async def test_view_writes_whole_packets_only() -> None:
    async def frames(_track: int | None = None, **_kw: bool) -> AsyncIterator[bytes]:
        yield TS_A + TS_B[:50]
        yield TS_B[50:]

    _, written, _ = await _serve(MagicMock(token="tok", frames=frames), "tok", _Proc(split=100))
    assert written == [TS_A, TS_B]


@pytest.mark.parametrize(
    ("query", "track"), [("other", live.OTHER_TRACK), ("", None), ("first", None)]
)
async def test_view_hands_the_reader_the_track_it_asks_for(query: str, track: int | None) -> None:
    asked: list[int | None] = []

    async def frames(wanted: int | None = None) -> AsyncIterator[bytes]:
        asked.append(wanted)
        yield TS_A

    stream = MagicMock(token="tok", frames=frames)
    request = _request(MagicMock(), "tok")
    request.query = {"token": "tok", "lens": query}
    response = MagicMock(prepare=AsyncMock(), write=AsyncMock())
    with (
        patch.object(live, "find_stream", side_effect=[stream, None]),
        patch.object(live, "ffmpeg_binary", return_value="/ffmpeg"),
        patch.object(live.web, "StreamResponse", return_value=response),
        patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_Proc())),
    ):
        await LiveStreamView().get(request, "BK1")
    assert asked == [track]


@pytest.mark.parametrize(("found", "token"), [(False, "tok"), (True, "wrong"), (True, "t\u00f6k")])
async def test_view_hides_unknown_cameras_and_bad_tokens(found: bool, token: str) -> None:
    stream = MagicMock(token="tok") if found else None
    with pytest.raises(web.HTTPNotFound):
        await _serve(stream, token)


async def test_view_takes_the_token_as_auth_too() -> None:
    # The live camera hands Home Assistant an address with `auth`, which its stream
    # log lines redact; addresses given to other apps carry `token`.
    async def frames(_track: int | None = None, **_kw: bool) -> AsyncIterator[bytes]:
        yield TS_A

    stream = MagicMock(token="tok", frames=frames)
    _, written, _ = await _serve(stream, "tok", param="auth")
    assert written == [TS_A]
    with pytest.raises(web.HTTPNotFound):
        await _serve(stream, "wrong", param="auth")


async def test_view_answers_503_when_the_camera_does_not_stream() -> None:
    async def frames(_track: int | None = None, **_kw: bool) -> AsyncIterator[bytes]:
        raise EzvizCloudError("asleep")
        yield b""  # pragma: no cover

    with pytest.raises(web.HTTPServiceUnavailable):
        await _serve(MagicMock(token="tok", frames=frames), "tok")


async def test_view_closes_the_stream_when_ffmpeg_does_not_start() -> None:
    closed = []

    async def frames(_track: int | None = None, **_kw: bool) -> AsyncIterator[bytes]:
        try:
            yield TS_A
            yield TS_B  # pragma: no cover
        finally:
            closed.append(True)

    with (
        patch.object(live, "find_stream", return_value=MagicMock(token="tok", frames=frames)),
        patch.object(live, "ffmpeg_binary", return_value="/ffmpeg"),
        patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=OSError("no ffmpeg"))),
        pytest.raises(OSError, match="no ffmpeg"),
    ):
        await LiveStreamView().get(_request(MagicMock(), "tok"), "BK1")
    assert closed == [True]


async def test_view_opens_the_stream_again_after_a_cut(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # EZVIZ stops sending; the reader is still there, so one ffmpeg keeps going on
    # the next open (a failed one is tried again) until the entry unloads.
    caplog.set_level(logging.DEBUG, logger=live.__name__)
    monkeypatch.setattr(live, "_REOPEN_DELAY", 0)
    opens: list[int] = []

    async def frames(_track: int | None = None, *, again: bool = False) -> AsyncIterator[bytes]:
        assert again == bool(opens)
        opens.append(len(opens))
        if len(opens) == 1:
            yield TS_A
            raise EzvizCloudError("timed out waiting for VTM stream data")
        if len(opens) == 2:
            raise EzvizCloudCooldownError("cooling down")
        yield TS_B

    proc = _Proc()
    _, written, spawn = await _serve(MagicMock(token="tok", frames=frames), "tok", proc, found=3)
    assert written == [TS_A, TS_B]
    assert len(opens) == 3
    assert spawn.await_count == 1
    assert bytes(proc.stdin_data) == TS_A + TS_B
    assert "stopped: timed out waiting for VTM stream data" in caplog.text
    assert "did not open again: cooling down" in caplog.text


async def test_view_sends_null_packets_while_nothing_arrives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(live, "_KEEPALIVE", 0.01)
    closed = []

    async def frames(_track: int | None = None, **_kw: bool) -> AsyncIterator[bytes]:
        try:
            yield TS_A
            await asyncio.Event().wait()
            yield TS_B  # pragma: no cover
        finally:
            closed.append(True)

    written: list[bytes] = []

    def write(data: bytes) -> None:
        written.append(data)
        if written.count(live._NULL_PACKET) == 2:
            raise ConnectionResetError

    await _serve(MagicMock(token="tok", frames=frames), "tok", write=write)
    assert written == [TS_A, live._NULL_PACKET, live._NULL_PACKET]
    assert len(live._NULL_PACKET) == 188
    assert closed == [True]


async def test_view_stops_when_the_reader_leaves() -> None:
    async def endless(_track: int | None = None, **_kw: bool) -> AsyncIterator[bytes]:
        while True:
            yield TS_A
            await asyncio.sleep(0)

    proc = _Proc()
    proc.returncode = 0
    result, _, _ = await _serve(
        MagicMock(token="tok", frames=endless), "tok", proc, write=ConnectionResetError
    )
    assert result is not None
    assert not proc.killed  # it had already exited


async def test_view_stops_when_ffmpeg_goes_away() -> None:
    async def frames(_track: int | None = None, **_kw: bool) -> AsyncIterator[bytes]:
        yield TS_A
        yield TS_B

    proc = _Proc()

    def broken(_data: bytes) -> None:
        proc._out.put_nowait(b"")
        raise BrokenPipeError

    proc.stdin.write = broken  # type: ignore[method-assign]
    _, written, _ = await _serve(MagicMock(token="tok", frames=frames), "tok", proc)
    assert written == []


@pytest.mark.parametrize("opened_by_another", [False, True])
async def test_a_reader_that_comes_while_the_stream_closes_gets_a_new_one(
    monkeypatch: pytest.MonkeyPatch, opened_by_another: bool
) -> None:
    monkeypatch.setattr(live, "LINGER", 0)
    closing, let_go = asyncio.Event(), asyncio.Event()
    opens = 0

    async def slow_to_close(_camera: Camera, _code: str | None) -> AsyncIterator[bytes]:
        nonlocal opens
        opens += 1
        try:
            yield KEY + FRAME + KEY
            await asyncio.Event().wait()
        finally:
            closing.set()
            await let_go.wait()

    account = MagicMock(async_stream=slow_to_close)
    stream = LiveStream(_hass(), account, CAM, lambda: None)
    first = stream.frames()
    await anext(first)
    await first.aclose()
    await asyncio.wait_for(closing.wait(), 1)

    readers = [stream.frames() for _ in range(2 if opened_by_another else 1)]
    waiting = [asyncio.ensure_future(anext(r)) for r in readers]
    await asyncio.sleep(0)
    let_go.set()
    assert all(await asyncio.wait_for(asyncio.gather(*waiting), 1))
    assert opens == 2
    for reader in readers:
        await reader.aclose()
    await stream.async_close()


async def test_a_reader_that_waits_while_the_entry_unloads_opens_nothing() -> None:
    let_go = asyncio.Event()
    opens = 0

    async def slow_to_close(_camera: Camera, _code: str | None) -> AsyncIterator[bytes]:
        nonlocal opens
        opens += 1
        try:
            yield KEY + FRAME + KEY
            await asyncio.Event().wait()
        finally:
            await let_go.wait()

    stream = LiveStream(_hass(), MagicMock(async_stream=slow_to_close), CAM, lambda: None)
    first = stream.frames()
    await anext(first)
    unload = asyncio.ensure_future(stream.async_close())
    await asyncio.sleep(0)
    late = asyncio.ensure_future(anext(stream.frames(), None))
    await asyncio.sleep(0)
    let_go.set()
    await unload
    assert await asyncio.wait_for(late, 1) is None
    assert opens == 1
    await first.aclose()


async def test_an_open_that_fails_at_once_does_not_block_the_next_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(live, "COOLDOWN", 0)
    hass = _hass()
    # As Home Assistant starts its tasks: run at once, up to the first wait.
    hass.async_create_background_task = lambda coro, _name: asyncio.Task(
        coro, loop=asyncio.get_running_loop(), eager_start=True
    )
    opens = 0

    async def source(_camera: Camera, _code: str | None) -> AsyncIterator[bytes]:
        nonlocal opens
        opens += 1
        if opens == 1:
            raise EzvizCloudError("The EZVIZ integration's account is not loaded")
        yield KEY + FRAME + KEY
        await asyncio.Event().wait()

    stream = LiveStream(hass, MagicMock(async_stream=source), CAM, lambda: None)
    with pytest.raises(EzvizCloudError, match="not loaded"):
        await anext(stream.frames())
    assert not stream.active
    second = stream.frames()
    assert await asyncio.wait_for(anext(second), 1)
    assert opens == 2
    await second.aclose()
    await stream.async_close()

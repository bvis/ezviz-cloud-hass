"""One live stream per camera, shared by the live camera entity and the capture buttons.

EZVIZ refuses a second stream of a camera while one is open, and a peephole that
was just streaming can refuse a new one for minutes. So every reader of a camera
(the camera entity's HTTP view, read by go2rtc and HA's stream worker, and the
photo and clip buttons) shares one live WebSocket: the first reader opens it,
and it closes ``LINGER`` seconds after the last one leaves, so a doorbell that
records a clip and sends a live notification opens it once.

The stream is decrypted pack by pack (a pack holds one frame) in the executor,
and each reader starts at a keyframe. The account says where the video comes
from, and what each open costs in requests to EZVIZ; it is kept only while read.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import secrets
from collections.abc import AsyncGenerator, Callable
from typing import TYPE_CHECKING

from aiohttp import web
from homeassistant.core import HomeAssistant
from homeassistant.helpers.http import KEY_HASS, HomeAssistantView

from .api import Camera, EzvizCloudError
from .const import DOMAIN
from .snapshot import (
    PackSplitter,
    async_ps_to_jpeg,
    decrypt_packs,
    keep_video,
    nal_header_size,
    parameter_set_reads,
)

if TYPE_CHECKING:
    from . import EzvizCloudConfigEntry
    from .account import Account

_LOGGER = logging.getLogger(__name__)

# Keeps the stream open between a clip and a notification opened right after it.
LINGER = 20
# After an open that gave no video, refuse new opens for this long instead of
# waking the camera again for every retry.
COOLDOWN = 60


class EzvizCloudCooldownError(EzvizCloudError):
    """The camera failed to stream less than ``COOLDOWN`` seconds ago."""


# A reader this far behind (about 30 s of video) is dropped instead of buffered.
_MAX_BACKLOG = 450
# A clip reads at most this long past its length before giving up on a stalled stream.
_STALL_MARGIN = 30
# A photo reads this much from the keyframe on: the keyframe itself is enough.
_PHOTO_SECONDS = 1
_PHOTO_BYTES = 700_000
# While a stream is open, the debug log says this often what it has carried.
_REPORT_EVERY = 10
# MPEG-TS for other apps: while a stream opens again, a null packet goes out this often.
_TS_PACKET = 188
_NULL_PACKET = b"\x47\x1f\xff\x10" + b"\xff" * 184
_KEEPALIVE = 1
# Between tries to open a stream again; a camera that just failed cools down anyway.
_REOPEN_DELAY = 5

type _Item = tuple[bytes, bool] | Exception | None


# A reader that wants the video track the setting does not pick (the other lens).
OTHER_TRACK = -1


class LiveStream:
    """The shared live stream of one camera."""

    def __init__(
        self,
        hass: HomeAssistant,
        account: Account,
        camera: Camera,
        code: Callable[[], str | None],
        token: str | None = None,
        on_code_checked: Callable[[bool], None] | None = None,
    ) -> None:
        self._hass = hass
        self._account = account
        self.camera = camera
        self._code = code
        # Told at each open whether the video can be read with the saved code.
        self._on_code_checked = on_code_checked
        # Each reader with the video track it wants: None follows ``track``,
        # OTHER_TRACK takes the other one.
        self._readers: dict[asyncio.Queue[_Item], int | None] = {}
        self._task: asyncio.Task[None] | None = None
        self._linger: asyncio.TimerHandle | None = None
        self._closes = 0  # times it was closed on purpose
        self._cooldown_until = 0.0
        # Whether the current open has handed a keyframe to its readers.
        self._video = False
        # Whether the current open is a reader opening it again after a cut: then
        # an open without video leaves the stream worker reading it in place.
        self._again = False
        # Called when an open ends without video (each live camera stops HA's stream worker).
        self.no_video_listeners: set[Callable[[], None]] = set()
        self.codec = "hevc"
        # Code warnings already logged, so each shows once per camera and restart.
        self._warned: set[str] = set()
        # Which video stream of a stream that carries several is handed on: 1 is the
        # first (0xE0), 2 the second. 0 hands on everything, as the camera sent it.
        self.track = 0
        # Guards the HTTP view, which go2rtc reads without Home Assistant credentials.
        self.token = token or secrets.token_urlsafe(24)

    @property
    def active(self) -> bool:
        """Whether the stream is open (or opening)."""
        return self._task is not None and not self._task.done()

    async def frames(
        self, track: int | None = None, *, again: bool = False
    ) -> AsyncGenerator[bytes]:
        """Decrypted MPEG-PS from the next keyframe on, for as long as it is read.

        With ``OTHER_TRACK`` the reader gets the video track the ``track`` setting
        doesn't show (the other lens camera); without it, the one it shows. Use it with ``contextlib.aclosing``
        so leaving early releases the stream. ``again`` says the reader is opening
        it again after a cut, so an open without video doesn't stop its worker.
        """
        loop = asyncio.get_running_loop()
        if (closing := self._task) is not None and closing.cancelling():
            # The last reader left and the stream is on its way out, which can take
            # seconds: joining it would end this reader too. Open a new one after it.
            closes = self._closes
            await asyncio.wait({closing})
            if self._closes != closes:
                # Closed on purpose meanwhile (the entry unloads, the channel was
                # changed): this reader ends like any other the stream had.
                return
        if loop.time() < self._cooldown_until:
            raise EzvizCloudCooldownError("The camera did not stream a moment ago; try again later")
        queue: asyncio.Queue[_Item] = asyncio.Queue()
        self._readers[queue] = track
        if self._linger is not None:
            self._linger.cancel()
            self._linger = None
        if self._task is None or self._task.done():
            self._again = again
            task = self._hass.async_create_background_task(
                self._run(), f"{DOMAIN} live {self.camera.serial}"
            )
            # Home Assistant runs a new task at once, up to its first wait: an open
            # that fails before waiting has ended already, and keeping it would
            # leave every later reader waiting for a stream that is not there.
            self._task = None if task.done() else task
        started = False
        try:
            while True:
                item = await queue.get()
                if isinstance(item, Exception):
                    raise item
                if item is None:
                    return
                data, keyframe = item
                started = started or keyframe
                if started:
                    yield data
        finally:
            self._readers.pop(queue, None)
            if not self._readers and self._task is not None and self._linger is None:
                self._linger = loop.call_later(LINGER, self._stop)

    def _stop(self) -> None:
        self._linger = None
        if not self._readers and self._task is not None:
            if not self._video:
                # Every reader gave up waiting for a picture.
                self._no_video()
            self._task.cancel()

    def _no_video(self, stop_workers: bool = True) -> None:
        self._cooldown_until = asyncio.get_running_loop().time() + COOLDOWN
        if not stop_workers:
            return  # a reader that had video is still opening it again
        for listener in list(self.no_video_listeners):
            listener()

    async def async_close(self) -> None:
        """Close the stream now (the entry is unloading, or the channel was changed)."""
        if self._linger is not None:
            self._linger.cancel()
            self._linger = None
        if (task := self._task) is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            # A task cancelled before it ran never told its readers.
            self._task = None
            self._closes += 1
            for queue in self._readers:
                queue.put_nowait(None)

    async def _run(self) -> None:
        """Play the stream and hand each decrypted pack to every reader."""
        self._video = closed = False
        end: _Item = None
        packs: PackSplitter | None = None
        received = handed = 0
        checked = False  # whether the code was tried against a parameter set of this open
        header: int | None = None  # clear bytes of each NAL header, known at the first keyframe
        loop = asyncio.get_running_loop()
        report_at = loop.time() + _REPORT_EVERY
        try:
            code = self._code()
            # The stream opens with a group of pictures that doesn't decode; with a
            # code, decrypting it garbles it further. Readers start at the next one.
            packs = PackSplitter(skip_first_group=bool(code))
            _LOGGER.debug(
                "Live stream of %s: opening channel %s, %s a code, video track %s",
                self.camera.serial,
                self.camera.channel,
                "with" if code else "without",
                self.track or "as sent",
            )
            async with contextlib.aclosing(self._account.async_stream(self.camera, code)) as source:
                async for data in source:
                    if not received:
                        _LOGGER.debug(
                            "Live stream of %s: first %d bytes start with %s",
                            self.camera.serial,
                            len(data),
                            data[:16].hex(),
                        )
                    received += len(data)
                    batch = packs.feed(data)
                    if loop.time() >= report_at:
                        report_at = loop.time() + _REPORT_EVERY
                        _LOGGER.debug(
                            "Live stream of %s: channel %s so far %d bytes, %d groups, "
                            "codec %s, %s",
                            self.camera.serial,
                            self.camera.channel,
                            received,
                            packs.groups,
                            packs.codec,
                            packs.summary(),
                        )
                        if not (handed or batch):
                            _LOGGER.debug(
                                "Live stream of %s: no frame yet, %s",
                                self.camera.serial,
                                packs.pending(),
                            )
                    if not batch:
                        continue
                    handed += len(batch)
                    self.codec = packs.codec
                    # Filtered before decrypting, once per track some reader wants.
                    for track in {self._track_of(queue) for queue in self._readers}:
                        kept = (
                            [(keep_video(pack, 0xDF + track), key) for pack, key in batch]
                            if track
                            else batch
                        )
                        if code and header is None:
                            first = next((pack for pack, key in kept if key), None)
                            if first is not None:
                                header = await self._hass.async_add_executor_job(
                                    nal_header_size, first, code, packs.codec
                                )
                                _LOGGER.debug(
                                    "Live stream of %s: %d clear NAL header bytes",
                                    self.camera.serial,
                                    header,
                                )
                        clear = await self._hass.async_add_executor_job(
                            decrypt_packs, [p for p, _ in kept], code, packs.codec, header
                        )
                        if code and not checked:
                            unused = self._code_unused(kept, clear, packs.codec, code)
                            checked = unused is not None
                            if unused:
                                code, clear = None, [p for p, _ in kept]
                        for pack, (_, keyframe) in zip(clear, kept, strict=True):
                            self._broadcast((pack, keyframe), track)
                    self._video = self._video or any(key for _, key in batch)
        except EzvizCloudError as err:
            _LOGGER.debug("Live stream of %s failed: %s", self.camera.serial, err)
            end = err
        except asyncio.CancelledError:
            closed = True  # on purpose; a linger stop without video already cooled down
            raise
        finally:
            if packs is not None:
                _LOGGER.debug(
                    "Live stream of %s: channel %s closed after %d bytes, %d pictures in "
                    "%d groups, codec %s, stream ids %s, %s",
                    self.camera.serial,
                    self.camera.channel,
                    received,
                    handed,
                    packs.groups,
                    packs.codec,
                    sorted(f"{i:02x}" for i in packs.stream_ids),
                    packs.summary(),
                )
            self._task = None
            if not self._video and not closed:
                self._no_video(stop_workers=not self._again)
                end = end or EzvizCloudError("The camera sent no video")
            for queue in self._readers:
                queue.put_nowait(end)

    def _code_unused(
        self, kept: list[tuple[bytes, bool]], clear: list[bytes], codec: str, code: str
    ) -> bool | None:
        """Try the code against a keyframe; True when the video needs none.

        None when these packs had no parameter set to look at (a track that was
        filtered out, a group without one): the next ones are tried.

        A camera with video encryption off sends video that reads as it comes, and
        decrypting it with a saved code turns it into noise: then the code is left
        out for the rest of this open. A code that doesn't fit is only reported.
        """
        for (raw, keyframe), plain in zip(kept, clear, strict=True):
            sent = parameter_set_reads(raw, codec) if keyframe else None
            fits = parameter_set_reads(plain, codec) if keyframe else None
            # An encrypted NAL header hides the parameter set until it is decrypted.
            if sent is None and not fits:
                continue
            _LOGGER.debug(
                "Live stream of %s: first keyframe reads as video as sent: %s, "
                "after decrypting with the code: %s",
                self.camera.serial,
                "yes" if sent else "no",
                "yes" if fits else "no",
            )
            # A code changed while this one was being tried says nothing about the new one.
            if self._on_code_checked is not None and self._code() == code:
                self._on_code_checked(bool(sent or fits))
            if sent and not fits:
                self._warn_once(
                    "%s (%s) sends video that is not encrypted, so the verification code "
                    "saved for it is not used. Clear its code under Configure > "
                    "Verification codes to stop this message"
                )
                return True
            if not sent and not fits:
                self._warn_once(
                    "The verification code saved for %s (%s) does not decrypt its video, so "
                    "there is no picture. Check it under Configure > Verification codes: it "
                    "is the encryption password of this camera in the EZVIZ app, the code on "
                    "its label unless it was changed"
                )
            return False
        return None

    def _warn_once(self, message: str) -> None:
        if message not in self._warned:
            self._warned.add(message)
            _LOGGER.warning(message, self.camera.name, self.camera.serial)

    def _track_of(self, queue: asyncio.Queue[_Item]) -> int:
        wanted = self._readers.get(queue)
        if wanted == OTHER_TRACK:
            # Read when each batch arrives, so a changed setting needs no new address.
            return 1 if self.track == 2 else 2
        return self.track if wanted is None else wanted

    def _broadcast(self, item: _Item, track: int) -> None:
        for queue in list(self._readers):
            if self._track_of(queue) != track:
                continue
            if queue.qsize() >= _MAX_BACKLOG:
                self._readers.pop(queue, None)
                queue.put_nowait(EzvizCloudError("Reader fell behind the live stream"))
            else:
                queue.put_nowait(item)


async def async_read(stream: LiveStream, seconds: float, max_bytes: int) -> bytes:
    """Read ``seconds`` of the shared stream from its next keyframe, capped at ``max_bytes``."""
    loop = asyncio.get_running_loop()
    buffer = bytearray()
    end: float | None = None
    try:
        async with asyncio.timeout(seconds + _STALL_MARGIN):
            async with contextlib.aclosing(stream.frames()) as frames:
                async for data in frames:
                    buffer += data
                    end = end or loop.time() + seconds
                    if loop.time() >= end or len(buffer) >= max_bytes:
                        break
    except TimeoutError as err:
        if not buffer:
            raise EzvizCloudError("No video received; the camera may be asleep") from err
    if not buffer:
        raise EzvizCloudError("The stream ended before its first keyframe")
    return bytes(buffer)


async def async_grab_jpeg(hass: HomeAssistant, stream: LiveStream) -> bytes:
    """A still of the shared live stream: its next keyframe."""
    ps = await async_read(stream, _PHOTO_SECONDS, _PHOTO_BYTES)
    return await async_ps_to_jpeg(ps, ffmpeg_binary(hass))


def ffmpeg_binary(hass: HomeAssistant) -> str:
    """The ffmpeg binary HA is configured to use. Imported lazily to keep the
    module importable where HA's ffmpeg component (haffmpeg) is absent."""
    from homeassistant.components.ffmpeg import get_ffmpeg_manager

    return get_ffmpeg_manager(hass).binary


class LiveStreamView(HomeAssistantView):
    """Serves a camera's live stream as MPEG-TS to go2rtc and HA's stream worker.

    Neither can send Home Assistant credentials, so the stream's random token in
    the query guards it: as ``auth`` from the live camera, as ``token`` in the
    addresses given to other apps. The video is copied, not re-encoded.

    EZVIZ stops sending every few minutes. While the reader stays connected the
    view opens the stream again, keeps the timestamps going and sends null
    packets in the gap, so players freeze for a moment instead of dropping it.
    """

    url = f"/api/{DOMAIN}/live/{{serial}}"
    name = f"api:{DOMAIN}:live"
    requires_auth = False

    async def get(self, request: web.Request, serial: str) -> web.StreamResponse:
        """Stream MPEG-TS while the client stays connected."""
        hass = request.app[KEY_HASS]
        stream = find_stream(hass, serial)
        given = request.query.get("auth") or request.query.get("token", "")
        if stream is None or not hmac.compare_digest(given.encode(), stream.token.encode()):
            raise web.HTTPNotFound
        track = OTHER_TRACK if request.query.get("lens") == "other" else None
        frames = stream.frames(track)
        try:
            # A generator that raised is already closed.
            first = await anext(frames)
        except (EzvizCloudError, StopAsyncIteration) as err:
            raise web.HTTPServiceUnavailable from err
        try:
            proc = await asyncio.create_subprocess_exec(
                ffmpeg_binary(hass),
                *("-hide_banner", "-loglevel", "error", "-fflags", "+genpts"),
                # The parameter sets come with the first keyframe: don't wait 5 s to probe.
                *("-analyzeduration", "1000000"),
                *("-f", "mpeg", "-i", "pipe:0", "-map", "0:v:0", "-c", "copy"),
                *("-f", "mpegts", "pipe:1"),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except BaseException:
            await frames.aclose()
            raise
        assert proc.stdin is not None
        assert proc.stdout is not None
        assert proc.stderr is not None
        stdin, stdout, stderr = proc.stdin, proc.stdout, proc.stderr

        async def _complaints() -> None:
            # What ffmpeg could not read is the only clue when a stream shows nothing.
            while line := await stderr.readline():
                _LOGGER.debug(
                    "Live stream of %s: ffmpeg: %s",
                    serial,
                    line.decode(errors="replace").strip(),
                )

        complaints = asyncio.create_task(_complaints())

        async def _reopen() -> tuple[AsyncGenerator[bytes], bytes] | None:
            # EZVIZ stops sending every few minutes. The reader is still here, so
            # open the stream again rather than end it: go2rtc and the stream worker
            # would wait minutes before asking again. Ends when the entry unloads.
            while find_stream(hass, serial) is stream:
                _LOGGER.debug("Live stream of %s: opening it again for a reader", serial)
                reopened = stream.frames(track, again=True)
                try:
                    return reopened, await anext(reopened)
                except (EzvizCloudError, StopAsyncIteration) as err:
                    _LOGGER.debug("Live stream of %s did not open again: %s", serial, err)
                await asyncio.sleep(_REOPEN_DELAY)
            return None

        async def _feed() -> None:
            source: AsyncGenerator[bytes] | None = frames
            data = first
            try:
                while source is not None:
                    # One ffmpeg for every open: the timestamps of the next open
                    # carry on from the last ones instead of starting over.
                    stdin.write(data)
                    async with contextlib.aclosing(source):
                        try:
                            async for data in source:
                                stdin.write(data)
                                await stdin.drain()
                        except EzvizCloudError as err:
                            _LOGGER.debug("Live stream of %s stopped: %s", serial, err)
                    source, data = await _reopen() or (None, b"")
            except ConnectionError as err:
                _LOGGER.debug("Live stream of %s ended: %s", serial, err)
            finally:
                with contextlib.suppress(OSError):
                    stdin.close()

        feeder = asyncio.create_task(_feed())
        response = web.StreamResponse()
        response.content_type = "video/mp2t"
        try:
            await response.prepare(request)
            pending = b""
            while True:
                try:
                    chunk = await asyncio.wait_for(stdout.read(65536), _KEEPALIVE)
                except TimeoutError:
                    # Nothing to show while the stream opens again: a null packet
                    # keeps go2rtc and the stream worker from dropping a quiet source.
                    if not pending:
                        await response.write(_NULL_PACKET)
                    continue
                if not chunk:
                    break
                # Only whole packets, so a null packet never lands inside one.
                pending += chunk
                whole = len(pending) - len(pending) % _TS_PACKET
                if whole:
                    await response.write(pending[:whole])
                    pending = pending[whole:]
        except ConnectionError:
            pass  # the reader left
        finally:
            feeder.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await feeder
            # A feeder cancelled before it ran never closed the first open.
            await frames.aclose()
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            await complaints
        return response


def find_stream(hass: HomeAssistant, serial: str) -> LiveStream | None:
    """The live stream of a camera of any loaded entry."""
    entries: list[EzvizCloudConfigEntry] = hass.config_entries.async_loaded_entries(DOMAIN)
    for entry in entries:
        if (stream := entry.runtime_data.streams.get(serial)) is not None:
            return stream
    return None

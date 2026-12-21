"""
Connection management for Triad AMS.

Provides async helpers to control and query device state.
"""

import asyncio
import contextlib
import logging
import math
import re
import socket
from collections.abc import Callable
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from asyncio import StreamReader, StreamWriter

from .const import (
    BUFFER_DRAIN_TIMEOUT,
    CLEAN_EXCHANGES_TO_SKIP_DRAIN,
    CONNECTION_TIMEOUT,
    DEVICE_COMMAND_DELAY,
    DSP_DB_MAX,
    DSP_DB_MAX_WIRE,
    DSP_DB_MIN,
    DSP_MAX_VOLUME_MIN,
    EQ_BAND_COUNT,
    EQ_BAND_FREQ_BASE_OP,
    EQ_BAND_GAIN_BASE_OP,
    FIRMWARE_QUERY_TIMEOUT,
    POST_CONNECT_DELAY,
    VOLUME_STEPS,
)
from .exceptions import SoftReadTimeoutError, TransientDeviceError
from .volume_lut import step_for_db

_LOGGER = logging.getLogger(__name__)

# Read-only firmware version query. The frame really is five bytes: the length
# byte says 03 but only two payload bytes follow (vendor quirk, confirmed in
# packet captures). Do not "fix" it by appending F5: a live AMS-8 on V1.05.74
# rejects FF 55 03 06 65 F5 with "Command error". See docs/PROTOCOL.md.
FIRMWARE_QUERY = bytes.fromhex("FF55030665")
# A reply line that is the answer to the firmware query, for example
# "Fw version : V1.05.74". Anchored at the start of the line so it can never
# match the reply of any other command (none of them start with these words).
_FIRMWARE_LINE_RE = re.compile(r"^\s*(?:Fw|Firmware)\s*version\b", re.IGNORECASE)
# Tolerant parse: the word "version", then a "V" followed by digits and dots.
_FIRMWARE_VERSION_RE = re.compile(
    r"version\b.*?\b(V\d+(?:\.\d+)*)", re.IGNORECASE | re.DOTALL
)
# Unsolicited AudioSense event; some firmware appends a literal "$".
_AUDIOSENSE_RE = re.compile(
    r"^AudioSense:Input\[\d+\]\s*:\s*(0|1)\s*\$?\s*$", re.IGNORECASE
)
# The one query whose own answer has the AudioSense shape: "Get per-input
# Auto-Sense flag" (FF 55 04 0A A0 F5 <input>). Nothing in the integration
# sends it, but send_raw() can, and its answer must not be thrown away.
_AUDIOSENSE_QUERY_PREFIX = bytes.fromhex("FF55040AA0F5")
_COMMAND_ERROR_RE = re.compile(r"^command\s+error$", re.IGNORECASE)
# Upper bound on firmware-only frames one command will skip, and on unrelated
# frames the firmware query will read past, so neither loop can spin forever.
_MAX_FIRMWARE_SKIPS = 4
_MAX_FIRMWARE_QUERY_FRAMES = 8
# Upper bound on frames holding nothing but AudioSense pushes that one command
# will discard while waiting for its reply. The matrix sends one push per input
# whose signal state changes, and pushes that arrive while the connection is
# idle queue up ahead of the next reply, so a handful in a row is normal (a
# source starting on several inputs at once, or one input flapping). Eight
# covers that with room to spare while still ending the loop if the device
# does nothing but stream pushes.
_MAX_AUDIOSENSE_SKIPS = 8


def parse_firmware_version(text: str) -> str | None:
    """
    Extract the firmware version (e.g. "V1.05.74") from a device reply.

    Returns None when the reply does not look like a firmware version answer.
    """
    match = _FIRMWARE_VERSION_RE.search(text)
    if match is None:
        return None
    version = match.group(1)
    return "V" + version[1:]


def split_firmware_lines(text: str) -> tuple[list[str], str]:
    """
    Separate firmware version lines from the rest of a reply.

    Returns the lines that are a firmware version answer and the remaining
    text (other lines joined with newlines, possibly empty). Only lines that
    start with "Fw version" / "Firmware version" are taken out, so the reply
    of any other command passes through untouched.
    """
    firmware: list[str] = []
    other: list[str] = []
    for line in re.split(r"[\r\n]+", text):
        if _FIRMWARE_LINE_RE.search(line):
            firmware.append(line.strip())
        else:
            other.append(line)
    if not firmware:
        return [], text
    return firmware, "\n".join(other).strip()


def split_audiosense_lines(text: str) -> tuple[list[str], str]:
    """
    Separate unsolicited AudioSense pushes from the rest of a reply.

    Returns the lines that are an "AudioSense:Input[n]: 0|1" push and the
    remaining text (other lines joined with newlines, possibly empty). A reply
    without any such line is returned untouched.
    """
    pushes: list[str] = []
    other: list[str] = []
    for line in re.split(r"[\r\n]+", text):
        if _AUDIOSENSE_RE.search(line.strip()):
            pushes.append(line.strip())
        else:
            other.append(line)
    if not pushes:
        return [], text
    return pushes, "\n".join(other).strip()


class TriadConnection:
    """Manage a persistent connection to the Triad AMS device."""

    def __init__(self, host: str, port: int, *, protocol_debug: bool = False) -> None:
        """Initialize a persistent connection to the Triad AMS device."""
        self.host = host
        self.port = port
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()
        self._protocol_debug = protocol_debug
        # Single byte read past a frame boundary while draining NUL padding;
        # prepended to the next frame read so no real data is lost.
        self._read_ahead: bytes = b""
        # Per-connection framing detection (reset on every connect/close):
        # once padding or stale bytes are seen, the timed drain/flush windows
        # stay active for the life of the connection. After enough consecutive
        # clean exchanges the windows are skipped, so single-NUL firmware does
        # not pay their timeouts on every command.
        self._padding_seen: bool = False
        self._clean_exchanges: int = 0
        # Number of connections opened so far (diagnostic; tests use it to
        # prove that nothing reconnected).
        self.connect_count: int = 0
        # Firmware version seen on the wire (None until a reply is parsed),
        # and an optional callback told about each parsed version. The reply
        # can turn up late, in the middle of another command's exchange, so
        # it is recorded wherever it is read rather than only by the query.
        self.firmware_version: str | None = None
        self._firmware_listener: Callable[[str], None] | None = None

    def _log_protocol(self, msg: str, *args: object) -> None:
        """Emit protocol logs when enabled via options."""
        if self._protocol_debug:
            _LOGGER.debug(msg, *args)

    def set_protocol_debug(self, *, enabled: bool) -> None:
        """Enable or disable protocol-level logging."""
        self._protocol_debug = enabled

    def set_firmware_listener(self, listener: Callable[[str], None] | None) -> None:
        """Set the callback told about a firmware version read off the wire."""
        self._firmware_listener = listener

    def _absorb_firmware_lines(self, text: str) -> tuple[bool, str]:
        """
        Take firmware version lines out of a reply and record the version.

        Returns (found, remainder). ``found`` is True when at least one line
        was a firmware version answer; ``remainder`` is the reply without
        those lines. Never raises: a late firmware reply must not be able to
        break whichever command happens to read it.
        """
        lines, remainder = split_firmware_lines(text)
        if not lines:
            return False, text
        for line in lines:
            version = parse_firmware_version(line)
            if version is None:
                _LOGGER.debug("Could not parse firmware version from: %s", line)
                continue
            self.firmware_version = version
            if self._firmware_listener is not None:
                try:
                    self._firmware_listener(version)
                except Exception:
                    _LOGGER.exception("Error in firmware version listener")
        return True, remainder

    def _reset_framing_state(self) -> None:
        """Forget learned framing so the next connection re-learns from scratch."""
        self._read_ahead = b""
        self._padding_seen = False
        self._clean_exchanges = 0

    def _skip_timed_windows(self) -> bool:
        """Return True once single-NUL framing has been learned."""
        return (
            not self._padding_seen
            and self._clean_exchanges >= CLEAN_EXCHANGES_TO_SKIP_DRAIN
        )

    @staticmethod
    def _summarize_bytes(data: bytes, *, max_bytes: int = 16) -> str:
        """Return a compact hex summary of a payload."""
        if not data:
            return "len=0"
        prefix = data[:max_bytes].hex()
        suffix = "..." if len(data) > max_bytes else ""
        return f"len={len(data)} hex={prefix}{suffix}"

    @staticmethod
    def _summarize_text(text: str, *, max_len: int = 80) -> str:
        """Return a compact, single-line summary of response text."""
        compact = " ".join(text.split())
        if len(compact) > max_len:
            compact = f"{compact[:max_len]}..."
        return compact

    async def connect(self) -> None:
        """Establish a connection to the Triad AMS device if not already connected."""
        if self._writer is not None:
            self._log_protocol("connect(): already connected; skipping")
            return
        self._log_protocol("connect(): begin to %s:%s", self.host, self.port)
        self._reset_framing_state()
        self._reader, self._writer = await asyncio.open_connection(self.host, self.port)
        self.connect_count += 1
        self._log_protocol("connect(): connected to %s:%s", self.host, self.port)
        # Some devices need a short delay after connect before accepting commands
        await asyncio.sleep(POST_CONNECT_DELAY)
        self._log_protocol("connect(): ready (post-sleep)")

    async def disconnect(self) -> None:
        """Close the connection to the Triad AMS device if open."""
        if self._writer:
            self._writer.close()
            await self._writer.wait_closed()
            self._reader = None
            self._writer = None
            self._reset_framing_state()
            self._log_protocol("disconnect(): closed connection")

    def close_nowait(self) -> None:
        """Close the transport without awaiting shutdown (non-blocking)."""
        self._log_protocol(
            "close_nowait(): writer is %s", "present" if self._writer else "None"
        )
        # Note: We don't acquire the lock here because:
        # 1. This is called from coordinator.stop() which needs to interrupt
        #    in-flight operations
        # 2. The lock might be held by a network call that's stuck
        # 3. Setting _reader/_writer to None will cause subsequent operations
        #    to fail
        if self._writer is not None:
            with contextlib.suppress(Exception):
                # Shutdown the socket to interrupt any pending reads immediately
                # This causes reader.readuntil() to fail with ConnectionResetError
                socket_obj = self._writer.get_extra_info("socket")
                if socket_obj is not None:
                    socket_obj.shutdown(socket.SHUT_RDWR)
                self._writer.close()
        self._reader = None
        self._writer = None
        self._reset_framing_state()
        self._log_protocol("close_nowait(): cleared reader/writer")

    async def _ensure_connection_for_send(self) -> None:
        """Ensure connection is established before sending."""
        if self._writer is None or self._reader is None:
            self._log_protocol("_send_command(): transport missing; calling connect()")
            await self.connect()

    async def _write_command_bytes(
        self, writer: "StreamWriter", command: bytes
    ) -> None:
        """Write command bytes to the connection."""
        self._log_protocol("TX %s", self._summarize_bytes(command))
        writer.write(command)
        await writer.drain()
        # Add a very small delay for device tolerance
        await asyncio.sleep(DEVICE_COMMAND_DELAY)

    async def _read_response_bytes(
        self, reader: "StreamReader", *, read_timeout: float | None = None
    ) -> bytes:
        """Read response bytes from the connection."""
        if read_timeout is None:
            read_timeout = CONNECTION_TIMEOUT
        # Check connection state before reading - if closed, fail immediately
        if self._reader is None or self._writer is None:
            msg = "Connection closed"
            raise OSError(msg)
        try:
            response = await asyncio.wait_for(
                reader.readuntil(b"\x00"), timeout=read_timeout
            )
        except (
            asyncio.CancelledError,
            ConnectionResetError,
            BrokenPipeError,
            asyncio.IncompleteReadError,
        ):
            # If cancelled or connection was closed, check state and raise
            # appropriate error
            if self._reader is None or self._writer is None:
                msg = "Connection closed"
                raise OSError(msg) from None
            # Re-raise the original exception
            raise
        except OSError:
            # Re-raise OSError as-is (might be from socket shutdown)
            raise
        if self._read_ahead:
            response = self._read_ahead + response
            self._read_ahead = b""
        self._log_protocol("RX %s", self._summarize_bytes(response))
        await self._drain_nul_padding(reader)
        return response

    async def _drain_nul_padding(self, reader: "StreamReader") -> None:
        """
        Discard NUL padding that may trail a response frame.

        Some firmware revisions pad every response to a fixed-length frame
        (observed: 150 bytes) with trailing 0x00 bytes, while others terminate
        with a single 0x00. readuntil() consumes only the first NUL, so the
        padding would otherwise be read as the next command's response and
        desync every subsequent exchange (issue #164). A non-NUL byte ends the
        drain and is kept in ``_read_ahead`` for the next frame read, so no
        real data can be lost.

        Framing is learned per connection: once enough consecutive exchanges
        finish with nothing buffered (single-NUL firmware), the timed drain is
        skipped so steady-state commands pay no timeout. Draining any padding
        pins the full drain behavior for the life of the connection.
        """
        if self._skip_timed_windows():
            return
        drained = 0
        held_byte = False
        while True:
            try:
                byte = await asyncio.wait_for(
                    reader.readexactly(1), timeout=BUFFER_DRAIN_TIMEOUT
                )
            except (OSError, asyncio.IncompleteReadError):
                # Timeout means no more buffered bytes; EOF/connection errors
                # will surface on the next read.
                break
            if byte != b"\x00":
                self._read_ahead = byte
                held_byte = True
                break
            drained += 1
        if drained:
            self._padding_seen = True
            self._clean_exchanges = 0
            self._log_protocol("Drained %d trailing NUL padding byte(s)", drained)
        elif held_byte:
            self._clean_exchanges = 0
        else:
            self._clean_exchanges += 1
            if self._skip_timed_windows():
                self._log_protocol(
                    "Learned single-NUL framing after %d clean exchange(s); "
                    "skipping timed drain/flush windows",
                    self._clean_exchanges,
                )

    async def _flush_stale_buffer(self, reader: "StreamReader") -> None:
        """
        Discard any stale bytes buffered from previous exchanges.

        Belt-and-braces companion to _drain_nul_padding(): anything still
        buffered right before a new command is written cannot belong to that
        command's response, so it is logged and dropped.

        The timed read is skipped once single-NUL framing has been learned;
        finding stale bytes pins the full windows for the connection's life.
        """
        stale = bytearray(self._read_ahead)
        self._read_ahead = b""
        while not self._skip_timed_windows():
            try:
                chunk = await asyncio.wait_for(
                    reader.read(1024), timeout=BUFFER_DRAIN_TIMEOUT
                )
            except (OSError, asyncio.IncompleteReadError):
                break
            if not chunk:
                # EOF; the next read will surface the closed connection.
                break
            stale += chunk
        if stale:
            self._padding_seen = True
            self._clean_exchanges = 0
            self._log_protocol(
                "Flushed stale buffered bytes before send: %s",
                self._summarize_bytes(bytes(stale)),
            )
            # A late firmware version reply that arrived while the connection
            # was idle ends up here: keep the version, drop the bytes.
            self._absorb_firmware_lines(
                bytes(stale).replace(b"\x00", b"\n").decode(errors="replace")
            )

    def _validate_response(
        self, text: str, _expect: str | None, command: bytes
    ) -> None:
        """Validate response text against expected pattern."""
        # Detect device-side command error or protocol desync (nulls).
        # The matrix firmware intermittently returns empty responses on
        # otherwise-healthy TCP connections (most often for `get_output_mute`,
        # also seen on volume / source queries). Treat these as transient
        # *application-layer* failures — propagate to the caller without
        # tearing down the socket. See issue #102.
        if text == "" or _COMMAND_ERROR_RE.search(text):
            _LOGGER.debug(
                "Device returned error/empty response for command: %s",
                command.hex(),
            )
            msg = "Triad command error or empty response"
            raise TransientDeviceError(msg)

    async def _read_response_text(
        self, reader: "StreamReader", *, read_timeout: float | None = None
    ) -> str:
        """Read one response frame and return its decoded, stripped text."""
        response = await self._read_response_bytes(reader, read_timeout=read_timeout)
        text = response.decode(errors="replace").strip("\x00").strip()
        self._log_protocol("RX text=%s", self._summarize_text(text))
        return text

    def _raise_unexpected_response(self, text: str, *, soft_fail: bool) -> None:
        """Raise TransientDeviceError (resyncing flush) or drop socket on mismatch."""
        if soft_fail:
            self._padding_seen = True
            self._clean_exchanges = 0
            _LOGGER.debug("Unexpected DSP response: %s", text)
            err_msg = "Unexpected DSP response from device"
            raise TransientDeviceError(err_msg)
        _LOGGER.warning("Unexpected response: %s", text)
        self.close_nowait()
        err_msg = "Unexpected response from device"
        raise OSError(err_msg)

    def _discard_audiosense(
        self, text: str, *, skips: int, soft_fail: bool
    ) -> tuple[str, int]:
        """
        Take unsolicited AudioSense pushes out of one frame (issue #204).

        Returns (remainder, skips). ``skips`` goes up by one when the frame
        held nothing but pushes, which tells the caller to read the next
        frame. Once ``_MAX_AUDIOSENSE_SKIPS`` such frames have been discarded
        for a command, another one is an unexpected response.
        """
        pushes, rest = split_audiosense_lines(text)
        if not pushes:
            return text, skips
        if not rest:
            if skips >= _MAX_AUDIOSENSE_SKIPS:
                self._raise_unexpected_response(text, soft_fail=soft_fail)
            skips += 1
        for push in pushes:
            self._log_protocol("Skipping unsolicited AudioSense event: %s", push)
        return rest, skips

    async def _send_command(
        self,
        command: bytes,
        *,
        expect: str | None = None,
        soft_fail: bool = False,
    ) -> str:
        """
        Send a command and return the response string.

        Adds a small inter-command delay, logs raw traffic, and applies a
        reasonable timeout to reads.

        A firmware version line ("Fw version : V1.05.74") is never this
        command's answer: the amplifier can send it long after the firmware
        query gave up waiting. Such lines are recorded and skipped, and the
        command goes on to read its own reply. If that reply then never
        arrives, TransientDeviceError is raised (socket left open) instead of
        a timeout, so a late firmware reply cannot cause a reconnect.

        When ``soft_fail`` is True, a reply that does not match ``expect`` or
        a read timeout raises a ``TransientDeviceError`` (``SoftReadTimeoutError``
        on timeout) without closing the socket, and pins buffer flushing on
        subsequent exchanges so any late reply is drained before the next
        command.

        Unsolicited "AudioSense:Input[n]: 0|1" pushes are never this command's
        answer either (issue #204). They are taken out of every frame before
        reply matching, whether or not ``expect`` is set: a frame holding only
        pushes is discarded and the next frame is read, and a push sharing a
        frame with the reply is stripped from it. At most
        ``_MAX_AUDIOSENSE_SKIPS`` push-only frames are discarded per command;
        one more is handled as an unexpected response (also when ``expect``
        is None).
        """
        self._log_protocol("_send_command(): waiting for lock")
        async with self._lock:
            self._log_protocol("_send_command(): acquired lock")
            await self._ensure_connection_for_send()
            # Create local non-optional references for type checkers
            writer = cast("asyncio.StreamWriter", self._writer)
            reader = cast("asyncio.StreamReader", self._reader)
            await self._flush_stale_buffer(reader)
            await self._write_command_bytes(writer, command)
            # The firmware query itself (sent raw) keeps its own answer.
            absorb = bytes(command) != FIRMWARE_QUERY
            # The per-input auto-sense query is answered in the AudioSense
            # shape, so its frames are left alone.
            drop_audiosense = not bytes(command).startswith(_AUDIOSENSE_QUERY_PREFIX)
            firmware_skips = 0
            audiosense_skips = 0
            while True:
                try:
                    text = await self._read_response_text(reader)
                except TimeoutError:
                    if soft_fail:
                        self._padding_seen = True
                        self._clean_exchanges = 0
                        _LOGGER.debug("Timed out waiting for DSP response")
                        msg = "Timed out waiting for DSP response"
                        raise SoftReadTimeoutError(msg) from None
                    if not firmware_skips:
                        raise
                    # Only a late firmware reply came back. Fail this one
                    # command softly and make the next ones flush first.
                    self._clean_exchanges = 0
                    msg = "No reply after a late firmware version reply"
                    raise TransientDeviceError(msg) from None
                if absorb:
                    found, text = self._absorb_firmware_lines(text)
                    if found:
                        firmware_skips += 1
                        self._log_protocol("Skipped late firmware version reply")
                        if not text and firmware_skips <= _MAX_FIRMWARE_SKIPS:
                            continue
                # Unsolicited AudioSense pushes are never the reply: strip
                # them from the frame, and read on if nothing else was in it.
                if drop_audiosense:
                    skipped_before = audiosense_skips
                    text, audiosense_skips = self._discard_audiosense(
                        text, skips=audiosense_skips, soft_fail=soft_fail
                    )
                    if audiosense_skips != skipped_before:
                        continue
                break
            # After the optional skips, if still not matching -> error
            if (
                expect is not None
                and text
                and not re.search(expect, text, re.IGNORECASE)
            ):
                self._raise_unexpected_response(text, soft_fail=soft_fail)
            self._validate_response(text, expect, command)
            return text

    async def get_firmware_version(self) -> str | None:
        """
        Return the firmware version string (e.g. "V1.05.74"), or None.

        Command: FF 55 03 06 65 (read-only)
        Response: "Fw version : V1.05.74"

        Reads frames until a firmware version line arrives or
        FIRMWARE_QUERY_TIMEOUT passes; unsolicited events, empty frames and
        unrelated text in between are read past. The reply is slow (about
        4.7 s on an AMS-8 with V1.05.74), and the connection lock is held for
        the whole wait: no other command is written to this connection until
        the reply has been read or the wait has run out, so the reply cannot
        be interleaved with another command's answer. Purely informational, so
        this never tears down the connection: "command error", an unparseable
        reply and no reply at all are logged at debug level and reported as
        None. A reply that arrives after the wait is still recorded, by
        whichever command reads it (see _send_command). Only a genuine
        transport failure (reset, EOF) propagates.
        """
        async with self._lock:
            await self._ensure_connection_for_send()
            writer = cast("asyncio.StreamWriter", self._writer)
            reader = cast("asyncio.StreamReader", self._reader)
            await self._flush_stale_buffer(reader)
            await self._write_command_bytes(writer, FIRMWARE_QUERY)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + FIRMWARE_QUERY_TIMEOUT
            reason = "no reply before timeout"
            for _ in range(_MAX_FIRMWARE_QUERY_FRAMES):
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    text = await self._read_response_text(
                        reader, read_timeout=remaining
                    )
                except TimeoutError:
                    break
                found, _rest = self._absorb_firmware_lines(text)
                if found:
                    version = parse_firmware_version(text)
                    if version is not None:
                        return version
                    reason = f"unparseable reply: {self._summarize_text(text)}"
                    break
                if _COMMAND_ERROR_RE.search(text):
                    reason = "command error"
                    break
                reason = f"unrelated reply: {self._summarize_text(text)}"
            # The reply may still be on its way. Forget the learned "clean
            # framing" state so the next commands flush stale bytes first.
            self._clean_exchanges = 0
            _LOGGER.debug("Firmware version query not answered: %s", reason)
            return None

    async def send_raw(self, command: bytes) -> str:
        """
        Send a raw command and return the decoded response string.

        Intended for diagnostic/debug usage. Uses the same transport, lock,
        and parsing behavior as all other commands.
        """
        return await self._send_command(command)

    async def set_output_volume(self, output_channel: int, percentage: float) -> None:
        """
        Set volume immediately without debouncing.

        Args:
            output_channel: 1-based output channel index.
            percentage: Volume as a float (0.0 = off, 1.0 = max).
        Command: FF 55 04 03 1E <output> <value>  (output sent as 0-based)
        Value: 0x00 (off) to 0x64 (max)

        """
        # Clamp to device range 0..1.0 (0x00..0x64)
        capped = max(0.0, min(percentage, 1.0))

        # Quantize to nearest device step for consistency (0..VOLUME_STEPS)
        val = round(capped * VOLUME_STEPS)
        val = max(0, min(val, VOLUME_STEPS))
        cmd = bytearray.fromhex("FF5504031E") + bytes([output_channel - 1, val])
        resp = await self._send_command(cmd, expect=r"Output\s+Volume|Volume\s*:")
        _LOGGER.info("Set volume for output %d to %.2f", output_channel, capped)
        self._log_protocol(
            "Set volume response for output %d: %s", output_channel, resp
        )

    async def get_output_volume(self, output_channel: int) -> float:
        """
        Get the volume for a specific output channel.

        Args:
            output_channel: 1-based output channel index.
        Command: FF 55 04 03 1E F5 <output>
        Returns:
            float: Volume as a float (0.0 = off, 1.0 = max)

        """
        cmd = bytearray.fromhex("FF5504031EF5") + bytes([output_channel - 1])
        resp = await self._send_command(cmd, expect=r"Volume\s*:")
        # Prefer raw hex value if present (exact mapping to slider scale)
        m_hex = re.search(r"Volume\s*:\s*0x([0-9A-Fa-f]+)", resp)
        if m_hex:
            value = int(m_hex.group(1), 16)
            return max(0.0, min(1.0, value / VOLUME_STEPS))
        # Otherwise parse dB and map to nearest step using measured LUT
        m = re.search(r"Volume\s*:\s*(-?\d+(?:\.\d+)?)", resp)
        if m:
            db = float(m.group(1))
            step = step_for_db(db)
            return step / VOLUME_STEPS
        _LOGGER.warning("Could not parse output volume from response: %s", resp)
        return 0.0

    async def set_output_mute(self, output_channel: int, *, mute: bool) -> None:
        """
        Set mute state for an output channel.

        Args:
            output_channel: 1-based output channel index.
            mute: True to mute, False to unmute.

        Commands:
            Mute on:  FF 55 03 03 17 <output>
            Mute off: FF 55 03 03 18 <output>

        """
        base = "FF55030317" if mute else "FF55030318"
        cmd = bytearray.fromhex(base) + bytes([output_channel - 1])
        resp = await self._send_command(cmd)
        _LOGGER.info("Set mute for output %d to %s", output_channel, mute)
        self._log_protocol("Set mute response for output %d: %s", output_channel, resp)

    async def get_output_mute(self, output_channel: int) -> bool:
        """
        Return True if the output is muted.

        Command: FF 55 04 03 17 F5 <output>
        Response formats observed (case varies):
          - "Get Out[1] Mute status : Unmute"
          - "Get Out[5] Mute status : mute"
          - "Mute : On" / "Mute : Off"
          - "Muted" / "Unmuted"

        """
        cmd = bytearray.fromhex("FF55040317F5") + bytes([output_channel - 1])
        resp = await self._send_command(cmd, expect=r"Mute")
        # Try to capture the token after "Mute" or "Mute status"
        m = re.search(r"Mute(?:\s+status)?\s*:\s*([A-Za-z0-9]+)", resp, re.IGNORECASE)
        if m:
            token = m.group(1).strip().lower()
            true_tokens = {"on", "mute", "muted", "1", "true", "yes"}
            false_tokens = {"off", "unmute", "unmuted", "0", "false", "no"}
            if token in true_tokens:
                return True
            if token in false_tokens:
                return False
        # Fallback heuristics
        if re.search(r"\bmuted\b", resp, re.IGNORECASE):
            return True
        if re.search(r"\bunmuted|unmute\b", resp, re.IGNORECASE):
            return False
        _LOGGER.warning("Could not parse mute state from response: %s", resp)
        return False

    async def volume_step_up(self, output_channel: int, *, large: bool = False) -> None:
        """Step the output volume up (small or large step)."""
        cmd = bytearray.fromhex("FF55030315" if large else "FF55030313") + bytes(
            [output_channel - 1]
        )
        # Device echoes "Set Out[N] Volume Up" (pcap-verified live, 2026-09).
        resp = await self._send_command(cmd, expect=r"Volume\s+Up")
        if large:
            _LOGGER.info("Volume step up (large) for output %d", output_channel)
            self._log_protocol(
                "Volume step up (large) response for output %d: %s",
                output_channel,
                resp,
            )
        else:
            self._log_protocol(
                "Volume step up (small) response for output %d: %s",
                output_channel,
                resp,
            )

    async def volume_step_down(
        self, output_channel: int, *, large: bool = False
    ) -> None:
        """Step the output volume down (small or large step)."""
        cmd = bytearray.fromhex("FF55030316" if large else "FF55030314") + bytes(
            [output_channel - 1]
        )
        # Device echoes "Set Out[N] Volume Down" (pcap-verified live, 2026-09).
        resp = await self._send_command(cmd, expect=r"Volume\s+Down")
        if large:
            _LOGGER.info("Volume step down (large) for output %d", output_channel)
            self._log_protocol(
                "Volume step down (large) response for output %d: %s",
                output_channel,
                resp,
            )
        else:
            self._log_protocol(
                "Volume step down (small) response for output %d: %s",
                output_channel,
                resp,
            )

    async def set_output_to_input(
        self, output_channel: int, input_channel: int
    ) -> None:
        """
        Route a specific output channel to a given input channel.

        Args:
            output_channel: 1-based output channel index.
            input_channel: 1-based input channel index.
        Command: FF 55 04 03 1D <output> <input>

        """
        cmd = bytearray.fromhex("FF5504031D") + bytes(
            [output_channel - 1, input_channel - 1]
        )
        resp = await self._send_command(cmd, expect=r"Trigger|Set\s+.*")
        # Be tolerant of varying response strings
        _LOGGER.info("Set output %d to input %d", output_channel, input_channel)
        self._log_protocol(
            "Set output response for output %d -> input %d: %s",
            output_channel,
            input_channel,
            resp,
        )

    async def get_output_source(self, output_channel: int) -> int | None:
        """
        Get the input source currently routed to a specific output channel.

        Args:
            output_channel: 1-based output channel index.
        Command: FF 55 04 03 1D F5 <output>
        Returns:
            int | None: 1-based input channel, or None if Audio Off.

        """
        cmd = bytearray.fromhex("FF5504031DF5") + bytes([output_channel - 1])
        # Accept "Audio Off", "Input Source : input N" or device 'Set ...' echoes
        resp = await self._send_command(
            cmd, expect=r"(Audio\s+Off|Input\s+Source|Set\s+.*)"
        )
        if "Audio Off" in resp:
            return None
        m = re.search(r"input (\d+)", resp)
        if m:
            return int(m.group(1))
        _LOGGER.warning("Could not parse output source from response: %s", resp)
        return None

    async def set_trigger_zone(self, zone: int = 1, *, on: bool) -> None:
        """
        Set a trigger zone on or off.

        Args:
            zone: 1-based trigger zone index (1..3).
                Default 1 for backwards compatibility.
            on: True to enable, False to disable.

        Command mapping:
            Zone 1 on:  FF 55 03 05 50 00, Zone 1 off: FF 55 03 05 51 00
            Zone 2 on:  FF 55 03 05 50 01, Zone 2 off: FF 55 03 05 51 01
            Zone 3 on:  FF 55 03 05 50 02, Zone 3 off: FF 55 03 05 51 02

        The pattern is: FF 55 03 05 <base> <zone-1>
        where <base> is 0x50 for on or 0x51 for off.

        """
        # Normalize zone to 1..3
        zone = max(1, min(zone, 3))

        zone_byte = zone - 1  # 0 for zone 1, 1 for zone 2, 2 for zone 3
        # Build explicit hex command per observed device opcodes
        hex_zone = f"{zone_byte:02X}"
        if on:
            # Examples: zone1 on: FF5503055000, zone2 on: FF5503055001
            cmd = bytearray.fromhex(f"FF55030550{hex_zone}")
        else:
            # Examples: zone1 off: FF5503055100, zone2 off: FF5503055101
            cmd = bytearray.fromhex(f"FF55030551{hex_zone}")
        resp = await self._send_command(cmd, expect=r"Max\s+Volume|0x|dB|Set\s+.*")
        _LOGGER.info("Set trigger zone %d to %s", zone, on)
        self._log_protocol("Set trigger zone response for zone %d: %s", zone, resp)

    async def disconnect_output(self, output_channel: int, input_count: int) -> None:
        """
        Disconnect the output by routing it to an invalid input channel (off).

        Args:
            output_channel: 1-based output channel index.
            input_count: Total number of inputs (used to determine invalid input).

        Command: FF 55 04 03 1D <output> <invalid_input>

        """
        cmd = bytearray.fromhex("FF5504031D") + bytes([output_channel - 1, input_count])
        resp = await self._send_command(cmd, expect=r"Start\s+Vol|0x|dB|Set\s+.*")
        # Tolerate varied responses and log outcome
        if "Audio Off" in resp:
            _LOGGER.info("Disconnected output %d", output_channel)
        else:
            _LOGGER.info("Requested disconnect for output %d", output_channel)
        self._log_protocol(
            "Disconnect output response for %d: %s", output_channel, resp
        )

    # ---- DSP / EQ / Tone / Output / Input Gain commands (FF 55) ----

    _BAND_FREQ_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(k?Hz)$", re.IGNORECASE)

    @staticmethod
    def _encode_db_offset(db: float) -> int:
        """Encode a +/-12.0 dB value in 0.5 dB steps to wire byte 0x00..0x30."""
        num = float(db)
        if not math.isfinite(num):
            msg = f"Expected a finite dB value, got {db!r}"
            raise ValueError(msg)
        clamped = max(DSP_DB_MIN, min(DSP_DB_MAX, num))
        return max(0, min(DSP_DB_MAX_WIRE, round((clamped - DSP_DB_MIN) * 2)))

    @staticmethod
    def _parse_trailing_float(resp: str) -> float | None:
        """Parse a decimal value after ':' in a Triad ASCII reply (rejects hex)."""
        if ":" not in resp:
            return None
        tail = resp.rsplit(":", 1)[-1].strip()
        if re.search(r"\b0x[0-9a-f]+\b", tail, re.IGNORECASE):
            return None
        m = re.search(r"[-+]?\d+(?:\.\d+)?", tail)
        return float(m.group(0)) if m else None

    @staticmethod
    def _parse_band_freq(resp: str) -> str | None:
        """Parse and validate a Hz/kHz band center frequency label from a reply."""
        if ":" not in resp:
            return None
        tail = resp.rsplit(":", 1)[-1].strip()
        m = TriadConnection._BAND_FREQ_RE.match(tail)
        if not m:
            return None
        unit = "kHz" if m.group(2).lower() == "khz" else "Hz"
        return f"{m.group(1)} {unit}"

    @staticmethod
    def _parse_balance(resp: str) -> float | None:
        """Parse a Balance reply into a signed dB offset (L negative, R positive)."""
        if ":" not in resp:
            return None
        tail = resp.rsplit(":", 1)[-1].strip()
        if re.search(r"center", tail, re.IGNORECASE):
            return 0.0
        m = re.search(r"\b([LR])\s*([-+]?\d+(?:\.\d+)?)", tail, re.IGNORECASE)
        if m:
            val = float(m.group(2))
            return -val if m.group(1).upper() == "L" else val
        return TriadConnection._parse_trailing_float(resp)

    async def get_output_band_freq(self, output_channel: int, band: int) -> str | None:
        """Read 5-band EQ center frequency label for band 1..5 (opcodes 0x20..0x24)."""
        band_num = max(1, min(EQ_BAND_COUNT, int(band)))
        op = EQ_BAND_FREQ_BASE_OP + band_num - 1
        cmd = bytearray.fromhex("FF550403") + bytes([op, 0xF5, output_channel - 1])
        resp = await self._send_command(
            cmd,
            expect=rf"^Get\s+Out\[{output_channel}\]\s+Band\s+{band_num}\s+Freq\b",
            soft_fail=True,
        )
        return self._parse_band_freq(resp)

    async def get_output_band_gain(
        self, output_channel: int, band: int
    ) -> float | None:
        """Read 5-band EQ gain in dB for band 1..5 (opcodes 0x25..0x29)."""
        band_num = max(1, min(EQ_BAND_COUNT, int(band)))
        op = EQ_BAND_GAIN_BASE_OP + band_num - 1
        cmd = bytearray.fromhex("FF550403") + bytes([op, 0xF5, output_channel - 1])
        resp = await self._send_command(
            cmd,
            expect=rf"^Get\s+Out\[{output_channel}\]\s+Band\s+{band_num}\s+Gain\b",
            soft_fail=True,
        )
        return self._parse_trailing_float(resp)

    async def set_output_band_gain(
        self, output_channel: int, band: int, db: float
    ) -> None:
        """Set 5-band EQ gain (-12..+12 dB, 0.5 dB step) for band 1..5."""
        op = EQ_BAND_GAIN_BASE_OP + max(1, min(EQ_BAND_COUNT, int(band))) - 1
        val = self._encode_db_offset(db)
        cmd = bytearray.fromhex("FF550403") + bytes([op, output_channel - 1, val])
        await self._send_command(cmd, expect=r"Band\s+\d+\s+Gain|Set\s+.*")

    async def get_output_bass(self, output_channel: int) -> float | None:
        """Read Bass gain (-12..+12 dB, opcode 0x2F)."""
        cmd = bytearray.fromhex("FF5504032FF5") + bytes([output_channel - 1])
        resp = await self._send_command(
            cmd,
            expect=rf"^Get\s+Out\[{output_channel}\]\s+Bass\b",
            soft_fail=True,
        )
        return self._parse_trailing_float(resp)

    async def set_output_bass(self, output_channel: int, db: float) -> None:
        """Set Bass gain (-12..+12 dB, 0.5 dB step, opcode 0x2F)."""
        cmd = bytearray.fromhex("FF5504032F") + bytes(
            [output_channel - 1, self._encode_db_offset(db)]
        )
        await self._send_command(cmd, expect=r"Bass|Set\s+.*")

    async def get_output_treble(self, output_channel: int) -> float | None:
        """Read Treble gain (-12..+12 dB, opcode 0x30)."""
        cmd = bytearray.fromhex("FF55040330F5") + bytes([output_channel - 1])
        resp = await self._send_command(
            cmd,
            expect=rf"^Get\s+Out\[{output_channel}\]\s+Treble\b",
            soft_fail=True,
        )
        return self._parse_trailing_float(resp)

    async def set_output_treble(self, output_channel: int, db: float) -> None:
        """Set Treble gain (-12..+12 dB, 0.5 dB step, opcode 0x30)."""
        cmd = bytearray.fromhex("FF55040330") + bytes(
            [output_channel - 1, self._encode_db_offset(db)]
        )
        await self._send_command(cmd, expect=r"Treble|Set\s+.*")

    async def get_output_balance(self, output_channel: int) -> float | None:
        """Read Balance (-12..+12 dB, opcode 0x31)."""
        cmd = bytearray.fromhex("FF55040331F5") + bytes([output_channel - 1])
        resp = await self._send_command(
            cmd,
            expect=rf"^Get\s+Out\[{output_channel}\]\s+Balance\b",
            soft_fail=True,
        )
        return self._parse_balance(resp)

    async def set_output_balance(self, output_channel: int, db: float) -> None:
        """Set Balance (-12..+12 dB, 0.5 dB step, opcode 0x31)."""
        cmd = bytearray.fromhex("FF55040331") + bytes(
            [output_channel - 1, self._encode_db_offset(db)]
        )
        await self._send_command(cmd, expect=r"Balance|Set\s+.*")

    async def get_output_loudness(self, output_channel: int) -> bool | None:
        """Read Loudness on/off (opcode 0x1A); returns None if unparseable."""
        cmd = bytearray.fromhex("FF5504031AF5") + bytes([output_channel - 1])
        resp = await self._send_command(
            cmd,
            expect=rf"^Get\s+Out\[{output_channel}\]\s+Loudness\b",
            soft_fail=True,
        )
        if ":" not in resp:
            return None
        tail = resp.rsplit(":", 1)[-1].strip().lower()
        if tail in {"on", "1", "true", "enabled"}:
            return True
        if tail in {"off", "0", "false", "disabled"}:
            return False
        return None

    async def set_output_loudness(self, output_channel: int, *, on: bool) -> None:
        """Set Loudness on (0x1A) or off (0x1B)."""
        header = "FF5503031A" if on else "FF5503031B"
        cmd = bytearray.fromhex(header) + bytes([output_channel - 1])
        await self._send_command(cmd, expect=r"Loudness|Set\s+.*")

    async def get_output_stereo_mode(self, output_channel: int) -> str | None:
        """Read Output Mode ('stereo' or 'mono', opcode 0x10); None if unparseable."""
        cmd = bytearray.fromhex("FF55040310F5") + bytes([output_channel - 1])
        resp = await self._send_command(
            cmd,
            expect=rf"^Get\s+Out\[{output_channel}\]\s+(?:Stereo|Mono)\b",
            soft_fail=True,
        )
        if ":" not in resp:
            return None
        tail = resp.rsplit(":", 1)[-1].strip().lower()
        if "mono" in tail:
            return "mono"
        if "stereo" in tail:
            return "stereo"
        return None

    async def set_output_stereo_mode(self, output_channel: int, mode: str) -> None:
        """Set Output Mode ('stereo' -> 0x10, 'mono' -> 0x11)."""
        header = "FF55030311" if mode.lower() == "mono" else "FF55030310"
        cmd = bytearray.fromhex(header) + bytes([output_channel - 1])
        await self._send_command(cmd, expect=r"Stereo|Mono|Set\s+.*")

    async def get_output_max_volume(self, output_channel: int) -> int | None:
        """Read hardware Max Volume as 1..100 percent (opcode 0x1F); None on hex."""
        cmd = bytearray.fromhex("FF5504031FF5") + bytes([output_channel - 1])
        resp = await self._send_command(
            cmd,
            expect=rf"^Get\s+Out\[{output_channel}\]\s+Max\s+Volume\b",
            soft_fail=True,
        )
        db = self._parse_trailing_float(resp)
        if db is None:
            return None
        return step_for_db(db)

    async def set_output_max_volume(self, output_channel: int, percent: float) -> None:
        """Set hardware Max Volume 1..100 percent (opcode 0x1F)."""
        num = float(percent)
        if not math.isfinite(num):
            msg = f"Expected a finite max volume percentage, got {percent!r}"
            raise ValueError(msg)
        step = max(DSP_MAX_VOLUME_MIN, min(VOLUME_STEPS, round(num)))
        cmd = bytearray.fromhex("FF5504031F") + bytes([output_channel - 1, step])
        await self._send_command(cmd, expect=r"Max\s+Volume|Set\s+.*")

    async def get_input_gain(self, input_channel: int) -> float | None:
        """Read per-input gain (-12..+12 dB, group 0x02 opcode 0x04)."""
        cmd = bytearray.fromhex("FF55040204F5") + bytes([input_channel - 1])
        resp = await self._send_command(
            cmd,
            expect=rf"^Get\s+In\[{input_channel}\]\s+input\s+gain\b",
            soft_fail=True,
        )
        return self._parse_trailing_float(resp)

    async def set_input_gain(self, input_channel: int, db: float) -> None:
        """Set per-input gain (-12..+12 dB, 0.5 dB step, group 0x02 opcode 0x04)."""
        cmd = bytearray.fromhex("FF55040204") + bytes(
            [input_channel - 1, self._encode_db_offset(db)]
        )
        await self._send_command(cmd, expect=r"input\s+gain|Set\s+.*")

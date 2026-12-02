"""
Unit tests for the firmware version on the device page (issue #230).

The first attempt failed on a live AMS-8 (firmware V1.05.74): the amplifier
answered the query only after the integration had stopped waiting, and the
late "Fw version : V1.05.74" line was then read as the next command's answer,
which dropped the connection on every cycle. These tests model that with a
fake amplifier feeding a real asyncio.StreamReader, so the late reply goes
through the real framing, padding and flush code.

A probe of that amplifier (2026-12-02) then measured the reply at about 4.7 s
after the query. The query now waits 8 s with the command queue held, so it
normally reads its own reply; the slow-reply tests run the real timings on a
fake clock. The late-reply tests stay: absorbing the line wherever it turns
up is the second line of defence.
"""

import asyncio
import contextlib
import logging
from collections.abc import AsyncGenerator, Callable, Generator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.triad_ams import (
    _async_set_device_firmware,
    async_setup_entry,
    diagnostics,
)
from custom_components.triad_ams.connection import (
    FIRMWARE_QUERY,
    TriadConnection,
    parse_firmware_version,
    split_firmware_lines,
)
from custom_components.triad_ams.const import (
    CLEAN_EXCHANGES_TO_SKIP_DRAIN,
    DOMAIN,
    FIRMWARE_QUERY_TIMEOUT,
)
from custom_components.triad_ams.coordinator import (
    TriadCoordinator,
    TriadCoordinatorConfig,
)
from custom_components.triad_ams.exceptions import TransientDeviceError
from custom_components.triad_ams.media_player import TriadAmsMediaPlayer
from tests.conftest import create_async_mock_method

CONN = "custom_components.triad_ams.connection"
FIRMWARE_LINE = "Fw version : V1.05.74"
VERSION = "V1.05.74"
# Patched firmware query wait (seconds); late replies arrive after it.
QUERY_WAIT = 0.2
# Reply delay measured on a live AMS-8, firmware V1.05.74 (seconds).
AMS8_REPLY_DELAY = 4.7


@contextlib.contextmanager
def fake_clock() -> Generator[None]:
    """
    Run the event loop on a fake clock, so long waits take no real time.

    Whenever the loop would block waiting for its next timer, the clock jumps
    straight to that timer instead. Only for tests without real sockets (the
    fake amplifier feeds a StreamReader in memory).
    """
    loop = asyncio.get_running_loop()
    selector = loop._selector  # type: ignore[attr-defined]
    real_select = selector.select
    now = loop.time()

    def _time() -> float:
        return now

    def _select(timeout: float | None = None) -> list[Any]:
        nonlocal now
        events = real_select(0)
        if not events and timeout:
            now += timeout
        return events

    with patch.object(loop, "time", _time), patch.object(selector, "select", _select):
        yield


@contextlib.contextmanager
def real_query_timing() -> Generator[None]:
    """Undo fast_timing for the query: the shipped wait, on a fake clock."""
    with (
        patch(f"{CONN}.FIRMWARE_QUERY_TIMEOUT", FIRMWARE_QUERY_TIMEOUT),
        fake_clock(),
    ):
        yield


def single_nul(text: str) -> bytes:
    """Frame a reply the way single-NUL firmware does."""
    return text.encode() + b"\x00"


def padded(text: str) -> bytes:
    """Frame a reply as a fixed 150-byte NUL-padded frame (issue #164)."""
    return (text.encode() + b"\x00").ljust(150, b"\x00")


def crlf_nul(text: str) -> bytes:
    """Frame a reply with a trailing CR LF before the NUL."""
    return text.encode() + b"\r\n\x00"


FRAMINGS = [single_nul, padded, crlf_nul]


class FakeAmp:
    """
    Fake amplifier: a writer double feeding replies into a real StreamReader.

    ``firmware_plan`` decides what happens to the firmware query's reply:

    - "on_time": answered straight away
    - "never": never answered
    - "before_next": held back, then fed as its own frame just before the
      reply to the next command (the live AMS-8 failure)
    - "bundled": held back, then fed in the same chunk as the next reply
    - "glued": held back, then put in the SAME frame as the next reply,
      separated only by CR LF
    - "instead_of_next": held back, then sent in place of the next reply
    - a float: fed on its own that many seconds after the query
    - bytes: fed verbatim straight away (error and garbage replies)
    """

    def __init__(
        self,
        firmware_plan: str | float | bytes = "on_time",
        frame: Callable[[str], bytes] = single_nul,
    ) -> None:
        """Create the fake with a firmware reply plan and a framing style."""
        self.reader = asyncio.StreamReader()
        self.firmware_plan = firmware_plan
        self.firmware_text = FIRMWARE_LINE
        self.frame = frame
        self.sent: list[bytes] = []
        # Loop time of each write, parallel to ``sent``.
        self.sent_at: list[float] = []
        self.close_calls = 0
        self._held = False

    @property
    def firmware_queries(self) -> int:
        """Return how many firmware queries were written."""
        return self.sent.count(FIRMWARE_QUERY)

    @staticmethod
    def reply_for(command: bytes) -> str:
        """Return the genuine reply to a normal command (distinct per output)."""
        head = command[:6].hex().upper()
        output = command[-1] + 1
        if head == "FF5504031EF5":
            return f"Get Out[{output}] Volume : 0x{0x20 + output:02X}"
        if head == "FF55040317F5":
            return f"Get Out[{output}] Mute status : Unmute"
        if head == "FF5504031DF5":
            return f"Input Source : input {output}"
        if head.startswith("FF55030317"):
            return f"Set Out[{command[5] + 1}] Mute"
        return "command error"

    def write(self, data: bytes) -> None:
        """Receive a command and feed whatever the plan says."""
        data = bytes(data)
        self.sent.append(data)
        self.sent_at.append(asyncio.get_running_loop().time())
        plan = self.firmware_plan
        if data == FIRMWARE_QUERY:
            if plan == "on_time":
                self.reader.feed_data(self.frame(self.firmware_text))
            elif isinstance(plan, bytes):
                self.reader.feed_data(plan)
            elif isinstance(plan, float):
                asyncio.get_running_loop().call_later(
                    plan, self.reader.feed_data, self.frame(self.firmware_text)
                )
            elif plan != "never":
                self._held = True
            return
        reply = self.reply_for(data)
        if not self._held:
            self.reader.feed_data(self.frame(reply))
            return
        self._held = False
        firmware = self.frame(self.firmware_text)
        if plan == "bundled":
            self.reader.feed_data(firmware + self.frame(reply))
        elif plan == "glued":
            self.reader.feed_data(self.frame(f"{self.firmware_text}\r\n{reply}"))
        elif plan == "instead_of_next":
            self.reader.feed_data(firmware)
        else:
            self.reader.feed_data(firmware)
            asyncio.get_running_loop().call_later(
                0.03, self.reader.feed_data, self.frame(reply)
            )

    async def drain(self) -> None:
        """Pretend to flush the transport."""

    def close(self) -> None:
        """Count closes so tests can prove the socket was left alone."""
        self.close_calls += 1

    async def wait_closed(self) -> None:
        """Pretend to wait for the transport to close."""

    def get_extra_info(self, _name: str) -> None:
        """Return no socket."""


@pytest.fixture(autouse=True)
def fast_timing() -> Generator[None]:
    """Shrink the protocol timings so late-reply scenarios run quickly."""
    with (
        patch(f"{CONN}.DEVICE_COMMAND_DELAY", 0.01),
        patch(f"{CONN}.POST_CONNECT_DELAY", 0),
        patch(f"{CONN}.FIRMWARE_QUERY_TIMEOUT", QUERY_WAIT),
        patch(f"{CONN}.CONNECTION_TIMEOUT", 0.6),
    ):
        yield


def connect(amp: FakeAmp) -> tuple[TriadConnection, list[str]]:
    """Return a connection already attached to the fake amp, and its versions."""
    conn = TriadConnection("192.168.1.100", 52000)
    conn._reader = amp.reader
    conn._writer = amp  # type: ignore[assignment]
    conn.connect_count = 1
    seen: list[str] = []
    conn.set_firmware_listener(seen.append)
    return conn, seen


def assert_still_connected(conn: TriadConnection, amp: FakeAmp) -> None:
    """Assert that the socket was neither closed nor replaced."""
    assert conn._reader is amp.reader
    assert conn._writer is amp
    assert amp.close_calls == 0
    assert conn.connect_count == 1


class TestParseFirmwareVersion:
    """Test tolerant parsing of the firmware reply."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Fw version : V1.05.74", "V1.05.74"),
            ("Fw version : V1.0054", "V1.0054"),
            ("  Fw version : V1.0054   ", "V1.0054"),
            ("\x00\x00Fw version : V1.0054\x00\x00\x00", "V1.0054"),
            ("��xx Fw version : V1.0054 $ trailing junk", "V1.0054"),
            ("FW VERSION:v2.10.3", "V2.10.3"),
            ("Firmware Version V3", "V3"),
        ],
    )
    def test_parses_version(self, text: str, expected: str) -> None:
        """A reply containing a version yields it, padding and junk aside."""
        assert parse_firmware_version(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "command error",
            "Fw version :",
            "Fw version : unknown",
            "Get Out[1] Volume : -44.1",
            "AudioSense:Input[3] : 1",
            "V1.0054",
            "��� garbage �",
        ],
    )
    def test_rejects_non_version(self, text: str) -> None:
        """Replies that are not a firmware answer yield None."""
        assert parse_firmware_version(text) is None


class TestSplitFirmwareLines:
    """Only firmware lines are taken out; genuine replies pass untouched."""

    @pytest.mark.parametrize(
        "text",
        [
            "Fw version : V1.05.74",
            "fw VERSION : v1.05.74",
            "FW Version: V1.0054",
            "  Fw version : V1.05.74  ",
            "Firmware version : V2.1",
            "Fw version : unknown",
        ],
    )
    def test_firmware_only_reply_leaves_nothing(self, text: str) -> None:
        """A frame that is just the firmware line has an empty remainder."""
        lines, rest = split_firmware_lines(text)
        assert lines == [text.strip()]
        assert rest == ""

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "command error",
            "Volume : 0x32",
            "Get Out[1] Volume : -44.1",
            "Output Volume : 0x21",
            "Get Out[5] Mute status : mute",
            "Get Out[1] Mute status : Unmute",
            "Set Out[1] Volume Up",
            "Set Out[1] Volume Down",
            "Audio Off",
            "Input Source : input 3",
            "Set output 1 to input 2",
            "Set Output : 0x00",
            "Max Volume : 0x64",
            "Start Vol : 0x10",
            "Trigger 1 On",
            "AudioSense:Input[3] : 1",
            "Reboot Command",
            "Get MAC Add 00:0F:FF:00:00:00",
            "Get Power status : Working",
            # Mentions a version but does not start like the firmware reply
            "Get Out[1] version : V1.0",
            "Hw version : V2",
        ],
    )
    def test_genuine_replies_are_never_taken(self, text: str) -> None:
        """No reply of any real command is mistaken for the firmware line."""
        assert split_firmware_lines(text) == ([], text)

    def test_glued_reply_keeps_the_other_line(self) -> None:
        """A firmware line sharing a frame with a real reply leaves the reply."""
        lines, rest = split_firmware_lines("Fw version : V1.05.74\r\nVolume : 0x32")
        assert lines == ["Fw version : V1.05.74"]
        assert rest == "Volume : 0x32"


class TestFirmwareQuery:
    """TriadConnection.get_firmware_version: the query itself."""

    @pytest.mark.parametrize("frame", FRAMINGS)
    async def test_on_time_reply(self, frame: Callable[[str], bytes]) -> None:
        """A prompt reply is returned and recorded, in every framing."""
        amp = FakeAmp("on_time", frame)
        conn, seen = connect(amp)
        assert await conn.get_firmware_version() == VERSION
        assert amp.sent == [bytes.fromhex("FF55030665")]
        assert conn.firmware_version == VERSION
        assert seen == [VERSION]
        assert_still_connected(conn, amp)

    async def test_slow_reply_within_the_wait(self) -> None:
        """A reply that takes most of the wait is still caught by the query."""
        amp = FakeAmp(QUERY_WAIT * 0.6)
        conn, seen = connect(amp)
        assert await conn.get_firmware_version() == VERSION
        assert seen == [VERSION]

    def test_wait_leaves_margin_over_the_measured_delay(self) -> None:
        """The shipped wait covers the measured AMS-8 delay with room to spare."""
        assert FIRMWARE_QUERY_TIMEOUT - AMS8_REPLY_DELAY >= 3.0

    @pytest.mark.parametrize("delay", [AMS8_REPLY_DELAY, FIRMWARE_QUERY_TIMEOUT - 0.5])
    @pytest.mark.parametrize("frame", FRAMINGS)
    async def test_ams8_reply_delay_is_read_by_the_query(
        self, frame: Callable[[str], bytes], delay: float
    ) -> None:
        """With the shipped wait, a reply after ~4.7 s is the query's own."""
        amp = FakeAmp(delay, frame)
        conn, seen = connect(amp)
        loop = asyncio.get_running_loop()
        with real_query_timing():
            start = loop.time()
            query = asyncio.create_task(conn.get_firmware_version())
            await asyncio.sleep(1.0)
            # A command issued while the query waits must not be written
            # until the query is done (the connection lock is held).
            volume = asyncio.create_task(conn.get_output_volume(3))
            assert await query == VERSION
            answered_at = loop.time()
            assert await volume == pytest.approx(0x23 / 100)
        assert delay <= answered_at - start < delay + 0.5
        assert amp.sent == [FIRMWARE_QUERY, bytes.fromhex("FF5504031EF502")]
        assert amp.sent_at[1] >= answered_at
        assert seen == [VERSION]
        assert_still_connected(conn, amp)

    async def test_reads_past_events_and_noise_until_the_reply(self) -> None:
        """AudioSense events, empty frames and stray text do not end the wait."""
        amp = FakeAmp(
            b"AudioSense:Input[3] : 1\x00"
            b"\x00"
            b"Get Out[1] Volume : -44.1\x00"
            b"Fw version : V1.05.74\x00"
        )
        conn, seen = connect(amp)
        assert await conn.get_firmware_version() == VERSION
        assert seen == [VERSION]
        assert_still_connected(conn, amp)

    @pytest.mark.parametrize(
        "reply",
        [
            b"command error\x00",  # device rejects the query
            b"Command Error\x00",
            b"\xff\xfe garbage \x80\x00",  # undecodable garbage
            b"\x00",  # empty frame
            b"Get Out[1] Volume : -44.1\x00",  # another command's text
            b"Fw version : unknown\x00",  # firmware line that cannot be parsed
            b"garbage without a terminator",
            b"\x00" * 40,  # more junk frames than the query will read past
        ],
    )
    async def test_unusable_reply_fails_soft(
        self, reply: bytes, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Error, garbage, empty and unparseable replies give None, quietly."""
        amp = FakeAmp(reply)
        conn, seen = connect(amp)
        with caplog.at_level(logging.DEBUG):
            assert await conn.get_firmware_version() is None
        assert conn.firmware_version is None
        assert seen == []
        assert_still_connected(conn, amp)
        assert not [r for r in caplog.records if r.levelno > logging.DEBUG]
        # The connection is still usable and in sync afterwards.
        assert await conn.get_output_volume(2) == pytest.approx(0x22 / 100)
        assert_still_connected(conn, amp)

    async def test_command_error_does_not_wait_for_the_timeout(self) -> None:
        """A "command error" answer ends the query at once."""
        amp = FakeAmp(b"command error\x00")
        conn, _seen = connect(amp)
        with patch(f"{CONN}.FIRMWARE_QUERY_TIMEOUT", 30.0):
            assert await asyncio.wait_for(conn.get_firmware_version(), 2.0) is None

    async def test_no_reply_gives_up_after_the_wait(self) -> None:
        """A silent device is abandoned after the wait, without raising."""
        amp = FakeAmp("never")
        conn, seen = connect(amp)
        loop = asyncio.get_running_loop()
        start = loop.time()
        assert await conn.get_firmware_version() is None
        assert QUERY_WAIT <= loop.time() - start < QUERY_WAIT + 0.5
        assert seen == []
        assert_still_connected(conn, amp)

    async def test_no_reply_reenables_stale_flush(self) -> None:
        """After giving up, the next commands flush stale bytes before sending."""
        amp = FakeAmp("never")
        conn, _seen = connect(amp)
        conn._clean_exchanges = CLEAN_EXCHANGES_TO_SKIP_DRAIN
        assert conn._skip_timed_windows()
        assert await conn.get_firmware_version() is None
        assert not conn._skip_timed_windows()

    async def test_transport_failure_still_propagates(self) -> None:
        """A genuinely dead socket is not disguised as a soft failure."""
        amp = FakeAmp("never")
        conn, _seen = connect(amp)
        amp.reader.feed_eof()
        with pytest.raises(asyncio.IncompleteReadError):
            await conn.get_firmware_version()

    async def test_raw_firmware_query_keeps_its_answer(self) -> None:
        """send_raw of the query itself returns the line instead of skipping it."""
        amp = FakeAmp("on_time")
        conn, _seen = connect(amp)
        assert await conn.send_raw(FIRMWARE_QUERY) == FIRMWARE_LINE


class TestLateFirmwareReply:
    """The live AMS-8 failure: the reply turns up after the query gave up."""

    @pytest.mark.parametrize("frame", FRAMINGS)
    @pytest.mark.parametrize("plan", ["before_next", "bundled", "glued"])
    async def test_next_command_gets_its_own_answer(
        self, plan: str, frame: Callable[[str], bytes]
    ) -> None:
        """The late line is recorded and skipped; the next reply is intact."""
        amp = FakeAmp(plan, frame)
        conn, seen = connect(amp)

        assert await conn.get_firmware_version() is None
        assert conn.firmware_version is None

        # The very next command reads the firmware line first.
        assert await conn.get_output_volume(3) == pytest.approx(0x23 / 100)
        assert conn.firmware_version == VERSION
        assert seen == [VERSION]
        assert_still_connected(conn, amp)

        # And everything after it stays in sync.
        assert await conn.get_output_volume(5) == pytest.approx(0x25 / 100)
        assert await conn.get_output_mute(5) is False
        assert await conn.get_output_source(4) == 4
        assert_still_connected(conn, amp)
        assert seen == [VERSION]

    @pytest.mark.parametrize(
        "command",
        [
            lambda c: c.get_output_volume(2),
            lambda c: c.get_output_mute(2),
            lambda c: c.get_output_source(2),
            lambda c: c.set_output_mute(2, mute=True),  # no expected pattern
            lambda c: c.send_raw(bytes.fromhex("FF5504031EF501")),
        ],
    )
    async def test_any_command_absorbs_the_late_line(
        self, command: Callable[[TriadConnection], Any]
    ) -> None:
        """Whichever command reads the late line, it never raises or drops."""
        amp = FakeAmp("before_next")
        conn, seen = connect(amp)
        assert await conn.get_firmware_version() is None
        result = await command(conn)
        assert result is None or FIRMWARE_LINE not in str(result)
        assert seen == [VERSION]
        assert_still_connected(conn, amp)

    @pytest.mark.parametrize("frame", FRAMINGS)
    async def test_late_line_while_idle_is_flushed_and_recorded(
        self, frame: Callable[[str], bytes]
    ) -> None:
        """A reply landing between commands is kept when the buffer is flushed."""
        amp = FakeAmp(QUERY_WAIT + 0.1, frame)
        conn, seen = connect(amp)
        assert await conn.get_firmware_version() is None
        await asyncio.sleep(0.2)  # the late reply is now sitting in the buffer
        assert await conn.get_output_volume(1) == pytest.approx(0x21 / 100)
        assert seen == [VERSION]
        assert_still_connected(conn, amp)

    async def test_late_line_after_framing_was_learned(self) -> None:
        """With the timed flush switched off, the read path still absorbs it."""
        amp = FakeAmp("never")
        conn, seen = connect(amp)
        assert await conn.get_firmware_version() is None
        for _ in range(CLEAN_EXCHANGES_TO_SKIP_DRAIN):
            await conn.get_output_volume(1)
        assert conn._skip_timed_windows()

        amp.reader.feed_data(single_nul(FIRMWARE_LINE))
        assert await conn.get_output_volume(6) == pytest.approx(0x26 / 100)
        assert seen == [VERSION]
        assert_still_connected(conn, amp)

    async def test_unparseable_late_line_is_still_skipped(self) -> None:
        """A firmware line without a usable version cannot desync either."""
        amp = FakeAmp("before_next")
        amp.firmware_text = "Fw version : unknown"
        conn, seen = connect(amp)
        assert await conn.get_firmware_version() is None
        assert await conn.get_output_volume(3) == pytest.approx(0x23 / 100)
        assert seen == []
        assert conn.firmware_version is None
        assert_still_connected(conn, amp)

    async def test_late_line_instead_of_the_reply_fails_soft(self) -> None:
        """If only the firmware line comes back, the command fails softly."""
        amp = FakeAmp("instead_of_next")
        conn, seen = connect(amp)
        assert await conn.get_firmware_version() is None
        with pytest.raises(TransientDeviceError):
            await conn.get_output_volume(3)
        assert seen == [VERSION]
        assert_still_connected(conn, amp)
        assert await conn.get_output_volume(3) == pytest.approx(0x23 / 100)

    async def test_listener_error_cannot_break_the_command(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A failing version listener is contained in the read path."""
        amp = FakeAmp("before_next")
        conn, _seen = connect(amp)

        def _boom(_version: str) -> None:
            msg = "listener failure"
            raise RuntimeError(msg)

        conn.set_firmware_listener(_boom)
        assert await conn.get_firmware_version() is None
        assert await conn.get_output_volume(3) == pytest.approx(0x23 / 100)
        assert conn.firmware_version == VERSION
        assert "Error in firmware version listener" in caplog.text


class TestOtherCommandsUnchanged:
    """Absorbing the firmware line does not loosen normal error handling."""

    async def test_mismatch_still_closes(self) -> None:
        """An unexpected non-firmware reply still drops the socket."""
        amp = FakeAmp()
        conn, _seen = connect(amp)
        amp.reader.feed_data(b"")
        with (
            patch.object(FakeAmp, "reply_for", return_value="Bogus"),
            pytest.raises(OSError, match="Unexpected response"),
        ):
            await conn.get_output_mute(1)
        assert amp.close_calls == 1
        assert conn._writer is None

    async def test_timeout_without_firmware_line_still_raises(self) -> None:
        """A plain read timeout still reaches the coordinator as a timeout."""
        amp = FakeAmp()
        conn, _seen = connect(amp)
        with (
            patch.object(FakeAmp, "write", lambda self, data: self.sent.append(data)),
            pytest.raises(TimeoutError),
        ):
            await conn.get_output_mute(1)

    async def test_audiosense_then_reply_still_works(self) -> None:
        """The single AudioSense skip behaves as before."""
        amp = FakeAmp()
        conn, _seen = connect(amp)
        amp.reader.feed_data(b"")
        with patch.object(FakeAmp, "write", lambda self, data: self.sent.append(data)):
            asyncio.get_running_loop().call_later(
                0.1,
                amp.reader.feed_data,
                b"AudioSense:Input[3] : 1\x00Get Out[1] Mute status : mute\x00",
            )
            assert await conn.get_output_mute(1) is True

    async def test_connect_count_increments_per_connection(self) -> None:
        """Each newly opened socket bumps connect_count exactly once."""
        amp = FakeAmp()
        conn = TriadConnection("192.168.1.100", 52000)
        assert conn.connect_count == 0
        with patch(
            "asyncio.open_connection",
            create_async_mock_method(return_value=(amp.reader, amp)),
        ):
            await conn.connect()
            await conn.connect()  # already connected: no new socket
            assert conn.connect_count == 1
            conn.close_nowait()
            await conn.connect()
            assert conn.connect_count == 2


@contextlib.asynccontextmanager
async def running_coordinator(
    amp: FakeAmp,
) -> AsyncGenerator[tuple[TriadCoordinator, TriadConnection, list[bool], list[str]]]:
    """Run a real coordinator and connection against the fake amplifier."""
    conn = TriadConnection("192.168.1.100", 52000)
    config = TriadCoordinatorConfig(
        host="192.168.1.100",
        port=52000,
        input_count=8,
        min_send_interval=0.0,
        poll_interval=60.0,
    )
    coord = TriadCoordinator(config, connection=conn)
    availability: list[bool] = []
    versions: list[str] = []

    def _on_availability(*, is_available: bool) -> None:
        availability.append(is_available)

    with patch(
        "asyncio.open_connection",
        create_async_mock_method(return_value=(amp.reader, amp)),
    ):
        coord.add_availability_listener(_on_availability)
        coord.add_firmware_listener(versions.append)
        await coord.start()
        try:
            yield coord, conn, availability, versions
        finally:
            await coord.stop()


class TestCoordinatorWithLateReply:
    """The whole stack against the live AMS-8 failure sequence."""

    @pytest.mark.parametrize("frame", FRAMINGS)
    @pytest.mark.parametrize("plan", ["before_next", "bundled", "glued"])
    async def test_live_ams8_sequence(
        self, plan: str, frame: Callable[[str], bytes]
    ) -> None:
        """Late reply: right answers, one connection, never unavailable."""
        amp = FakeAmp(plan, frame)
        async with running_coordinator(amp) as (coord, conn, availability, versions):
            # A burst like entity setup: the query lands in the middle of it.
            results = await asyncio.gather(
                coord.get_output_volume(1),
                coord.get_output_volume(2),
                coord.get_output_mute(3),
                coord.get_output_source(4),
            )
            await coord._queue.join()
            assert results[0] == pytest.approx(0x21 / 100)
            assert results[1] == pytest.approx(0x22 / 100)
            assert results[2] is False
            assert results[3] == 4

            # The query timed out, and the command after it absorbed the reply.
            assert amp.firmware_queries == 1
            assert await coord.get_output_volume(7) == pytest.approx(0x27 / 100)
            await coord._queue.join()

            assert coord.firmware_version == VERSION
            assert versions == [VERSION]
            assert conn.connect_count == 1
            assert amp.close_calls == 0
            assert availability == []
            assert coord.is_available is True
            assert amp.firmware_queries == 1

    @pytest.mark.parametrize("delay", [AMS8_REPLY_DELAY, FIRMWARE_QUERY_TIMEOUT - 0.5])
    async def test_slow_reply_is_read_by_the_query_with_the_queue_held(
        self, delay: float
    ) -> None:
        """
        The measured AMS-8 timing with the shipped wait, on a fake clock.

        The query reads its own reply after ~4.7 s. Commands issued in the
        meantime stay queued, are sent only after the reply has been read,
        and each gets its own answer.
        """
        amp = FakeAmp(delay)
        loop = asyncio.get_running_loop()
        returned: list[str | None] = []
        version_at: list[float] = []
        with real_query_timing():
            async with running_coordinator(amp) as (
                coord,
                conn,
                availability,
                versions,
            ):
                real_query = conn.get_firmware_version

                async def _spy() -> str | None:
                    returned.append(await real_query())
                    return returned[-1]

                coord.add_firmware_listener(lambda _v: version_at.append(loop.time()))
                with patch.object(conn, "get_firmware_version", _spy):
                    # The first success queues the query (once per start).
                    assert await coord.get_output_volume(1) == pytest.approx(0x21 / 100)
                    # These arrive while the query is waiting for its reply.
                    results = await asyncio.gather(
                        coord.get_output_volume(2),
                        coord.get_output_mute(3),
                        coord.get_output_source(4),
                        coord.get_output_volume(5),
                    )
                    await coord._queue.join()

                assert results[0] == pytest.approx(0x22 / 100)
                assert results[1] is False
                assert results[2] == 4
                assert results[3] == pytest.approx(0x25 / 100)

                # The query itself returned the version; nothing was absorbed
                # by another command.
                assert returned == [VERSION]
                assert versions == [VERSION]
                assert coord.firmware_version == VERSION

                # Nothing was written between the query and its reply.
                assert amp.sent.index(FIRMWARE_QUERY) == 1
                assert len(amp.sent) == 6
                query_at = amp.sent_at[1]
                assert len(version_at) == 1
                assert delay <= version_at[0] - query_at < delay + 0.5
                assert amp.sent_at[2] >= version_at[0]

                assert amp.firmware_queries == 1
                assert conn.connect_count == 1
                assert amp.close_calls == 0
                assert availability == []
                assert coord.is_available is True

    async def test_silent_amp_holds_the_queue_for_the_wait_once(self) -> None:
        """No reply at all: the queue is held for the shipped wait, one time."""
        amp = FakeAmp("never")
        with real_query_timing():
            async with running_coordinator(amp) as (
                coord,
                conn,
                availability,
                versions,
            ):
                assert await coord.get_output_volume(1) == pytest.approx(0x21 / 100)
                assert await coord.get_output_volume(2) == pytest.approx(0x22 / 100)
                held = amp.sent_at[2] - amp.sent_at[1]
                assert FIRMWARE_QUERY_TIMEOUT <= held < FIRMWARE_QUERY_TIMEOUT + 0.5

                # Later commands are not held up again.
                assert await coord.get_output_volume(3) == pytest.approx(0x23 / 100)
                await coord._queue.join()
                assert amp.sent_at[3] - amp.sent_at[2] < 1.0
                assert amp.firmware_queries == 1
                assert versions == []
                assert conn.connect_count == 1
                assert amp.close_calls == 0
                assert availability == []

    async def test_reply_instead_of_next_answer_never_reconnects(self) -> None:
        """Even if a command loses its reply to the late line, nothing drops."""
        amp = FakeAmp("instead_of_next")
        async with running_coordinator(amp) as (coord, conn, availability, versions):
            assert await coord.get_output_volume(1) == pytest.approx(0x21 / 100)
            with pytest.raises(TransientDeviceError):
                await coord.get_output_volume(2)
            assert await coord.get_output_volume(2) == pytest.approx(0x22 / 100)
            assert versions == [VERSION]
            assert conn.connect_count == 1
            assert amp.close_calls == 0
            assert availability == []

    @pytest.mark.parametrize(
        "plan",
        ["never", b"command error\x00", b"\xff\xfe garbage \x80\x00", b"\x00"],
    )
    async def test_unanswered_query_never_reconnects(self, plan: str | bytes) -> None:
        """No reply, error and garbage: version unset, connection untouched."""
        amp = FakeAmp(plan)
        async with running_coordinator(amp) as (coord, conn, availability, versions):
            assert await coord.get_output_volume(1) == pytest.approx(0x21 / 100)
            await coord._queue.join()
            assert await coord.get_output_volume(2) == pytest.approx(0x22 / 100)
            assert await coord.get_output_mute(2) is False
            await coord._queue.join()

            assert amp.firmware_queries == 1
            assert coord.firmware_version is None
            assert versions == []
            assert conn.connect_count == 1
            assert amp.close_calls == 0
            assert availability == []

    async def test_on_time_reply_is_reported_once(self) -> None:
        """The normal case: one query, one notification."""
        amp = FakeAmp("on_time")
        async with running_coordinator(amp) as (coord, conn, availability, versions):
            for output in (1, 2, 3):
                await coord.get_output_volume(output)
            await coord._queue.join()
            assert amp.firmware_queries == 1
            assert coord.firmware_version == VERSION
            assert versions == [VERSION]
            assert conn.connect_count == 1
            assert availability == []

    async def test_query_is_not_repeated_after_a_reconnect(self) -> None:
        """A reconnect does not send the query again (once per start)."""
        amp = FakeAmp("never")
        async with running_coordinator(amp) as (coord, conn, _availability, versions):
            await coord.get_output_volume(1)
            await coord._queue.join()
            assert amp.firmware_queries == 1

            conn.close_nowait()
            await coord.get_output_volume(1)
            await coord.get_output_volume(2)
            await coord._queue.join()

            assert conn.connect_count == 2
            assert amp.firmware_queries == 1
            assert versions == []

    async def test_no_query_before_a_command_has_succeeded(self) -> None:
        """Starting the coordinator alone sends nothing to the device."""
        amp = FakeAmp("on_time")
        async with running_coordinator(amp) as (coord, _conn, _availability, _v):
            await asyncio.sleep(0.05)
            assert amp.sent == []
            assert coord.firmware_version is None


@pytest.fixture
def fw_connection(mock_connection: MagicMock) -> MagicMock:
    """Mock connection that supports and answers the firmware query."""
    mock_connection.connect_count = 1
    mock_connection.get_firmware_version = create_async_mock_method(
        return_value="V1.0054"
    )
    return mock_connection


@pytest.fixture
async def coordinator(fw_connection: MagicMock) -> Any:
    """Create a started coordinator on the firmware-aware mock connection."""
    config = TriadCoordinatorConfig(
        host="192.168.1.100",
        port=52000,
        input_count=8,
        min_send_interval=0.0,
        poll_interval=60.0,
    )
    coord = TriadCoordinator(config, connection=fw_connection)
    await coord.start()
    try:
        yield coord
    finally:
        await coord.stop()


class TestCoordinatorFirmwareQuery:
    """Scheduling and fail-soft result handling, on a mocked connection."""

    async def test_registers_for_versions_read_off_the_wire(
        self, coordinator: TriadCoordinator, fw_connection: MagicMock
    ) -> None:
        """The connection reports late versions straight to the coordinator."""
        fw_connection.set_firmware_listener.assert_called_once()
        report = fw_connection.set_firmware_listener.call_args[0][0]
        seen: list[str] = []
        coordinator.add_firmware_listener(seen.append)
        report("V1.05.74")
        report("V1.05.74")  # the same version again is not re-announced
        assert coordinator.firmware_version == "V1.05.74"
        assert seen == ["V1.05.74"]

    async def test_query_sent_once(
        self, coordinator: TriadCoordinator, fw_connection: MagicMock
    ) -> None:
        """Many commands, and a new connection, trigger exactly one query."""
        seen: list[str] = []
        coordinator.add_firmware_listener(seen.append)
        for _ in range(5):
            await coordinator.get_output_volume(1)
        await coordinator._queue.join()
        fw_connection.connect_count = 2
        await coordinator.get_output_volume(1)
        await coordinator._queue.join()

        fw_connection.get_firmware_version.assert_called_once()
        assert coordinator.firmware_version == "V1.0054"
        assert seen == ["V1.0054"]

    async def test_query_does_not_block_the_triggering_command(
        self, coordinator: TriadCoordinator, fw_connection: MagicMock
    ) -> None:
        """The first command returns before the query has been answered."""
        release = asyncio.Event()

        async def _slow_firmware() -> str:
            await release.wait()
            return "V1.0054"

        fw_connection.get_firmware_version = MagicMock(side_effect=_slow_firmware)
        assert await coordinator.get_output_volume(1) == 0.5
        assert coordinator.firmware_version is None
        release.set()
        await coordinator._queue.join()
        assert coordinator.firmware_version == "V1.0054"

    async def test_no_query_after_a_failed_first_command(
        self, coordinator: TriadCoordinator, fw_connection: MagicMock
    ) -> None:
        """The query waits for a command that worked."""
        fw_connection.get_output_volume = create_async_mock_method(
            side_effect=OSError("down")
        )
        with pytest.raises(OSError, match="down"):
            await coordinator.get_output_volume(1)
        await coordinator._queue.join()
        fw_connection.get_firmware_version.assert_not_called()

    @pytest.mark.parametrize(
        "side_effect",
        [
            None,  # connection reported "no usable reply"
            TimeoutError("late"),
            OSError("boom"),
            ConnectionResetError("reset"),
            asyncio.IncompleteReadError(b"", 1),
            TransientDeviceError("shrug"),
        ],
    )
    async def test_failed_query_never_drops_connection(
        self,
        coordinator: TriadCoordinator,
        fw_connection: MagicMock,
        side_effect: Exception | None,
    ) -> None:
        """No failure of the query closes the socket or flips availability."""
        fw_connection.get_firmware_version = create_async_mock_method(
            return_value=None, side_effect=side_effect
        )
        seen: list[str] = []
        availability: list[bool] = []

        def _on_availability(*, is_available: bool) -> None:
            availability.append(is_available)

        coordinator.add_firmware_listener(seen.append)
        coordinator.add_availability_listener(_on_availability)

        await coordinator.get_output_volume(1)
        await coordinator._queue.join()

        fw_connection.get_firmware_version.assert_called_once()
        assert coordinator.firmware_version is None
        assert seen == []
        assert coordinator.is_available is True
        assert availability == []
        fw_connection.close_nowait.assert_not_called()
        # The queue keeps working and the query is not retried
        assert await coordinator.get_output_volume(1) == 0.5
        await coordinator._queue.join()
        fw_connection.get_firmware_version.assert_called_once()

    async def test_listener_error_is_contained(
        self, coordinator: TriadCoordinator, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A failing listener does not break the worker or other listeners."""
        seen: list[str] = []

        def _boom(_version: str) -> None:
            msg = "listener failure"
            raise RuntimeError(msg)

        unsub = coordinator.add_firmware_listener(_boom)
        coordinator.add_firmware_listener(seen.append)
        await coordinator.get_output_volume(1)
        await coordinator._queue.join()
        assert seen == ["V1.0054"]
        assert "Error in firmware listener" in caplog.text
        assert await coordinator.get_output_volume(1) == 0.5
        unsub()
        unsub()  # idempotent
        assert _boom not in coordinator._firmware_listeners

    async def test_no_query_on_connections_without_support(
        self, mock_connection: MagicMock
    ) -> None:
        """Plain test doubles are never sent the query."""
        config = TriadCoordinatorConfig(
            host="h", port=1, input_count=8, min_send_interval=0.0, poll_interval=60.0
        )
        coord = TriadCoordinator(config, connection=mock_connection)
        await coord.start()
        try:
            await coord.get_output_volume(1)
            await coord._queue.join()
        finally:
            await coord.stop()
        mock_connection.get_firmware_version.assert_not_called()

    async def test_stop_with_query_pending_is_clean(
        self, fw_connection: MagicMock
    ) -> None:
        """Stopping while the query is still queued raises and leaks nothing."""
        config = TriadCoordinatorConfig(
            host="h", port=1, input_count=8, min_send_interval=0.0, poll_interval=60.0
        )
        coord = TriadCoordinator(config, connection=fw_connection)
        await coord.start()
        coord._maybe_queue_firmware_query()
        await coord.stop()
        await asyncio.sleep(0)
        assert coord.firmware_version is None


class TestDeviceRegistryFirmware:
    """Test that the firmware version lands on the device registry entry."""

    @pytest.fixture
    def entry(self, hass: HomeAssistant) -> MockConfigEntry:
        """Create a config entry registered with Home Assistant."""
        entry = MockConfigEntry(domain=DOMAIN, title="Triad AMS 8x8", data={})
        entry.add_to_hass(hass)
        return entry

    async def test_updates_existing_device_once(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        """An existing device gets sw_version set; a repeat writes nothing."""
        registry = dr.async_get(hass)
        device = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
            manufacturer="Triad",
            model="Audio Matrix",
        )
        assert device.sw_version is None

        _async_set_device_firmware(hass, entry, VERSION)

        updated = registry.async_get(device.id)
        assert updated is not None
        assert updated.sw_version == VERSION
        assert updated.model == "Audio Matrix"

        with patch.object(registry, "async_update_device") as update:
            _async_set_device_firmware(hass, entry, VERSION)
        update.assert_not_called()

    @pytest.mark.parametrize("version", [None, "", 12, MagicMock()])
    async def test_unusable_version_leaves_sw_version_unset(
        self, hass: HomeAssistant, entry: MockConfigEntry, version: object
    ) -> None:
        """Nothing is written when there is no version to report."""
        registry = dr.async_get(hass)
        device = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
        )
        _async_set_device_firmware(hass, entry, version)
        updated = registry.async_get(device.id)
        assert updated is not None
        assert updated.sw_version is None

    async def test_missing_device_is_ignored(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        """A reply that arrives before the device exists creates nothing."""
        _async_set_device_firmware(hass, entry, VERSION)
        assert len(dr.async_get(hass).devices) == 0

    async def test_late_reply_reaches_the_device_registry(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        """A version absorbed by a later command still sets sw_version."""
        registry = dr.async_get(hass)
        device = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
        )
        amp = FakeAmp("before_next")
        async with running_coordinator(amp) as (coord, conn, availability, _versions):
            coord.add_firmware_listener(
                lambda version: _async_set_device_firmware(hass, entry, version)
            )
            await coord.get_output_volume(1)
            await coord._queue.join()
            current = registry.async_get(device.id)
            assert current is not None
            assert current.sw_version is None  # the query went unanswered

            assert await coord.get_output_volume(2) == pytest.approx(0x22 / 100)
            current = registry.async_get(device.id)
            assert current is not None
            assert current.sw_version == VERSION
            assert conn.connect_count == 1
            assert availability == []

    async def test_setup_entry_wires_listener_to_registry(self) -> None:
        """async_setup_entry subscribes to the coordinator's firmware result."""
        hass = MagicMock(spec=HomeAssistant)
        hass.config_entries = MagicMock()
        hass.config_entries.async_forward_entry_setups = create_async_mock_method(
            return_value=True
        )
        entry = MagicMock(spec=ConfigEntry)
        entry.entry_id = "test_entry_123"
        entry.data = {"host": "192.168.1.100", "port": 52000, "input_count": 8}
        entry.options = {"output_max_volumes": {}}
        unsub = MagicMock()
        with (
            patch("custom_components.triad_ams.TriadCoordinator") as coord_class,
            patch(
                "custom_components.triad_ams.repairs.async_setup_entry",
                create_async_mock_method(),
            ),
            patch(
                "custom_components.triad_ams._async_set_device_firmware"
            ) as set_firmware,
        ):
            coord = coord_class.return_value
            coord.start = create_async_mock_method()
            coord.firmware_version = None
            coord.add_firmware_listener = MagicMock(return_value=unsub)

            assert await async_setup_entry(hass, entry) is True

            coord.add_firmware_listener.assert_called_once()
            entry.async_on_unload.assert_any_call(unsub)
            listener = coord.add_firmware_listener.call_args[0][0]
            listener(VERSION)
            set_firmware.assert_called_with(hass, entry, VERSION)


class TestDiagnosticsFirmware:
    """Test that diagnostics report the firmware version."""

    @pytest.mark.parametrize("version", [VERSION, None])
    async def test_diagnostics_include_firmware(
        self, mock_coordinator: MagicMock, version: str | None
    ) -> None:
        """The coordinator block carries the version, or None when unknown."""
        mock_coordinator.is_available = True
        mock_coordinator.firmware_version = version
        entry = MagicMock(spec=ConfigEntry)
        entry.entry_id = "test_entry_123"
        entry.title = "Test Triad AMS"
        entry.data = {"host": "192.168.1.100", "port": 52000, "model": "AMS8"}
        entry.runtime_data = mock_coordinator

        result = await diagnostics.async_get_config_entry_diagnostics(
            MagicMock(spec=HomeAssistant), entry
        )
        assert result["coordinator"]["firmware_version"] == version


class TestDeviceInfoFirmware:
    """Test the model_id and sw_version fields of the entity DeviceInfo."""

    @staticmethod
    def _entity(firmware: str | None, data: dict[str, Any]) -> TriadAmsMediaPlayer:
        output = MagicMock()
        output.number = 1
        output.coordinator.firmware_version = firmware
        entry = MagicMock(spec=ConfigEntry)
        entry.entry_id = "test_entry_123"
        entry.title = "Test Triad AMS"
        entry.options = {}
        entry.data = data
        return TriadAmsMediaPlayer(output, entry, {})

    def test_model_id_from_configured_model(self) -> None:
        """The configured model becomes model_id; model stays as before."""
        info = self._entity(None, {"model": "AMS8"}).device_info
        assert info is not None
        assert info["model_id"] == "AMS8"
        assert info["model"] == "Audio Matrix"
        assert "sw_version" not in info

    def test_no_model_id_without_configured_model(self) -> None:
        """Entries without a model do not invent a model_id."""
        info = self._entity(None, {}).device_info
        assert info is not None
        assert "model_id" not in info

    def test_sw_version_when_already_known(self) -> None:
        """Entities created after the reply carry sw_version directly."""
        info = self._entity(VERSION, {"model": "AMS16"}).device_info
        assert info is not None
        assert info["sw_version"] == VERSION

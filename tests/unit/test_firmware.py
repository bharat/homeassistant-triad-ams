"""Unit tests for the read-only firmware version query (issue #230)."""

import asyncio
import logging
from collections.abc import Callable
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
)
from custom_components.triad_ams.const import CLEAN_EXCHANGES_TO_SKIP_DRAIN, DOMAIN
from custom_components.triad_ams.coordinator import (
    TriadCoordinator,
    TriadCoordinatorConfig,
)
from custom_components.triad_ams.media_player import TriadAmsMediaPlayer
from tests.conftest import create_async_mock_method

FIRMWARE_REPLY = b"Fw version : V1.0054\x00"


def _replies(*frames: bytes) -> Callable[..., bytes]:
    """Return a readuntil side effect that yields the given frames in order."""
    pending = list(frames)

    def _next(*_args: Any, **_kwargs: Any) -> bytes:
        return pending.pop(0)

    return _next


@pytest.fixture
def reader() -> MagicMock:
    """Create a mock StreamReader that answers the firmware query."""
    mock = MagicMock()
    mock.readuntil = create_async_mock_method(return_value=FIRMWARE_REPLY)
    mock.readexactly = create_async_mock_method(side_effect=TimeoutError())
    mock.read = create_async_mock_method(side_effect=TimeoutError())
    return mock


@pytest.fixture
def writer() -> MagicMock:
    """Create a mock StreamWriter."""
    mock = MagicMock()
    mock.write = MagicMock()
    mock.drain = create_async_mock_method()
    mock.close = MagicMock()
    mock.wait_closed = create_async_mock_method()
    return mock


@pytest.fixture
def connection(reader: MagicMock, writer: MagicMock) -> TriadConnection:
    """Create a TriadConnection that is already connected to the mocks."""
    conn = TriadConnection("192.168.1.100", 52000)
    conn._reader = reader
    conn._writer = writer
    return conn


def _assert_still_connected(
    conn: TriadConnection, reader: MagicMock, writer: MagicMock
) -> None:
    """Assert that the socket was neither closed nor replaced."""
    assert conn._reader is reader
    assert conn._writer is writer
    writer.close.assert_not_called()


class TestParseFirmwareVersion:
    """Test tolerant parsing of the firmware reply."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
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


class TestConnectionFirmwareQuery:
    """Test TriadConnection.get_firmware_version and its fail-soft handling."""

    async def test_returns_version_and_sends_read_only_frame(
        self, connection: TriadConnection, writer: MagicMock
    ) -> None:
        """The documented 5-byte query is sent and the version returned."""
        assert await connection.get_firmware_version() == "V1.0054"
        writer.write.assert_called_once_with(bytes.fromhex("FF55030665"))
        assert bytes.fromhex("FF55030665") == FIRMWARE_QUERY

    async def test_skips_unsolicited_audiosense_event(
        self, connection: TriadConnection, reader: MagicMock
    ) -> None:
        """An AudioSense event ahead of the reply is skipped, as elsewhere."""
        reader.readuntil = create_async_mock_method(
            side_effect=_replies(b"AudioSense:Input[3] : 1\x00", FIRMWARE_REPLY)
        )
        assert await connection.get_firmware_version() == "V1.0054"

    @pytest.mark.parametrize(
        "reply",
        [
            b"Get Out[1] Volume : -44.1\x00",  # mismatch (another command's text)
            b"\xff\xfe garbage \x80\x00",  # undecodable garbage
            b"\x00",  # empty frame
            b"command error\x00",  # device rejects the query
            b"Fw version : unknown\x00",  # matches loosely, cannot be parsed
        ],
    )
    async def test_bad_reply_leaves_connection_up(
        self,
        connection: TriadConnection,
        reader: MagicMock,
        writer: MagicMock,
        reply: bytes,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Mismatch, garbage, empty, error and unparseable replies fail soft."""
        reader.readuntil = create_async_mock_method(return_value=reply)
        with caplog.at_level(logging.DEBUG):
            assert await connection.get_firmware_version() is None
        _assert_still_connected(connection, reader, writer)
        assert not [r for r in caplog.records if r.levelno > logging.DEBUG]

    async def test_timeout_leaves_connection_up(
        self,
        connection: TriadConnection,
        reader: MagicMock,
        writer: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """No reply at all fails soft instead of raising TimeoutError."""
        reader.readuntil = create_async_mock_method(side_effect=TimeoutError())
        with caplog.at_level(logging.DEBUG):
            assert await connection.get_firmware_version() is None
        _assert_still_connected(connection, reader, writer)
        assert not [r for r in caplog.records if r.levelno > logging.DEBUG]

    async def test_real_read_timeout_is_bounded(
        self, connection: TriadConnection, reader: MagicMock, writer: MagicMock
    ) -> None:
        """A silent device is abandoned after the short firmware timeout."""

        async def _never(*_args: Any, **_kwargs: Any) -> bytes:
            await asyncio.sleep(3600)
            return b""

        reader.readuntil = _never
        with patch(
            "custom_components.triad_ams.connection.FIRMWARE_QUERY_TIMEOUT", 0.05
        ):
            assert await connection.get_firmware_version() is None
        _assert_still_connected(connection, reader, writer)

    async def test_soft_failure_reenables_stale_flush(
        self, connection: TriadConnection, reader: MagicMock
    ) -> None:
        """After a soft failure a late reply is flushed before the next send."""
        connection._clean_exchanges = CLEAN_EXCHANGES_TO_SKIP_DRAIN
        assert connection._skip_timed_windows()
        reader.readuntil = create_async_mock_method(side_effect=TimeoutError())
        assert await connection.get_firmware_version() is None
        assert not connection._skip_timed_windows()

    async def test_transport_failure_still_propagates(
        self, connection: TriadConnection, reader: MagicMock
    ) -> None:
        """A genuinely dead socket is not disguised as a soft failure."""
        reader.readuntil = create_async_mock_method(side_effect=ConnectionResetError())
        with pytest.raises(ConnectionResetError):
            await connection.get_firmware_version()

    async def test_other_commands_still_close_on_mismatch(
        self, connection: TriadConnection, reader: MagicMock, writer: MagicMock
    ) -> None:
        """The fail-soft option does not change existing commands."""
        reader.readuntil = create_async_mock_method(return_value=b"Bogus\x00")
        with pytest.raises(OSError, match="Unexpected response"):
            await connection.get_output_mute(1)
        writer.close.assert_called_once()
        assert connection._writer is None

    async def test_other_commands_still_raise_on_timeout(
        self, connection: TriadConnection, reader: MagicMock
    ) -> None:
        """A read timeout on a normal command still reaches the coordinator."""
        reader.readuntil = create_async_mock_method(side_effect=TimeoutError())
        with pytest.raises(TimeoutError):
            await connection.get_output_mute(1)

    async def test_connect_count_increments_per_connection(
        self, reader: MagicMock, writer: MagicMock
    ) -> None:
        """Each newly opened socket bumps connect_count exactly once."""
        conn = TriadConnection("192.168.1.100", 52000)
        assert conn.connect_count == 0
        with (
            patch(
                "asyncio.open_connection",
                create_async_mock_method(return_value=(reader, writer)),
            ),
            patch("custom_components.triad_ams.connection.POST_CONNECT_DELAY", 0),
        ):
            await conn.connect()
            await conn.connect()  # already connected: no new socket
            assert conn.connect_count == 1
            conn.close_nowait()
            await conn.connect()
            assert conn.connect_count == 2


@pytest.fixture
def fw_connection(mock_connection: MagicMock) -> MagicMock:
    """Mock connection that tracks connections and answers the firmware query."""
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
    """Test once-per-connection scheduling and fail-soft result handling."""

    async def test_no_query_before_first_command(
        self, coordinator: TriadCoordinator, fw_connection: MagicMock
    ) -> None:
        """Starting the coordinator alone does not touch the device."""
        await asyncio.sleep(0.05)
        fw_connection.get_firmware_version.assert_not_called()
        assert coordinator.firmware_version is None

    async def test_query_sent_once_per_connection(
        self, coordinator: TriadCoordinator, fw_connection: MagicMock
    ) -> None:
        """Many commands on one connection trigger exactly one query."""
        seen: list[str] = []
        coordinator.add_firmware_listener(seen.append)
        for _ in range(5):
            await coordinator.get_output_volume(1)
        await coordinator._queue.join()

        fw_connection.get_firmware_version.assert_called_once()
        assert coordinator.firmware_version == "V1.0054"
        assert seen == ["V1.0054"]

    async def test_query_does_not_block_the_triggering_command(
        self, coordinator: TriadCoordinator, fw_connection: MagicMock
    ) -> None:
        """The command that opened the connection returns before the query."""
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

    async def test_query_repeated_after_reconnect(
        self, coordinator: TriadCoordinator, fw_connection: MagicMock
    ) -> None:
        """A new connection gets its own single query."""
        seen: list[str] = []
        coordinator.add_firmware_listener(seen.append)
        await coordinator.get_output_volume(1)
        await coordinator._queue.join()

        fw_connection.connect_count = 2
        fw_connection.get_firmware_version = create_async_mock_method(
            return_value="V1.0060"
        )
        await coordinator.get_output_volume(1)
        await coordinator.get_output_volume(1)
        await coordinator._queue.join()

        fw_connection.get_firmware_version.assert_called_once()
        assert coordinator.firmware_version == "V1.0060"
        assert seen == ["V1.0054", "V1.0060"]

    async def test_stale_query_skipped_when_connection_replaced(
        self, coordinator: TriadCoordinator, fw_connection: MagicMock
    ) -> None:
        """A query queued for a connection that has since gone is not sent."""
        coordinator._maybe_queue_firmware_query()  # queued for connection 1
        fw_connection.connect_count = 2
        await coordinator.get_output_volume(1)
        await coordinator._queue.join()

        fw_connection.get_firmware_version.assert_called_once()

    async def test_listener_not_called_when_version_unchanged(
        self, coordinator: TriadCoordinator, fw_connection: MagicMock
    ) -> None:
        """Reconnecting to the same firmware does not re-notify."""
        seen: list[str] = []
        unsub = coordinator.add_firmware_listener(seen.append)
        await coordinator.get_output_volume(1)
        await coordinator._queue.join()
        fw_connection.connect_count = 2
        await coordinator.get_output_volume(1)
        await coordinator._queue.join()
        assert seen == ["V1.0054"]
        unsub()
        unsub()  # idempotent
        assert coordinator._firmware_listeners == []

    @pytest.mark.parametrize(
        "side_effect",
        [
            None,  # connection reported "no usable reply"
            TimeoutError("late"),
            OSError("boom"),
            ConnectionResetError("reset"),
            asyncio.IncompleteReadError(b"", 1),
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
        fw_connection.connect.assert_called()  # only the idempotent ensure
        # The queue keeps working and the query is not retried on this connection
        assert await coordinator.get_output_volume(1) == 0.5
        await coordinator._queue.join()
        fw_connection.get_firmware_version.assert_called_once()

    async def test_failed_query_keeps_previously_known_version(
        self, coordinator: TriadCoordinator, fw_connection: MagicMock
    ) -> None:
        """A later unanswered query does not erase a known version."""
        await coordinator.get_output_volume(1)
        await coordinator._queue.join()
        fw_connection.connect_count = 2
        fw_connection.get_firmware_version = create_async_mock_method(return_value=None)
        await coordinator.get_output_volume(1)
        await coordinator._queue.join()
        assert coordinator.firmware_version == "V1.0054"

    async def test_listener_error_is_contained(
        self, coordinator: TriadCoordinator, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A failing listener does not break the worker or other listeners."""
        seen: list[str] = []

        def _boom(_version: str) -> None:
            msg = "listener failure"
            raise RuntimeError(msg)

        coordinator.add_firmware_listener(_boom)
        coordinator.add_firmware_listener(seen.append)
        await coordinator.get_output_volume(1)
        await coordinator._queue.join()
        assert seen == ["V1.0054"]
        assert "Error in firmware listener" in caplog.text
        assert await coordinator.get_output_volume(1) == 0.5

    async def test_no_query_when_connection_has_no_counter(
        self, mock_connection: MagicMock
    ) -> None:
        """Connections that do not track generations are left alone."""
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

    async def test_updates_existing_device(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        """An existing device gets sw_version set from the reply."""
        registry = dr.async_get(hass)
        device = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
            manufacturer="Triad",
            model="Audio Matrix",
        )
        assert device.sw_version is None

        _async_set_device_firmware(hass, entry, "V1.0054")

        updated = registry.async_get(device.id)
        assert updated is not None
        assert updated.sw_version == "V1.0054"
        assert updated.model == "Audio Matrix"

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
        _async_set_device_firmware(hass, entry, "V1.0054")
        assert len(dr.async_get(hass).devices) == 0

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
            listener("V1.0054")
            set_firmware.assert_called_with(hass, entry, "V1.0054")


class TestDiagnosticsFirmware:
    """Test that diagnostics report the firmware version."""

    @pytest.mark.parametrize("version", ["V1.0054", None])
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
        info = self._entity("V1.0054", {"model": "AMS16"}).device_info
        assert info is not None
        assert info["sw_version"] == "V1.0054"

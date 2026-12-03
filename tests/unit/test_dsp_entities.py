"""Unit tests for Triad AMS DSP protocol commands, coordinator cache, and entities."""

from __future__ import annotations

import asyncio
import math
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory

from custom_components.triad_ams import button, number, select, switch
from custom_components.triad_ams.connection import TriadConnection
from custom_components.triad_ams.coordinator import (
    TriadCoordinator,
    TriadCoordinatorConfig,
)
from custom_components.triad_ams.dsp_common import cleanup_platform_entities
from custom_components.triad_ams.exceptions import (
    SoftReadTimeoutError,
    TransientDeviceError,
)
from custom_components.triad_ams.volume_lut import step_for_db
from tests.conftest import create_async_mock_method

if TYPE_CHECKING:
    from collections.abc import Coroutine


def _make_entry() -> MagicMock:
    """Create a mock Triad AMS config entry with active outputs and inputs."""
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "entry_dsp_1"
    entry.title = "Triad AMS 8"
    entry.data = {
        "host": "192.168.1.202",
        "port": 52000,
        "model": "AMS8",
        "input_count": 8,
        "output_count": 8,
    }
    entry.options = {
        "active_outputs": [1, 4],
        "active_inputs": [1, 2],
        "input_links": {},
    }
    return entry


def _make_hass_with_registry() -> tuple[MagicMock, MagicMock]:
    """Create a mock HomeAssistant and mock entity registry."""
    hass = MagicMock(spec=HomeAssistant)
    hass.states = MagicMock()
    hass.states.get = MagicMock(return_value=None)
    registry = MagicMock()
    registry.async_get_entity_id = MagicMock(return_value=None)
    registry.entities = {}
    return hass, registry


def _make_dsp_coordinator() -> tuple[TriadCoordinator, MagicMock]:
    """Create a TriadCoordinator backed by a MagicMock TriadConnection."""
    conn = MagicMock(spec=TriadConnection)
    conn.connect = create_async_mock_method()
    conn.disconnect = create_async_mock_method()
    conn.close_nowait = MagicMock()
    conn.set_output_band_gain = create_async_mock_method()
    conn.set_output_bass = create_async_mock_method()
    conn.set_output_treble = create_async_mock_method()
    conn.set_output_balance = create_async_mock_method()
    conn.set_output_loudness = create_async_mock_method()
    conn.set_output_stereo_mode = create_async_mock_method()
    conn.set_output_max_volume = create_async_mock_method()
    conn.set_input_gain = create_async_mock_method()
    coord = TriadCoordinator(
        TriadCoordinatorConfig(
            host="127.0.0.1",
            port=52000,
            input_count=8,
            min_send_interval=0.0,
            poll_interval=60.0,
        ),
        connection=conn,
    )
    return coord, conn


def _make_mock_platform_entry() -> tuple[MagicMock, MagicMock]:
    """Create a mock config entry with a MagicMock TriadCoordinator attached."""
    entry = _make_entry()
    coord = MagicMock(spec=TriadCoordinator)
    coord.is_available = True
    coord.get_dsp_value = MagicMock(
        side_effect=lambda key: "63 Hz" if key == ("out", 1, "band_1_freq") else None
    )
    coord.set_output_band_gain = create_async_mock_method()
    coord.set_output_stereo_mode = create_async_mock_method()
    coord.set_output_loudness = create_async_mock_method()
    coord.reset_output_eq = create_async_mock_method()
    entry.runtime_data = coord
    return entry, coord


def _make_raw_conn(read_mock: MagicMock) -> TriadConnection:
    """Create a TriadConnection with mocked low-level I/O for _send_command tests."""
    conn = TriadConnection("127.0.0.1", 52000)
    conn._ensure_connection_for_send = create_async_mock_method()
    conn._flush_stale_buffer = create_async_mock_method()
    conn._write_command_bytes = create_async_mock_method()
    conn._read_response_bytes = read_mock
    conn._writer = MagicMock()
    conn._reader = MagicMock()
    conn.close_nowait = MagicMock()
    conn._clean_exchanges = 5
    conn._padding_seen = False
    return conn


class TestTriadConnectionDsp:
    """Test TriadConnection FF 55 DSP encoding, parsing, and commands."""

    def test_encode_db_offset(self) -> None:
        """Verify +/-12 dB encoding in 0.5 dB steps to 0x00..0x30."""
        assert TriadConnection._encode_db_offset(-12.0) == 0x00
        assert TriadConnection._encode_db_offset(0.0) == 0x18
        assert TriadConnection._encode_db_offset(12.0) == 0x30
        assert TriadConnection._encode_db_offset(2.5) == 0x1D
        assert TriadConnection._encode_db_offset(-99.0) == 0x00
        assert TriadConnection._encode_db_offset(99.0) == 0x30

    @pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
    def test_encode_db_offset_rejects_non_finite(self, bad: float) -> None:
        """Verify NaN and infinite values are rejected instead of clamped."""
        with pytest.raises(ValueError, match="finite"):
            TriadConnection._encode_db_offset(bad)

    def test_parse_trailing_float_rejects_hex(self) -> None:
        """Verify decimal parsing after ':' and rejection of synthetic hex replies."""
        parse = TriadConnection._parse_trailing_float
        assert parse("Get Out[1] Bass : -2.5") == -2.5
        assert parse("Get Out[1] Gain : +5.0") == 5.0
        # Synthetic hex reply form (should return None rather than 0.0 -> 100%).
        assert parse("Get Out[1] Max Volume : 0x50") is None
        assert parse("No colon here 12.0") is None
        assert parse("Get Out[1] Bass : invalid") is None

    def test_parse_band_freq_validates_hz_khz(self) -> None:
        """Verify band frequency parser accepts only valid Hz/kHz patterns."""
        parse = TriadConnection._parse_band_freq
        assert parse("Get Out[1] Band 1 Freq : 50 Hz") == "50 Hz"
        assert parse("Get Out[1] Band 4 Freq : 3.15 kHz") == "3.15 kHz"
        assert parse("Get Out[1] Band 5 Freq : 12.5 khz") == "12.5 kHz"
        assert parse("Get Out[1] Band 1 Freq : unexpected text") is None
        assert parse("No colon 50 Hz") is None

    def test_parse_balance_captured_and_synthetic(self) -> None:
        """Verify Balance parsing on AMS-8 captures and a synthetic half-dB case."""
        # Captured from an AMS-8 on V1.05.74:
        assert TriadConnection._parse_balance("Get Out[1] Balance : Bal Center") == 0.0
        assert TriadConnection._parse_balance("Get Out[8] Balance : Bal R 1") == 1.0
        assert TriadConnection._parse_balance("Get Out[8] Balance : Bal L 1") == -1.0
        # Synthetic half-dB offset:
        assert TriadConnection._parse_balance("Get Out[1] Balance : Bal R 1.5") == 1.5

    @pytest.mark.asyncio
    async def test_dsp_read_parsing_and_anchored_expect_patterns(self) -> None:
        """Verify DSP read parsers and expect patterns with injected AMS-8 replies."""
        conn = TriadConnection("127.0.0.1", 52000)

        # Replies below were captured from an AMS-8 running V1.05.74
        # (injected here by mocking _send_command).
        conn._send_command = create_async_mock_method(
            return_value="Get Out[1] Band 1 Freq : 50 Hz"
        )
        assert await conn.get_output_band_freq(1, 1) == "50 Hz"
        assert conn._send_command.call_args[0][0] == bytearray.fromhex("FF55040320F500")
        assert conn._send_command.call_args[1]["soft_fail"] is True
        assert "Out\\[1\\]" in conn._send_command.call_args[1]["expect"]
        assert "Band\\s+1\\s+Freq" in conn._send_command.call_args[1]["expect"]

        conn._send_command = create_async_mock_method(
            return_value="Get Out[1] Band 3 Gain : -1"
        )
        assert await conn.get_output_band_gain(1, 3) == -1.0
        assert conn._send_command.call_args[0][0] == bytearray.fromhex("FF55040327F500")

        conn._send_command = create_async_mock_method(
            return_value="Get Out[1] Bass : 0"
        )
        assert await conn.get_output_bass(1) == 0.0

        conn._send_command = create_async_mock_method(
            return_value="Get Out[1] Treble : 0"
        )
        assert await conn.get_output_treble(1) == 0.0

        conn._send_command = create_async_mock_method(
            return_value="Get Out[1] Balance : Bal Center"
        )
        assert await conn.get_output_balance(1) == 0.0

        conn._send_command = create_async_mock_method(
            return_value="Get Out[1] Loudness status : Off"
        )
        assert await conn.get_output_loudness(1) is False

        conn._send_command = create_async_mock_method(
            return_value="Get Out[1] Stereo Mono status : stereo"
        )
        assert await conn.get_output_stereo_mode(1) == "stereo"

        conn._send_command = create_async_mock_method(
            return_value="Get Out[1] Max Volume : -21.2"
        )
        assert await conn.get_output_max_volume(1) == step_for_db(-21.2)

        # Synthetic hex reply: must return None so the entity reports unknown.
        conn._send_command = create_async_mock_method(
            return_value="Get Out[1] Max Volume : 0x50"
        )
        assert await conn.get_output_max_volume(1) is None

        conn._send_command = create_async_mock_method(
            return_value="Get In[1] input gain : 0"
        )
        assert await conn.get_input_gain(1) == 0.0
        assert conn._send_command.call_args[0][0] == bytearray.fromhex("FF55040204F500")

    @pytest.mark.asyncio
    async def test_dsp_write_wire_commands(self) -> None:
        """Verify DSP write commands send the expected FF 55 wire bytes."""
        conn = TriadConnection("127.0.0.1", 52000)

        conn._send_command = create_async_mock_method(
            return_value="Set Out[8] Band 1 Gain to -5.5"
        )
        await conn.set_output_band_gain(8, 1, -5.5)
        assert conn._send_command.call_args[0][0] == bytearray.fromhex("FF55040325070D")

        conn._send_command = create_async_mock_method(
            return_value="Set Out[8] Bass to -1"
        )
        await conn.set_output_bass(8, -1.0)
        assert conn._send_command.call_args[0][0] == bytearray.fromhex("FF5504032F0716")

        conn._send_command = create_async_mock_method(return_value="Set Loudness")
        await conn.set_output_loudness(1, on=False)
        assert conn._send_command.call_args[0][0] == bytearray.fromhex("FF5503031B00")

        conn._send_command = create_async_mock_method(return_value="Set Stereo")
        await conn.set_output_stereo_mode(1, "mono")
        assert conn._send_command.call_args[0][0] == bytearray.fromhex("FF5503031100")

        conn._send_command = create_async_mock_method(return_value="Set Max Volume")
        await conn.set_output_max_volume(1, 80)
        assert conn._send_command.call_args[0][0] == bytearray.fromhex("FF5504031F0050")

        with pytest.raises(ValueError, match="finite"):
            await conn.set_output_max_volume(1, math.nan)

        conn._send_command = create_async_mock_method(return_value="Set input gain")
        await conn.set_input_gain(2, 1.5)
        assert conn._send_command.call_args[0][0] == bytearray.fromhex("FF55040204011B")

    @pytest.mark.asyncio
    async def test_soft_fail_resyncs_without_closing_on_wrong_channel_or_param(
        self,
    ) -> None:
        """Verify stale/mismatched DSP reply resets flush state without reconnect."""
        # Stale reply for another parameter on the same output:
        conn = _make_raw_conn(
            create_async_mock_method(return_value=b"Get Out[1] Max Volume : -21.2\x00")
        )
        with pytest.raises(TransientDeviceError):
            await conn.get_output_bass(1)
        conn.close_nowait.assert_not_called()
        assert conn._padding_seen is True
        assert conn._clean_exchanges == 0

        # Stale reply for another output channel:
        conn2 = _make_raw_conn(
            create_async_mock_method(return_value=b"Get Out[2] Bass : 3\x00")
        )
        with pytest.raises(TransientDeviceError):
            await conn2.get_output_bass(1)
        conn2.close_nowait.assert_not_called()
        assert conn2._padding_seen is True
        assert conn2._clean_exchanges == 0

    @pytest.mark.asyncio
    async def test_soft_fail_timeout_does_not_drop_connection(self) -> None:
        """Verify timeout on a soft DSP read raises SoftReadTimeoutError cleanly."""
        conn = _make_raw_conn(create_async_mock_method(side_effect=TimeoutError()))
        with pytest.raises(SoftReadTimeoutError):
            await conn.get_output_bass(1)
        conn.close_nowait.assert_not_called()
        assert conn._padding_seen is True
        assert conn._clean_exchanges == 0

    @pytest.mark.asyncio
    async def test_soft_fail_skips_unsolicited_audiosense(self) -> None:
        """Verify soft_fail still skips one unsolicited AudioSense frame."""
        replies = iter([b"AudioSense:Input[1] : 1\x00", b"Get Out[1] Bass : -2.5\x00"])
        conn = _make_raw_conn(
            create_async_mock_method(side_effect=lambda _r, **_kw: next(replies))
        )
        assert await conn.get_output_bass(1) == -2.5
        conn.close_nowait.assert_not_called()


class TestTriadCoordinatorDsp:
    """Test TriadCoordinator DSP writes, reset, per-key notify, and fail-soft sync."""

    @pytest.mark.asyncio
    async def test_dsp_writes_notify_only_affected_key(self) -> None:
        """Verify DSP writes notify only listeners subscribed to the modified key."""
        coord, _conn = _make_dsp_coordinator()
        await coord.start()
        try:
            band1_hits = 0
            bass_hits = 0

            def _on_band1() -> None:
                nonlocal band1_hits
                band1_hits += 1

            def _on_bass() -> None:
                nonlocal bass_hits
                bass_hits += 1

            unsub1 = coord.add_dsp_listener(("out", 4, "band_1_gain"), _on_band1)
            unsub2 = coord.add_dsp_listener(("out", 4, "bass"), _on_bass)

            await coord.set_output_band_gain(4, 1, 5.0)
            assert band1_hits == 1
            assert bass_hits == 0

            await coord.set_output_bass(4, 1.5)
            assert band1_hits == 1
            assert bass_hits == 1

            await coord.reset_output_eq(4)
            assert band1_hits == 2
            assert bass_hits == 2
            for band in range(1, 6):
                assert coord.get_dsp_value(("out", 4, f"band_{band}_gain")) == 0.0
            assert coord.get_dsp_value(("out", 4, "bass")) == 0.0
            assert coord.get_dsp_value(("out", 4, "treble")) == 0.0
            assert coord.get_dsp_value(("out", 4, "balance")) == 0.0
            unsub1()
            unsub2()
        finally:
            await coord.stop()

    @pytest.mark.asyncio
    async def test_dsp_writes_update_cache_values(self) -> None:
        """Verify tone, loudness, mode, max volume, and input gain update cache."""
        coord, _conn = _make_dsp_coordinator()
        await coord.start()
        try:
            await coord.set_output_treble(4, -1.0)
            await coord.set_output_balance(4, 0.5)
            await coord.set_output_loudness(4, on=True)
            await coord.set_output_stereo_mode(4, "Mono")
            await coord.set_output_max_volume(4, 85)
            await coord.set_input_gain(1, -2.0)

            assert coord.get_dsp_value(("out", 4, "treble")) == -1.0
            assert coord.get_dsp_value(("out", 4, "balance")) == 0.5
            assert coord.get_dsp_value(("out", 4, "loudness")) is True
            assert coord.get_dsp_value(("out", 4, "mode")) == "mono"
            assert coord.get_dsp_value(("out", 4, "max_volume")) == 85
            assert coord.get_dsp_value(("in", 1, "gain")) == -2.0
        finally:
            await coord.stop()

    @pytest.mark.asyncio
    async def test_startup_sync_reads_only_enabled_keys_and_fetches_on_enable(
        self,
    ) -> None:
        """Verify startup sync skips disabled keys and reads when enabled later."""
        coord, conn = _make_dsp_coordinator()
        conn.get_output_bass = create_async_mock_method(return_value=1.5)
        conn.get_output_band_freq = create_async_mock_method(return_value="50 Hz")
        conn.get_output_band_gain = create_async_mock_method(return_value=3.0)
        conn.get_input_gain = create_async_mock_method(return_value=-2.0)
        await coord.start()
        try:
            # Only output 1 Bass is enabled at startup.
            coord.add_dsp_listener(("out", 1, "bass"), MagicMock())
            with patch(
                "custom_components.triad_ams.coordinator.DSP_STARTUP_SYNC_DELAY", 0.0
            ):
                await coord._sync_dsp_background([1, 2], [1, 2])

            conn.get_output_bass.assert_called_once_with(1)
            conn.get_output_band_freq.assert_not_called()
            conn.get_output_band_gain.assert_not_called()
            conn.get_input_gain.assert_not_called()
            assert coord.get_dsp_value(("out", 1, "bass")) == 1.5

            # Later, user enables output 1 Band 1 EQ -> on-demand read runs.
            coord.add_dsp_listener(("out", 1, "band_1_freq"), MagicMock())
            coord.add_dsp_listener(("out", 1, "band_1_gain"), MagicMock())
            coord.request_dsp_read(
                (("out", 1, "band_1_freq"), ("out", 1, "band_1_gain"))
            )
            assert coord._dsp_sync_task is not None
            await coord._dsp_sync_task
            assert coord.get_dsp_value(("out", 1, "band_1_freq")) == "50 Hz"
            assert coord.get_dsp_value(("out", 1, "band_1_gain")) == 3.0
        finally:
            await coord.stop()

    @pytest.mark.asyncio
    async def test_startup_sync_stops_on_first_oserror_or_soft_timeout(self) -> None:
        """Verify sync stops immediately on first OSError or SoftReadTimeoutError."""
        coord, conn = _make_dsp_coordinator()
        conn.get_output_bass = create_async_mock_method(
            side_effect=SoftReadTimeoutError("Timed out")
        )
        conn.get_output_treble = create_async_mock_method(return_value=0.0)
        await coord.start()
        try:
            coord.add_dsp_listener(("out", 1, "bass"), MagicMock())
            coord.add_dsp_listener(("out", 1, "treble"), MagicMock())
            with patch(
                "custom_components.triad_ams.coordinator.DSP_STARTUP_SYNC_DELAY", 0.0
            ):
                await coord._sync_dsp_background([1, 2], [1])

            assert coord.is_available is True
            conn.close_nowait.assert_not_called()
            assert conn.get_output_bass.call_count == 1
            conn.get_output_treble.assert_not_called()
        finally:
            await coord.stop()

    @pytest.mark.asyncio
    async def test_startup_sync_skips_transient_error_without_dropping(self) -> None:
        """Verify TransientDeviceError skips one value while sync continues."""
        coord, conn = _make_dsp_coordinator()
        conn.get_output_bass = create_async_mock_method(
            side_effect=TransientDeviceError("Mismatch")
        )
        conn.get_output_treble = create_async_mock_method(return_value=1.0)
        conn.get_input_gain = create_async_mock_method(return_value=-3.0)
        await coord.start()
        try:
            coord.add_dsp_listener(("out", 1, "bass"), MagicMock())
            coord.add_dsp_listener(("out", 1, "treble"), MagicMock())
            coord.add_dsp_listener(("in", 1, "gain"), MagicMock())
            with patch(
                "custom_components.triad_ams.coordinator.DSP_STARTUP_SYNC_DELAY", 0.0
            ):
                await coord._sync_dsp_background([1], [1])

            assert coord.is_available is True
            conn.close_nowait.assert_not_called()
            assert coord.get_dsp_value(("out", 1, "bass")) is None
            assert coord.get_dsp_value(("out", 1, "treble")) == 1.0
            assert coord.get_dsp_value(("in", 1, "gain")) == -3.0
        finally:
            await coord.stop()

    @pytest.mark.asyncio
    async def test_schedule_dsp_sync_skips_when_unavailable_and_uses_entry_bg_task(
        self,
    ) -> None:
        """Verify sync does not start while unavailable and uses HA background task."""
        coord, _conn = _make_dsp_coordinator()
        coord._available = False
        coord.schedule_dsp_sync([1], [1])
        assert coord._dsp_sync_task is None

        coord._available = True
        entry = _make_entry()
        hass = MagicMock(spec=HomeAssistant)
        created_tasks: list[asyncio.Task[None]] = []

        def _create_bg(
            _hass: HomeAssistant, coro: Coroutine[Any, Any, None], name: str
        ) -> asyncio.Task[None]:
            task = asyncio.create_task(coro, name=name)
            created_tasks.append(task)
            return task

        entry.async_create_background_task = MagicMock(side_effect=_create_bg)
        await coord.start()
        coord.schedule_dsp_sync([1], [1], hass=hass, entry=entry)
        entry.async_create_background_task.assert_called_once()
        assert len(created_tasks) == 1
        await asyncio.sleep(0)
        await coord.stop()
        assert coord._dsp_sync_task is None


class TestTriadDspPlatforms:
    """Test number, select, switch, and button DSP entity platforms."""

    def test_module_level_parallel_updates(self) -> None:
        """Verify PARALLEL_UPDATES is defined at module level on all DSP platforms."""
        assert number.PARALLEL_UPDATES == 1
        assert select.PARALLEL_UPDATES == 1
        assert switch.PARALLEL_UPDATES == 1
        assert button.PARALLEL_UPDATES == 1

    @pytest.mark.asyncio
    async def test_number_platform_defaults_translations_and_nan_guard(self) -> None:
        """Verify number entities use CONFIG, defaults, translations, and NaN guard."""
        entry, coord = _make_mock_platform_entry()
        hass, registry = _make_hass_with_registry()

        with patch(
            "custom_components.triad_ams.dsp_common.er.async_get",
            return_value=registry,
        ):
            added_numbers: list[object] = []
            await number.async_setup_entry(
                hass, entry, lambda ents, **_kw: added_numbers.extend(ents)
            )
            assert len(added_numbers) == 20

            band1 = added_numbers[0]
            assert isinstance(band1, number.TriadEqBandNumber)
            assert band1.entity_category == EntityCategory.CONFIG
            assert band1.entity_registry_enabled_default is False
            assert band1.translation_key == "eq_band"
            assert band1.translation_placeholders == {
                "output": "Output 1",
                "band": "1",
                "freq": "63 Hz",
            }
            assert band1.extra_state_attributes == {"output_channel": 1}
            band1.async_write_ha_state = MagicMock()
            with pytest.raises(ValueError, match="finite"):
                await band1.async_set_native_value(math.nan)
            coord.set_output_band_gain.assert_not_called()
            await band1.async_set_native_value(3.5)
            coord.set_output_band_gain.assert_called_once_with(1, 1, 3.5)

            bass = added_numbers[5]
            assert isinstance(bass, number.TriadToneNumber)
            assert bass.entity_category == EntityCategory.CONFIG
            assert bass.entity_registry_enabled_default is True
            assert bass.translation_key == "bass"

            max_vol = added_numbers[8]
            assert isinstance(max_vol, number.TriadMaxVolumeNumber)
            assert max_vol.entity_category == EntityCategory.CONFIG
            assert max_vol.entity_registry_enabled_default is False
            assert max_vol.translation_key == "max_volume"
            assert max_vol.native_value is None

            input_gain = added_numbers[-1]
            assert isinstance(input_gain, number.TriadInputGainNumber)
            assert input_gain.entity_category == EntityCategory.CONFIG
            assert input_gain.entity_registry_enabled_default is False
            assert input_gain.translation_key == "input_gain"
            assert input_gain.extra_state_attributes == {"input_channel": 2}

    @pytest.mark.asyncio
    async def test_select_switch_button_defaults_and_actions(self) -> None:
        """Verify select, switch, and button defaults, translations, and actions."""
        entry, coord = _make_mock_platform_entry()
        hass, registry = _make_hass_with_registry()

        with patch(
            "custom_components.triad_ams.dsp_common.er.async_get",
            return_value=registry,
        ):
            added_selects: list[select.TriadOutputModeSelect] = []
            await select.async_setup_entry(
                hass, entry, lambda ents, **_kw: added_selects.extend(ents)
            )
            assert len(added_selects) == 2
            assert added_selects[0].entity_category == EntityCategory.CONFIG
            assert added_selects[0].entity_registry_enabled_default is False
            assert added_selects[0].translation_key == "output_mode"
            assert added_selects[0].extra_state_attributes == {"output_channel": 1}
            added_selects[0].async_write_ha_state = MagicMock()
            await added_selects[0].async_select_option("mono")
            coord.set_output_stereo_mode.assert_called_once_with(1, "mono")

            added_switches: list[switch.TriadLoudnessSwitch] = []
            await switch.async_setup_entry(
                hass, entry, lambda ents, **_kw: added_switches.extend(ents)
            )
            assert len(added_switches) == 2
            assert added_switches[0].entity_category == EntityCategory.CONFIG
            assert added_switches[0].entity_registry_enabled_default is True
            assert added_switches[0].translation_key == "loudness"
            assert added_switches[0].extra_state_attributes == {"output_channel": 1}
            added_switches[0].async_write_ha_state = MagicMock()
            await added_switches[0].async_turn_on()
            coord.set_output_loudness.assert_called_once_with(1, on=True)

            added_buttons: list[button.TriadResetEqButton] = []
            await button.async_setup_entry(
                hass, entry, lambda ents, **_kw: added_buttons.extend(ents)
            )
            assert len(added_buttons) == 2
            assert added_buttons[0].entity_category == EntityCategory.CONFIG
            assert added_buttons[0].entity_registry_enabled_default is False
            assert added_buttons[0].translation_key == "reset_eq"
            assert added_buttons[0].extra_state_attributes == {"output_channel": 1}
            await added_buttons[0].async_press()
            coord.reset_output_eq.assert_called_once_with(1)

    def test_cleanup_platform_entities_removes_only_stale(self) -> None:
        """Verify stale DSP entities are removed while active ones remain."""
        entry = _make_entry()
        hass, registry = _make_hass_with_registry()

        keep = MagicMock(
            platform="triad_ams",
            domain="switch",
            config_entry_id=entry.entry_id,
            unique_id=f"{entry.entry_id}_output_1_loudness",
            entity_id="switch.output_1_loudness",
        )
        stale = MagicMock(
            platform="triad_ams",
            domain="switch",
            config_entry_id=entry.entry_id,
            unique_id=f"{entry.entry_id}_output_8_loudness",
            entity_id="switch.output_8_loudness",
        )
        other_domain = MagicMock(
            platform="triad_ams",
            domain="number",
            config_entry_id=entry.entry_id,
            unique_id=f"{entry.entry_id}_output_8_bass",
            entity_id="number.output_8_bass",
        )
        registry.entities = {
            keep.entity_id: keep,
            stale.entity_id: stale,
            other_domain.entity_id: other_domain,
        }

        with patch(
            "custom_components.triad_ams.dsp_common.er.async_get",
            return_value=registry,
        ):
            cleanup_platform_entities(hass, entry, "switch", {keep.unique_id})

        registry.async_remove.assert_called_once_with("switch.output_8_loudness")

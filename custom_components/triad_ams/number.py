"""Number platform for Triad AMS DSP controls (EQ, tone, max volume, input gains)."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.core import callback
from homeassistant.helpers.entity import EntityCategory

from .const import (
    DSP_DB_MAX,
    DSP_DB_MIN,
    DSP_DB_STEP,
    DSP_MAX_VOLUME_MIN,
    EQ_BAND_COUNT,
    VOLUME_STEPS,
)
from .dsp_common import (
    DEFAULT_BAND_FREQS,
    ChannelTarget,
    cleanup_platform_entities,
    device_info_for,
    input_label_for,
    output_label_for,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from .coordinator import TriadCoordinator

PARALLEL_UPDATES = 1

_TONE_KEYS: tuple[str, ...] = ("bass", "treble", "balance")


def _validate_finite_float(value: float) -> float:
    """Return value as a finite float or raise ValueError."""
    num = float(value)
    if not math.isfinite(num):
        msg = f"Expected a finite numeric value, got {value!r}"
        raise ValueError(msg)
    return num


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Triad AMS DSP number entities from a config entry."""
    coordinator: TriadCoordinator = entry.runtime_data
    active_outputs: list[int] = sorted(entry.options.get("active_outputs", []))
    active_inputs: list[int] = sorted(entry.options.get("active_inputs", []))

    entities: list[RestoreNumber] = []
    allowed: set[str] = set()

    for ch in active_outputs:
        target = ChannelTarget(ch, output_label_for(hass, entry, ch))
        for band in range(1, EQ_BAND_COUNT + 1):
            ent = TriadEqBandNumber(coordinator, entry, target, band)
            entities.append(ent)
            if ent.unique_id is not None:
                allowed.add(ent.unique_id)

        for key in _TONE_KEYS:
            ent_tone = TriadToneNumber(coordinator, entry, target, key)
            entities.append(ent_tone)
            if ent_tone.unique_id is not None:
                allowed.add(ent_tone.unique_id)

        ent_max = TriadMaxVolumeNumber(coordinator, entry, target)
        entities.append(ent_max)
        if ent_max.unique_id is not None:
            allowed.add(ent_max.unique_id)

    for inp in active_inputs:
        in_target = ChannelTarget(inp, input_label_for(hass, entry, inp))
        ent_in = TriadInputGainNumber(coordinator, entry, in_target)
        entities.append(ent_in)
        if ent_in.unique_id is not None:
            allowed.add(ent_in.unique_id)

    async_add_entities(entities, update_before_add=False)
    cleanup_platform_entities(hass, entry, "number", allowed)


class _TriadDspNumberBase(RestoreNumber):
    """Shared non-polling base for Triad AMS DSP number entities."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_mode = NumberMode.SLIDER
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: TriadCoordinator,
        entry: ConfigEntry,
        dsp_key: tuple[Any, ...],
        default_value: float | None = None,
    ) -> None:
        """Initialize the shared Triad DSP number base."""
        self._coordinator = coordinator
        self._attr_device_info = device_info_for(entry)
        self._dsp_key = dsp_key
        self._extra_dsp_keys: tuple[tuple[Any, ...], ...] = ()
        self._attr_native_value: float | None = default_value
        self._unsub_dsp: list[Callable[[], None]] = []
        self._unsub_avail: Callable[[], None] | None = None
        self._avail_cb: Callable[..., None] | None = None
        self._attr_available = coordinator.is_available

    async def async_added_to_hass(self) -> None:
        """Restore last value and subscribe to coordinator DSP updates."""
        await super().async_added_to_hass()
        live = self._coordinator.get_dsp_value(self._dsp_key)
        if live is not None:
            self._attr_native_value = float(live)
        else:
            last = await self.async_get_last_number_data()
            if last and last.native_value is not None:
                self._attr_native_value = float(last.native_value)
        keys = (self._dsp_key, *self._extra_dsp_keys)
        for key in keys:
            self._unsub_dsp.append(
                self._coordinator.add_dsp_listener(key, self._handle_dsp_update)
            )
        self._coordinator.request_dsp_read(keys)
        self._avail_cb = self._handle_avail_update
        self._unsub_avail = self._coordinator.add_availability_listener(self._avail_cb)

    async def async_will_remove_from_hass(self) -> None:
        """Unsubscribe coordinator listeners."""
        for unsub in self._unsub_dsp:
            unsub()
        self._unsub_dsp.clear()
        if self._unsub_avail:
            self._unsub_avail()
            self._unsub_avail = None

    @callback
    def _handle_dsp_update(self) -> None:
        """Refresh entity state from the coordinator DSP cache."""
        live = self._coordinator.get_dsp_value(self._dsp_key)
        if live is not None:
            self._attr_native_value = float(live)
        self.async_write_ha_state()

    @callback
    def _handle_avail_update(self, *, is_available: bool) -> None:
        """Update availability when coordinator connection state changes."""
        self._attr_available = is_available
        self.async_write_ha_state()


class TriadEqBandNumber(_TriadDspNumberBase):
    """Per-output 5-band EQ gain slider (-12..+12 dB, 0.5 dB step)."""

    _attr_translation_key = "eq_band"
    _attr_entity_registry_enabled_default = False
    _attr_native_min_value = DSP_DB_MIN
    _attr_native_max_value = DSP_DB_MAX
    _attr_native_step = DSP_DB_STEP
    _attr_native_unit_of_measurement = "dB"

    def __init__(
        self,
        coordinator: TriadCoordinator,
        entry: ConfigEntry,
        target: ChannelTarget,
        band: int,
    ) -> None:
        """Initialize an EQ band gain number entity."""
        super().__init__(
            coordinator,
            entry,
            ("out", target.number, f"band_{band}_gain"),
        )
        self._output = target.number
        self._output_label = target.label
        self._band = band
        self._freq_key = ("out", target.number, f"band_{band}_freq")
        self._extra_dsp_keys = (self._freq_key,)
        self._attr_unique_id = f"{entry.entry_id}_output_{target.number}_eq_band_{band}"
        self._attr_extra_state_attributes = {"output_channel": target.number}

    @property
    def translation_placeholders(self) -> dict[str, str]:
        """Return dynamic placeholders including the live center frequency."""
        freq = (
            self._coordinator.get_dsp_value(self._freq_key)
            or DEFAULT_BAND_FREQS[self._band - 1]
        )
        return {
            "output": self._output_label,
            "band": str(self._band),
            "freq": str(freq),
        }

    async def async_set_native_value(self, value: float) -> None:
        """Write band gain to the Triad AMS."""
        num = _validate_finite_float(value)
        await self._coordinator.set_output_band_gain(self._output, self._band, num)
        self._attr_native_value = num
        self.async_write_ha_state()


class TriadToneNumber(_TriadDspNumberBase):
    """Per-output Bass, Treble, or Balance slider (-12..+12 dB, 0.5 dB step)."""

    _attr_native_min_value = DSP_DB_MIN
    _attr_native_max_value = DSP_DB_MAX
    _attr_native_step = DSP_DB_STEP
    _attr_native_unit_of_measurement = "dB"

    def __init__(
        self,
        coordinator: TriadCoordinator,
        entry: ConfigEntry,
        target: ChannelTarget,
        param_key: str,
    ) -> None:
        """Initialize a Bass, Treble, or Balance number entity."""
        super().__init__(coordinator, entry, ("out", target.number, param_key))
        self._output = target.number
        self._param_key = param_key
        self._attr_translation_key = param_key
        self._attr_translation_placeholders = {"output": target.label}
        self._attr_unique_id = f"{entry.entry_id}_output_{target.number}_{param_key}"
        self._attr_extra_state_attributes = {"output_channel": target.number}

    async def async_set_native_value(self, value: float) -> None:
        """Write tone or balance value to the Triad AMS."""
        num = _validate_finite_float(value)
        if self._param_key == "bass":
            await self._coordinator.set_output_bass(self._output, num)
        elif self._param_key == "treble":
            await self._coordinator.set_output_treble(self._output, num)
        else:
            await self._coordinator.set_output_balance(self._output, num)
        self._attr_native_value = num
        self.async_write_ha_state()


class TriadMaxVolumeNumber(_TriadDspNumberBase):
    """Per-output hardware Max Volume cap (1..100%, opcode 0x1F)."""

    _attr_translation_key = "max_volume"
    _attr_entity_registry_enabled_default = False
    _attr_native_min_value = float(DSP_MAX_VOLUME_MIN)
    _attr_native_max_value = float(VOLUME_STEPS)
    _attr_native_step = 1.0
    _attr_native_unit_of_measurement = "%"

    def __init__(
        self,
        coordinator: TriadCoordinator,
        entry: ConfigEntry,
        target: ChannelTarget,
    ) -> None:
        """Initialize a per-output hardware Max Volume number entity."""
        super().__init__(
            coordinator,
            entry,
            ("out", target.number, "max_volume"),
        )
        self._output = target.number
        self._attr_translation_placeholders = {"output": target.label}
        self._attr_unique_id = f"{entry.entry_id}_output_{target.number}_max_volume"
        self._attr_extra_state_attributes = {"output_channel": target.number}

    async def async_set_native_value(self, value: float) -> None:
        """Write hardware max volume to the Triad AMS."""
        num = _validate_finite_float(value)
        pct = max(DSP_MAX_VOLUME_MIN, min(VOLUME_STEPS, round(num)))
        await self._coordinator.set_output_max_volume(self._output, pct)
        self._attr_native_value = float(pct)
        self.async_write_ha_state()


class TriadInputGainNumber(_TriadDspNumberBase):
    """Per-input gain trim slider (-12..+12 dB, 0.5 dB step, opcode 0x02 0x04)."""

    _attr_translation_key = "input_gain"
    _attr_entity_registry_enabled_default = False
    _attr_native_min_value = DSP_DB_MIN
    _attr_native_max_value = DSP_DB_MAX
    _attr_native_step = DSP_DB_STEP
    _attr_native_unit_of_measurement = "dB"

    def __init__(
        self,
        coordinator: TriadCoordinator,
        entry: ConfigEntry,
        target: ChannelTarget,
    ) -> None:
        """Initialize a per-input gain trim number entity."""
        super().__init__(coordinator, entry, ("in", target.number, "gain"))
        self._input = target.number
        input_placeholder = (
            target.label
            if target.label == f"Input {target.number}"
            else f"{target.label} Input"
        )
        self._attr_translation_placeholders = {"input": input_placeholder}
        self._attr_unique_id = f"{entry.entry_id}_input_{target.number}_gain"
        self._attr_extra_state_attributes = {"input_channel": target.number}

    async def async_set_native_value(self, value: float) -> None:
        """Write input gain trim to the Triad AMS."""
        num = _validate_finite_float(value)
        await self._coordinator.set_input_gain(self._input, num)
        self._attr_native_value = num
        self.async_write_ha_state()

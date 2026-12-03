"""Shared helpers for Triad AMS DSP entities (number, select, switch, button)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.helpers import entity_registry as er

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

DEFAULT_BAND_FREQS: tuple[str, ...] = (
    "50 Hz",
    "200 Hz",
    "800 Hz",
    "3.15 kHz",
    "12.5 kHz",
)


@dataclass(frozen=True)
class ChannelTarget:
    """1-based channel number and resolved friendly label for a DSP entity."""

    number: int
    label: str


def device_info_for(entry: ConfigEntry) -> dict[str, Any]:
    """Return the shared Triad Matrix device_info matching media_player.py."""
    return {
        "identifiers": {(DOMAIN, entry.entry_id)},
        "name": entry.title,
        "manufacturer": "Triad",
        "model": "Audio Matrix",
    }


def output_label_for(hass: HomeAssistant, entry: ConfigEntry, output_num: int) -> str:
    """Resolve the user's friendly name for an output's media_player entity."""
    reg = er.async_get(hass)
    uid = f"{entry.entry_id}_output_{output_num}"
    entity_id = reg.async_get_entity_id("media_player", DOMAIN, uid)
    if entity_id:
        reg_entry = reg.async_get(entity_id)
        if reg_entry:
            label = reg_entry.name or reg_entry.original_name
            if label:
                return label
    return f"Output {output_num}"


def input_label_for(hass: HomeAssistant, entry: ConfigEntry, input_num: int) -> str:
    """Resolve the friendly name for a linked input, else 'Input <n>'."""
    input_links = entry.options.get("input_links", {})
    linked_id = input_links.get(str(input_num))
    if linked_id:
        state = hass.states.get(linked_id)
        if state and state.name:
            return state.name
    return f"Input {input_num}"


def cleanup_platform_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    platform_domain: str,
    allowed_uids: set[str],
) -> None:
    """Remove stale entities belonging to this platform/entry when channels change."""
    reg = er.async_get(hass)
    for ent in list(reg.entities.values()):
        if (
            ent.platform == DOMAIN
            and ent.domain == platform_domain
            and ent.config_entry_id == entry.entry_id
            and ent.unique_id not in allowed_uids
        ):
            reg.async_remove(ent.entity_id)

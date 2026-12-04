"""The Triad AMS integration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import voluptuous as vol
from homeassistant.components.media_player import DOMAIN as MEDIA_PLAYER_DOMAIN
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import service

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.typing import ConfigType

from . import repairs
from .const import DOMAIN
from .coordinator import TriadCoordinator, TriadCoordinatorConfig
from .coordinator import TriadCoordinator as TriadCoordinatorType

PLATFORMS = ["media_player", "number", "select", "switch", "button"]

SERVICE_TURN_ON_WITH_SOURCE = "turn_on_with_source"
SERVICE_SET_PROTOCOL_DEBUG = "set_protocol_debug"
SERVICE_SET_ROUTE = "set_route"
ATTR_INPUT_ENTITY_ID = "input_entity_id"
ATTR_PROTOCOL_DEBUG_ENABLED = "enabled"
ATTR_OUTPUT = "output"
ATTR_INPUT = "input"
# Largest input/output count across all supported models (TS-AMS24).
ABSOLUTE_MAX_CHANNELS = 24
# Target minor version for migration
TARGET_MINOR_VERSION = 4

_LOGGER = logging.getLogger(__name__)


async def async_setup(_hass: HomeAssistant, _config: ConfigType) -> bool:
    """Set up the Triad AMS integration (empty, config entry only)."""
    service.async_register_platform_entity_service(
        _hass,
        DOMAIN,
        SERVICE_TURN_ON_WITH_SOURCE,
        entity_domain=MEDIA_PLAYER_DOMAIN,
        schema={
            vol.Required(ATTR_INPUT_ENTITY_ID): cv.entity_id,
        },
        func="async_turn_on_with_source",
    )

    async def _handle_set_protocol_debug(call: service.ServiceCall) -> None:
        enabled = bool(call.data[ATTR_PROTOCOL_DEBUG_ENABLED])
        entries = _hass.config_entries.async_entries(DOMAIN)
        if not entries:
            _LOGGER.error("Protocol debug toggle: no Triad AMS entries found")
            return
        for entry in entries:
            new_options = {**entry.options, "protocol_debug": enabled}
            _hass.config_entries.async_update_entry(entry, options=new_options)
            coordinator = getattr(entry, "runtime_data", None)
            if isinstance(coordinator, TriadCoordinatorType):
                coordinator.set_protocol_debug(enabled=enabled)
        _LOGGER.info(
            "Protocol debug logging %s for entry %s",
            "enabled" if enabled else "disabled",
            "all",
        )

    _hass.services.async_register(
        DOMAIN,
        SERVICE_SET_PROTOCOL_DEBUG,
        _handle_set_protocol_debug,
        schema=vol.Schema(
            {
                vol.Required(ATTR_PROTOCOL_DEBUG_ENABLED): cv.boolean,
            }
        ),
    )

    async def _handle_set_route(call: service.ServiceCall) -> None:
        output = int(call.data[ATTR_OUTPUT])
        input_channel = int(call.data[ATTR_INPUT])
        entries = _hass.config_entries.async_entries(DOMAIN)
        if not entries:
            msg = "No Triad AMS device is configured"
            raise HomeAssistantError(msg)
        if len(entries) > 1:
            msg = (
                "triad_ams.set_route requires exactly one configured Triad AMS "
                "device; multiple are configured"
            )
            raise HomeAssistantError(msg)
        entry = entries[0]
        output_count = int(entry.data.get("output_count", 0))
        input_count = int(entry.data.get("input_count", 0))
        if not 1 <= output <= output_count:
            msg = (
                f"output {output} is out of range for this device "
                f"(valid range is 1..{output_count})"
            )
            raise HomeAssistantError(msg)
        if not 0 <= input_channel <= input_count:
            msg = (
                f"input {input_channel} is out of range for this device "
                f"(valid range is 0..{input_count}; 0 disconnects the output)"
            )
            raise HomeAssistantError(msg)
        coordinator = getattr(entry, "runtime_data", None)
        if not isinstance(coordinator, TriadCoordinatorType):
            msg = "Triad AMS coordinator is not ready"
            raise HomeAssistantError(msg)
        if input_channel == 0:
            await coordinator.disconnect_output(output)
        else:
            await coordinator.set_output_to_input(output, input_channel)

    _hass.services.async_register(
        DOMAIN,
        SERVICE_SET_ROUTE,
        _handle_set_route,
        schema=vol.Schema(
            {
                vol.Required(ATTR_OUTPUT): vol.All(
                    vol.Coerce(int),
                    vol.Range(min=1, max=ABSOLUTE_MAX_CHANNELS),
                ),
                vol.Required(ATTR_INPUT): vol.All(
                    vol.Coerce(int),
                    vol.Range(min=0, max=ABSOLUTE_MAX_CHANNELS),
                ),
            }
        ),
    )

    return True


# This integration is config-entry only; no YAML configuration
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate old config entries to add model and counts if missing."""
    # Get current minor version, defaulting to 0 if not set
    current_minor_version = getattr(config_entry, "minor_version", 0)

    # Only migrate if minor version is less than target version
    if current_minor_version < TARGET_MINOR_VERSION:
        new_data = {**config_entry.data}

        # Add model and counts if missing
        if "model" not in config_entry.data:
            _LOGGER.info(
                "Migrating config entry %s: adding model AMS8 and input/output counts",
                config_entry.entry_id,
            )
            new_data["model"] = "AMS8"
            new_data["input_count"] = 8
            new_data["output_count"] = 8

        # Update the entry with new data and minor version
        hass.config_entries.async_update_entry(
            config_entry, data=new_data, minor_version=TARGET_MINOR_VERSION
        )

    return True


@callback
def _async_set_device_firmware(
    hass: HomeAssistant, entry: ConfigEntry, version: object
) -> None:
    """Record the amplifier firmware version on the existing device entry."""
    if not isinstance(version, str) or not version:
        return
    device_registry = dr.async_get(hass)
    identifier = (DOMAIN, entry.entry_id)
    for device in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
        if identifier in device.identifiers and device.sw_version != version:
            device_registry.async_update_device(device.id, sw_version=version)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Triad AMS from a config entry."""
    # First-load migration (no entry version bump): populate newly added
    # optional options with defaults so existing installs pick them up on
    # the first load after upgrade. Runs before the update listener is
    # registered, so writing the defaults cannot trigger a reload.
    if "output_max_volumes" not in entry.options:
        _LOGGER.info(
            "Migrating config entry %s: saving default output max volumes",
            entry.entry_id,
        )
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, "output_max_volumes": {}}
        )
    # Get connection info from entry
    host = entry.data["host"]
    port = entry.data["port"]
    input_count = entry.data.get("input_count")
    protocol_debug = entry.options.get("protocol_debug", False)
    config = TriadCoordinatorConfig(
        host=host,
        port=port,
        input_count=input_count,
        protocol_debug=protocol_debug,
    )
    coordinator = TriadCoordinator(config)
    entry.runtime_data = coordinator
    # Start the coordinator worker so entities can execute commands immediately
    try:
        await coordinator.start()
    except Exception:
        _LOGGER.exception("Failed to start TriadCoordinator")
    # Reload entities automatically when options change
    entry.async_on_unload(entry.add_update_listener(_update_listener))
    # Report the amplifier firmware version on the device page once the
    # amplifier answers the background query, however late the answer arrives.

    @callback
    def _firmware_updated(version: str) -> None:
        _async_set_device_firmware(hass, entry, version)

    entry.async_on_unload(coordinator.add_firmware_listener(_firmware_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Cover the case where the answer arrived before the device was registered.
    _async_set_device_firmware(hass, entry, coordinator.firmware_version)
    coordinator.schedule_dsp_sync(
        entry.options.get("active_outputs", []),
        entry.options.get("active_inputs", []),
        hass=hass,
        entry=entry,
    )

    # Set up repair issues (Gold requirement)
    await repairs.async_setup_entry(hass, entry)

    return True


async def _update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle options updates by reloading the entry."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator: TriadCoordinator = entry.runtime_data
        # Clean up input link subscriptions
        # Support both real TriadCoordinator and mocks
        if isinstance(coordinator, TriadCoordinatorType):
            for unsub in coordinator.input_link_unsubs:
                unsub()
            coordinator.clear_input_link_unsubs()
        else:
            # Fallback for mocks - use public API
            if hasattr(coordinator, "input_link_unsubs"):
                unsubs = coordinator.input_link_unsubs
                if isinstance(unsubs, list):
                    for unsub in unsubs:
                        unsub()
            if hasattr(coordinator, "clear_input_link_unsubs"):
                coordinator.clear_input_link_unsubs()
        try:
            await coordinator.stop()
        except Exception:
            _LOGGER.exception("Error stopping coordinator")
        await coordinator.disconnect()
    return unload_ok

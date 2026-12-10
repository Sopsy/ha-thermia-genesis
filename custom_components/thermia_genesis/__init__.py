"""Connect Home Assistant to a Thermia Genesis controller via Modbus TCP."""

from homeassistant.components.modbus import async_get_unit
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError, HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .const import UNIT_ID
from .coordinator import GenesisConfigEntry, GenesisCoordinator, cop_store
from .registers import connection_params

PLATFORMS = (
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.SWITCH,
)


async def async_setup_entry(hass: HomeAssistant, entry: GenesisConfigEntry) -> None:
    """Open the native unit and set up entities after their first read."""
    try:
        unit = async_get_unit(hass, entry, connection_params(entry.data), UNIT_ID)
    except HomeAssistantError as err:
        raise ConfigEntryError(
            translation_domain=err.translation_domain,
            translation_key=err.translation_key,
            translation_placeholders=err.translation_placeholders,
        ) from err
    coordinator = GenesisCoordinator(hass, entry, unit)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    # Remove entities that no longer exist, for example after deselecting a
    # feature, hiding installer settings, or switching the register map.
    active = coordinator.active_entity_keys()
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (entity.domain, entity.unique_id) not in active:
            registry.async_remove(entity.entity_id)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)


async def async_unload_entry(hass: HomeAssistant, entry: GenesisConfigEntry) -> None:
    """Unload entities before the native unit is released by Home Assistant."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
    await entry.runtime_data.async_flush_cop()


async def async_remove_entry(hass: HomeAssistant, entry: GenesisConfigEntry) -> None:
    """Remove persisted energy totals when deleting the integration entry."""
    await cop_store(hass, entry.entry_id).async_remove()

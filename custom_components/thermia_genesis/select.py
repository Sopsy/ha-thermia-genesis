"""Enumerated Thermia Genesis settings."""

from typing import override

from homeassistant.components.select import SelectEntity
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import GenesisConfigEntry
from .entity import GenesisEntity, add_register_entities
from .registers import Register

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GenesisConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add enumerated settings."""
    add_register_entities(entry, async_add_entities, Platform.SELECT, GenesisSelect)


class GenesisSelect(GenesisEntity, SelectEntity):
    """A setting with documented options."""

    def __init__(self, entry: GenesisConfigEntry, register: Register) -> None:
        super().__init__(entry, register)
        self._attr_options = register.option_names

    @property
    @override
    def current_option(self) -> str | None:
        """Return the last read or confirmed option."""
        value = self.reading
        return value if isinstance(value, str) else None

    @override
    async def async_select_option(self, option: str) -> None:
        """Apply the chosen option through the guarded write path."""
        await self.coordinator.async_write_value(self.register, option)

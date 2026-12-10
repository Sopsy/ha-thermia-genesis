"""One-shot Thermia Genesis commands."""

from typing import override

from homeassistant.components.button import ButtonEntity
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import GenesisConfigEntry
from .entity import GenesisEntity, add_register_entities

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GenesisConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add controller commands."""
    add_register_entities(entry, async_add_entities, Platform.BUTTON, GenesisButton)


class GenesisButton(GenesisEntity, ButtonEntity):
    """Expose a command without treating the coil as a state."""

    @property
    @override
    def available(self) -> bool:
        """Follow connection availability without requiring a coil reading."""
        return self.coordinator.last_update_success

    @override
    async def async_press(self) -> None:
        """Send the command once."""
        await self.coordinator.async_press_button(self.register)

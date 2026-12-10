"""Boolean Thermia Genesis settings."""

from typing import Any, override

from homeassistant.components.switch import SwitchEntity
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
    """Add coil settings."""
    add_register_entities(entry, async_add_entities, Platform.SWITCH, GenesisSwitch)


class GenesisSwitch(GenesisEntity, SwitchEntity):
    """Expose a coil as a confirmed on/off setting."""

    @property
    @override
    def is_on(self) -> bool | None:
        """Return the latest read or verified coil state."""
        value = self.reading
        return value if isinstance(value, bool) else None

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Set the coil through the guarded write path."""
        await self.coordinator.async_write_value(self.register, True)

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Clear the coil through the guarded write path."""
        await self.coordinator.async_write_value(self.register, False)

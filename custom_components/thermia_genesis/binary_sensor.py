"""Thermia Genesis binary indications and read-only settings."""

from typing import override

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import GenesisConfigEntry
from .entity import GenesisEntity, add_register_entities
from .registers import Register

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GenesisConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add discrete inputs and read-only coils."""
    add_register_entities(
        entry, async_add_entities, Platform.BINARY_SENSOR, GenesisBinarySensor
    )


class GenesisBinarySensor(GenesisEntity, BinarySensorEntity):
    """A bit reported by the controller."""

    def __init__(self, entry: GenesisConfigEntry, register: Register) -> None:
        super().__init__(entry, register)
        if register.device_class:
            self._attr_device_class = BinarySensorDeviceClass(register.device_class)

    @property
    @override
    def is_on(self) -> bool | None:
        """Return the controller's binary state."""
        value = self.reading
        return value if isinstance(value, bool) else None

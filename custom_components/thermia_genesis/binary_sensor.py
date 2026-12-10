"""Thermia Genesis binary indications and read-only settings."""

from typing import override

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import Platform

from .coordinator import GenesisConfigEntry
from .entity import GenesisEntity, register_platform_setup
from .registers import Register

PARALLEL_UPDATES = 0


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
        return value if isinstance(value := self.reading, bool) else None


async_setup_entry = register_platform_setup(Platform.BINARY_SENSOR, GenesisBinarySensor)

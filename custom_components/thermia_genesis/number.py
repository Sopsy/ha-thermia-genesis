"""Scalar Thermia Genesis settings."""

from typing import override

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import GenesisConfigEntry
from .entity import GenesisEntity, add_register_entities
from .registers import Register, is_number

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GenesisConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add numeric settings."""
    add_register_entities(entry, async_add_entities, Platform.NUMBER, GenesisNumber)


class GenesisNumber(GenesisEntity, NumberEntity):
    """Expose a scalar setting within its documented bounds."""

    _attr_mode = NumberMode.BOX

    def __init__(self, entry: GenesisConfigEntry, register: Register) -> None:
        super().__init__(entry, register)
        if register.device_class:
            self._attr_device_class = NumberDeviceClass(register.device_class)
        self._attr_native_min_value, self._attr_native_max_value = (
            register.numeric_native_bounds
        )
        self._attr_native_step = 1 / register.scale
        self._attr_native_unit_of_measurement = register.unit

    @property
    @override
    def native_max_value(self) -> float:
        """Bound compressor gear settings to the controller's available gears."""
        if (
            self.register.gear_limit
            and (available := self.coordinator.available_gears) is not None
        ):
            return float(available)
        return self._attr_native_max_value

    @property
    @override
    def native_value(self) -> float | None:
        """Return the latest read or verified value in the native unit."""
        value = self.reading
        return value if is_number(value) else None

    @override
    async def async_set_native_value(self, value: float) -> None:
        """Apply the number through the guarded write path."""
        if self.unit_of_measurement != self.native_unit_of_measurement:
            # Home Assistant converted the value from the user's unit system;
            # snap it to the controller's resolution instead of rejecting it.
            value = round(value * self.register.scale) / self.register.scale
        await self.coordinator.async_write_value(self.register, value)

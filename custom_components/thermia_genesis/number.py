"""Scalar Thermia Genesis settings."""

from typing import Final, override

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import Platform, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import GenesisConfigEntry
from .entity import GenesisEntity, add_register_entities
from .registers import HEAT_CURVE_X_KEYS, Register, is_number

PARALLEL_UPDATES = 1
# Name placeholder of the heat curve Y setpoints.
OUTDOOR_TEMPERATURE_PLACEHOLDER: Final = "outdoor_temperature"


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
        self._curve_x_key = register.curve_x_key
        if self._curve_x_key:
            self._update_curve_point(self._curve_x_key)

    def _update_curve_point(self, x_key: str) -> None:
        """Name a heat curve Y setpoint after its outdoor temperature (X) point."""
        outdoor = self.coordinator.data.values.get(x_key)
        if is_number(outdoor):
            label = f"{outdoor:g} {UnitOfTemperature.CELSIUS}"
        else:
            # Until the point is read, show its number as on the X sensors.
            label = f"X{HEAT_CURVE_X_KEYS.index(x_key) + 1}"
        placeholders = {OUTDOOR_TEMPERATURE_PLACEHOLDER: label}
        if getattr(self, "_attr_translation_placeholders", None) != placeholders:
            self._attr_translation_placeholders = placeholders
            # Home Assistant caches the translated name, so drop it to rebuild
            # the name with the new placeholder on the next state write.
            self.__dict__.pop("name", None)

    @property
    @override
    def suggested_object_id(self) -> str | None:
        """Keep the live outdoor temperature out of new entity IDs."""
        if not self._curve_x_key:
            return super().suggested_object_id
        live = self._attr_translation_placeholders
        self._attr_translation_placeholders = {OUTDOOR_TEMPERATURE_PLACEHOLDER: ""}
        try:
            return super().suggested_object_id
        finally:
            self._attr_translation_placeholders = live

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        if self._curve_x_key:
            self._update_curve_point(self._curve_x_key)
        super()._handle_coordinator_update()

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

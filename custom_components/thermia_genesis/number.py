"""Scalar Thermia Genesis settings."""

from typing import Final, override

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import Platform, UnitOfTemperature
from homeassistant.core import callback
from homeassistant.util.unit_conversion import TemperatureConverter

from .coordinator import GenesisConfigEntry
from .entity import MISSING, GenesisEntity, register_platform_setup
from .registers import HEAT_CURVE_X_KEYS, Register, is_number

PARALLEL_UPDATES = 1
OUTDOOR_TEMPERATURE_PLACEHOLDER: Final = "outdoor_temperature"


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
            unit = self.coordinator.hass.config.units.temperature_unit
            if unit != UnitOfTemperature.CELSIUS:
                converted = TemperatureConverter.convert(
                    outdoor, UnitOfTemperature.CELSIUS, unit
                )
                outdoor = round(converted, 2) + 0
            label = f"{outdoor:g} {unit}"
        else:
            label = f"X{HEAT_CURVE_X_KEYS.index(x_key) + 1}"
        placeholders = {OUTDOOR_TEMPERATURE_PLACEHOLDER: label}
        if getattr(self, "_attr_translation_placeholders", None) != placeholders:
            self._attr_translation_placeholders = placeholders
            # Home Assistant caches the translated name; drop it to rebuild.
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
            self.__dict__.pop("name", None)

    @override
    def _state_snapshot(self) -> object:
        base = super()._state_snapshot()
        if self._curve_x_key:
            return (
                base,
                self.coordinator.data.values.get(self._curve_x_key, MISSING),
                self.coordinator.hass.config.units.temperature_unit,
            )
        if self.register.gear_limit:
            return (base, self.coordinator.available_gears)
        return base

    @callback
    @override
    def _async_write_ha_state(self) -> None:
        if self._curve_x_key:
            self._update_curve_point(self._curve_x_key)
        super()._async_write_ha_state()

    @property
    @override
    def native_max_value(self) -> float:
        """Bound compressor gear settings to the controller's available gears."""
        if (
            self.register.gear_limit
            and (available := self.coordinator.available_gears) is not None
        ):
            return min(float(available), self._attr_native_max_value)
        return self._attr_native_max_value

    @property
    @override
    def native_value(self) -> float | None:
        """Return the latest read or verified value in the native unit."""
        return value if is_number(value := self.reading) else None

    @override
    async def async_set_native_value(self, value: float) -> None:
        """Apply the number through the guarded write path."""
        if (
            is_number(value)
            and self.unit_of_measurement != self.native_unit_of_measurement
        ):
            value = round(value * self.register.scale) / self.register.scale
        await self.coordinator.async_write_value(self.register, value)


async_setup_entry = register_platform_setup(Platform.NUMBER, GenesisNumber)

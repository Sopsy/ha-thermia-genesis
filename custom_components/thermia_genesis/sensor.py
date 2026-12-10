"""Thermia Genesis analog, enumerated, and derived readings."""

from typing import override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import Platform, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import GenesisConfigEntry
from .derived import (
    ALARM_KEY,
    COP_SENSOR_KEYS,
    DEFAULT_DISABLED_DERIVED_KEYS,
    DEMAND_BITFIELD_BITS,
    DEMAND_BITFIELD_KEY,
    ENERGY_SENSOR_KEY_SET,
    GEOTHERMAL_POWER_KEY,
    NO_ALARM,
    OTHER_ALARM,
    UNIT_BITFIELD_KEYS,
    bitfield_units,
    demand_bitfield_keys,
)
from .entity import GenesisBaseEntity, GenesisEntity
from .registers import Register, is_int, is_number

PARALLEL_UPDATES = 0

COP_DESCRIPTION = SensorEntityDescription(
    key="cop",
    state_class=SensorStateClass.MEASUREMENT,
    suggested_display_precision=2,
)
ENERGY_DESCRIPTION = SensorEntityDescription(
    key="energy",
    device_class=SensorDeviceClass.ENERGY,
    native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    state_class=SensorStateClass.TOTAL_INCREASING,
    suggested_display_precision=1,
)
GEOTHERMAL_POWER_DESCRIPTION = SensorEntityDescription(
    key=GEOTHERMAL_POWER_KEY,
    device_class=SensorDeviceClass.POWER,
    native_unit_of_measurement=UnitOfPower.KILO_WATT,
    state_class=SensorStateClass.MEASUREMENT,
    suggested_display_precision=2,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GenesisConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add analog, read-only enumerated, COP, energy, and alarm entities."""
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = [
        (GenesisDemandSensor if register.key == DEMAND_BITFIELD_KEY else GenesisSensor)(
            entry, register
        )
        for register in coordinator.registers
        if register.platform is Platform.SENSOR
    ]
    for key in coordinator.derived_keys:
        if key in COP_SENSOR_KEYS:
            entities.append(GenesisDerivedSensor(entry, key, COP_DESCRIPTION))
        elif key in ENERGY_SENSOR_KEY_SET:
            entities.append(GenesisDerivedSensor(entry, key, ENERGY_DESCRIPTION))
        elif key == GEOTHERMAL_POWER_KEY:
            entities.append(
                GenesisDerivedSensor(entry, key, GEOTHERMAL_POWER_DESCRIPTION)
            )
        elif key == ALARM_KEY:
            entities.append(GenesisAlarmSensor(entry))
    async_add_entities(entities)


class GenesisSensor(GenesisEntity, SensorEntity):
    """A Thermia measurement, read-only setting, mode, or unit bitfield."""

    def __init__(self, entry: GenesisConfigEntry, register: Register) -> None:
        super().__init__(entry, register)
        if register.options:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = register.option_names
        elif register.device_class:
            self._attr_device_class = SensorDeviceClass(register.device_class)
        if register.state_class:
            self._attr_state_class = SensorStateClass(register.state_class)
        if register.precision is not None:
            self._attr_suggested_display_precision = register.precision
        self._attr_native_unit_of_measurement = register.unit
        self._unit_bitfield = register.key in UNIT_BITFIELD_KEYS

    @property
    @override
    def native_value(self) -> int | float | str | None:
        """Return the value in its engineering unit, or how many units are set."""
        value = self.reading
        if self._unit_bitfield:
            return value.bit_count() if is_int(value) else None
        return value if is_number(value) or isinstance(value, str) else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        """List the unit numbers set in a unit bitfield."""
        value = self.reading
        if not self._unit_bitfield or not is_int(value):
            return None
        return {"bitmask": value, "active_units": bitfield_units(value)}


class GenesisDemandSensor(GenesisSensor):
    """The first running demand by name, with every running demand listed."""

    def __init__(self, entry: GenesisConfigEntry, register: Register) -> None:
        super().__init__(entry, register)
        self._attr_device_class = SensorDeviceClass.ENUM
        self._attr_options = list(DEMAND_BITFIELD_BITS.values())

    @property
    @override
    def native_value(self) -> str | None:
        """Return the first running demand in Thermia's demand order."""
        value = self.reading
        demands = demand_bitfield_keys(value) if is_int(value) else []
        return demands[0] if demands else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        """List every running demand, since several can run at once."""
        value = self.reading
        return (
            {"bitmask": value, "active_demands": demand_bitfield_keys(value)}
            if is_int(value)
            else None
        )


class GenesisDerivedSensor(GenesisBaseEntity, SensorEntity):
    """A value computed from multiple controller readings."""

    def __init__(
        self,
        entry: GenesisConfigEntry,
        key: str,
        description: SensorEntityDescription,
    ) -> None:
        super().__init__(
            entry, key, enabled_default=key not in DEFAULT_DISABLED_DERIVED_KEYS
        )
        self.entity_description = description

    @property
    @override
    def native_value(self) -> int | float | None:
        """Return the derived numeric reading or None when unknown."""
        value = self.reading
        return value if is_number(value) else None


class GenesisAlarmSensor(GenesisBaseEntity, SensorEntity):
    """The name of the active alarm, or that none is raised."""

    _attr_device_class = SensorDeviceClass.ENUM

    def __init__(self, entry: GenesisConfigEntry) -> None:
        super().__init__(entry, ALARM_KEY, enabled_default=True)
        self._attr_options = [
            NO_ALARM,
            *(register.key for register in entry.runtime_data.alarm_registers),
            OTHER_ALARM,
        ]

    @property
    @override
    def native_value(self) -> str | None:
        """Return the first active alarm, other, or none."""
        value = self.reading
        return value if isinstance(value, str) else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object]:
        """List every active alarm, since several can be raised at once."""
        return {"active_alarms": list(self.coordinator.data.alarms.alarms)}

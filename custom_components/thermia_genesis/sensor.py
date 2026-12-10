"""Thermia Genesis analog, enumerated, and derived readings."""

from typing import Final, Literal, override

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
    DEMAND_BITFIELD_BITS,
    DEMAND_BITFIELD_KEY,
    NO_ALARM,
    OTHER_ALARM,
    UNIT_BITFIELD_KEYS,
    DerivedKind,
    DerivedSpec,
    bitfield_units,
    demand_bitfield_keys,
    first_demand_bitfield_key,
)
from .entity import MISSING, UNAVAILABLE, GenesisBaseEntity, GenesisEntity
from .registers import Register, is_int, is_number

PARALLEL_UPDATES = 0

DERIVED_DESCRIPTIONS: Final[dict[DerivedKind, SensorEntityDescription]] = {
    "cop": SensorEntityDescription(
        key="cop",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    "energy": SensorEntityDescription(
        key="energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=1,
    ),
    "power": SensorEntityDescription(
        key="power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
    ),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GenesisConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add analog, read-only enumerated, COP, energy, and alarm entities."""
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = [
        GenesisSensor(entry, register)
        for register in coordinator.registers
        if register.platform is Platform.SENSOR
    ]
    entities.extend(
        GenesisAlarmSensor(entry)
        if spec.kind == "alarm"
        else GenesisDerivedSensor(entry, spec)
        for spec in coordinator.derived_sensors
    )
    async_add_entities(entities)


class GenesisSensor(GenesisEntity, SensorEntity):
    """A Thermia measurement, enumerated status, or bitfield."""

    _unrecorded_attributes = frozenset({"bitmask"})

    def __init__(self, entry: GenesisConfigEntry, register: Register) -> None:
        super().__init__(entry, register)
        self._bitfield: Literal["demand", "unit"] | None = (
            "demand"
            if register.key == DEMAND_BITFIELD_KEY
            else "unit"
            if register.key in UNIT_BITFIELD_KEYS
            else None
        )
        if self._bitfield == "demand":
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = list(DEMAND_BITFIELD_BITS.values())
        elif register.options:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = register.option_names
        elif register.device_class:
            self._attr_device_class = SensorDeviceClass(register.device_class)
        if register.state_class:
            self._attr_state_class = SensorStateClass(register.state_class)
        if register.precision is not None:
            self._attr_suggested_display_precision = register.precision
        self._attr_native_unit_of_measurement = register.unit

    @property
    @override
    def native_value(self) -> int | float | str | None:
        """Return the value in its engineering unit, top demand, or set unit count."""
        value = self.reading
        if self._bitfield == "demand":
            return first_demand_bitfield_key(value) if is_int(value) else None
        if self._bitfield == "unit":
            return value.bit_count() if is_int(value) else None
        return value if is_number(value) or isinstance(value, str) else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        """List active demands or unit numbers for bitfield registers."""
        if not self._bitfield or not is_int(value := self.reading):
            return None
        if self._bitfield == "demand":
            return {"bitmask": value, "active_demands": demand_bitfield_keys(value)}
        return {"bitmask": value, "active_units": bitfield_units(value)}


class GenesisDerivedSensor(GenesisBaseEntity, SensorEntity):
    """A value computed from multiple controller readings."""

    def __init__(self, entry: GenesisConfigEntry, spec: DerivedSpec) -> None:
        super().__init__(entry, spec.key, enabled_default=spec.enabled)
        self.entity_description = DERIVED_DESCRIPTIONS[spec.kind]

    @property
    @override
    def native_value(self) -> int | float | None:
        """Return the derived numeric reading or None when unknown."""
        return value if is_number(value := self.reading) else None


class GenesisAlarmSensor(GenesisBaseEntity, SensorEntity):
    """The name of the active alarm, or that none is raised."""

    _attr_device_class = SensorDeviceClass.ENUM

    def __init__(self, entry: GenesisConfigEntry) -> None:
        super().__init__(entry, ALARM_KEY, enabled_default=True)
        self._attr_options = [
            NO_ALARM,
            *entry.runtime_data.alarm_keys,
            OTHER_ALARM,
        ]

    @override
    def _state_snapshot(self) -> object:
        if not self.coordinator.last_update_success:
            return UNAVAILABLE
        if self._key not in self.coordinator.data.values:
            return MISSING
        return self.coordinator.data.alarms

    @property
    @override
    def native_value(self) -> str | None:
        """Return the first active alarm, other, or none."""
        return value if isinstance(value := self.reading, str) else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object]:
        """List every active alarm, since several can be raised at once."""
        return {"active_alarms": list(self.coordinator.data.alarms.alarms)}

"""Constants for Thermia Genesis."""

from enum import StrEnum

DOMAIN = "thermia_genesis"
DEFAULT_PORT = 502
UNIT_ID = 1  # Thermia does not implement unit address selection over TCP/IP.
CONF_PROFILE = "profile"
CONF_FEATURES = "installed_features"
CONF_INSTALLER_ACCESS = "installer_access"
CONF_ALLOW_WRITES = "allow_writes"


class Profile(StrEnum):
    """Thermia register-map families."""

    DOMESTIC = "domestic"
    MEGA = "mega"


class Feature(StrEnum):
    """Optional equipment and subsystem groups."""

    ROOM_SENSOR = "room_sensor"
    DISTRIBUTION_CIRCUIT_1 = "distribution_circuit_1"
    DISTRIBUTION_CIRCUIT_2 = "distribution_circuit_2"
    DISTRIBUTION_CIRCUIT_3 = "distribution_circuit_3"
    DISTRIBUTION_CIRCUIT_4 = "distribution_circuit_4"
    DISTRIBUTION_CIRCUIT_5 = "distribution_circuit_5"
    PASSIVE_COOLING = "passive_cooling"
    ACTIVE_COOLING = "active_cooling"
    POOL = "pool"
    BUFFER_TANK = "buffer_tank"
    HOT_GAS_WATER_HEATER = "hot_gas_water_heater"
    EXTERNAL_HEATER = "external_heater"
    INTERNAL_IMMERSION_HEATER = "internal_immersion_heater"
    ELECTRIC_METER = "electric_meter"
    SMART_GRID = "smart_grid"
    EXTERNAL_BRINE_PUMP = "external_brine_pump"
    SECONDARY_UNITS = "secondary_units"
    TAP_WATER_CONTROLLER = "tap_water_controller"
    WATER_CIRCULATION = "water_circulation"
    SURPLUS_HEAT = "surplus_heat"
    REFRIGERANT_SAFETY = "refrigerant_safety"


_MEGA_ONLY_FEATURES = frozenset(
    (
        Feature.DISTRIBUTION_CIRCUIT_2,
        Feature.DISTRIBUTION_CIRCUIT_3,
        Feature.DISTRIBUTION_CIRCUIT_4,
        Feature.DISTRIBUTION_CIRCUIT_5,
        Feature.INTERNAL_IMMERSION_HEATER,
        Feature.TAP_WATER_CONTROLLER,
        Feature.WATER_CIRCULATION,
        Feature.SURPLUS_HEAT,
        Feature.REFRIGERANT_SAFETY,
    )
)

PROFILE_FEATURES: dict[Profile, tuple[Feature, ...]] = {
    Profile.DOMESTIC: tuple(f for f in Feature if f not in _MEGA_ONLY_FEATURES),
    Profile.MEGA: tuple(Feature),
}


class InstallerAccess(StrEnum):
    """How Home Assistant exposes installer settings."""

    HIDDEN = "hidden"
    VIEW_ONLY = "view_only"
    READ_WRITE = "read_write"


# Disjunctive normal form: outer tuple is OR, each inner frozenset is AND.
type FeatureGroups = tuple[frozenset[Feature], ...]


def matches_features(required: FeatureGroups, installed: frozenset[Feature]) -> bool:
    """Return whether installed features satisfy the required OR-of-AND groups."""
    return not required or any(group <= installed for group in required)

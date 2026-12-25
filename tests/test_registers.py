"""Validate the bundled Thermia documents' register definitions."""

import json

import pytest
import yaml
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.number import NumberDeviceClass
from homeassistant.components.number.const import (
    DEVICE_CLASS_UNITS as NUMBER_DEVICE_CLASS_UNITS,
)
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.components.sensor.const import (
    DEVICE_CLASS_STATE_CLASSES,
    DEVICE_CLASS_UNITS,
)
from yaml.nodes import MappingNode, Node

from custom_components.thermia_genesis.const import PROFILE_FEATURES, Feature, Profile
from custom_components.thermia_genesis.derived import (
    ALARM_KEY,
    DEMAND_BITFIELD_BITS,
    DEMAND_BITFIELD_KEY,
    DERIVED_SENSOR_KEYS,
    UNIT_BITFIELD_KEYS,
    is_alarm,
)
from custom_components.thermia_genesis.registers import (
    MAP_DIRECTORY,
    Format,
    Register,
    Table,
    is_int,
    is_number,
    load_map,
    plan_reads,
)

REGISTER_FIELDS = frozenset(
    (
        "table",
        "address",
        "format",
        "scale",
        "multiplier",
        "offset",
        "options",
        "features",
        "installer",
        "enabled",
        "writable",
        "category",
        "device_class",
        "unit",
        "state_class",
        "precision",
        "min",
        "max",
        "command",
        "gear_limit",
        "requires_standby",
        "always_write",
    )
)
BOOL_FIELDS = (
    "installer",
    "enabled",
    "writable",
    "command",
    "gear_limit",
    "requires_standby",
    "always_write",
)


class _UniqueKeyLoader(yaml.SafeLoader):
    """Reject duplicate explicit keys while allowing single YAML merge keys."""

    def construct_mapping(
        self, node: MappingNode, deep: bool = False
    ) -> dict[object, object]:
        seen: set[object] = set()
        key_node: Node
        for key_node, _ in node.value:
            key = (
                "<<"
                if key_node.tag == "tag:yaml.org,2002:merge"
                else self.construct_object(key_node, deep=deep)
            )
            if key in seen:
                raise ValueError(f"Duplicate register map key: {key!r}")
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


@pytest.mark.parametrize("map_name", ["common", "domestic", "mega"])
def test_yaml_catalog_schema_and_uniqueness(map_name: str) -> None:
    path = MAP_DIRECTORY / f"{map_name}.yaml"
    with path.open(encoding="utf-8") as stream:
        document = yaml.load(stream, Loader=_UniqueKeyLoader)
    assert isinstance(document, dict)
    for key, raw_fields in document.items():
        assert isinstance(key, str) and key
        assert isinstance(raw_fields, dict), key
        assert set(raw_fields) <= REGISTER_FIELDS, key
        for int_field in ("address", "scale", "multiplier", "offset"):
            if int_field in raw_fields:
                assert is_int(raw_fields[int_field]), (key, int_field)
        for bool_field in BOOL_FIELDS:
            if bool_field in raw_fields:
                assert isinstance(raw_fields[bool_field], bool), (key, bool_field)
        if "precision" in raw_fields:
            precision = raw_fields["precision"]
            assert precision is None or is_int(precision), key
        for bound in ("min", "max"):
            if bound in raw_fields:
                assert is_number(raw_fields[bound]), (key, bound)
        for str_field in (
            "table",
            "format",
            "category",
            "device_class",
            "unit",
            "state_class",
        ):
            if (val := raw_fields.get(str_field)) is not None:
                assert isinstance(val, str), (key, str_field)
        if "features" in raw_fields:
            raw_features = raw_fields["features"]
            assert isinstance(raw_features, list), key
            parsed = [Feature(v) for v in raw_features]
            assert len(set(parsed)) == len(parsed), key
        if "options" in raw_fields:
            raw_options = raw_fields["options"]
            assert isinstance(raw_options, dict), key
            for code, option in raw_options.items():
                assert is_int(code) and 0 <= code <= 65535, (key, code)
                assert isinstance(option, str) and option, (key, code)
            assert len(set(raw_options.values())) == len(raw_options), key


@pytest.mark.parametrize("profile", list(Profile))
def test_map_and_translations(profile: Profile) -> None:
    registers = load_map(profile)
    register_by_key = {register.key: register for register in registers}
    full_translations = json.loads(
        (MAP_DIRECTORY.parent / "translations" / "en.json").read_text(encoding="utf-8")
    )
    assert set(full_translations["selector"]["installed_features"]["options"]) == {
        feature.value for feature in Feature
    }
    translations = full_translations["entity"]
    occupied: set[tuple[Table, int]] = set()
    used_features: set[Feature] = set()
    for register in registers:
        addresses = {
            (register.table, address)
            for address in range(
                register.address, register.address + register.format.width
            )
        }
        assert occupied.isdisjoint(addresses), register.key
        occupied.update(addresses)
        used_features.update(register.features)
        assert register.table.is_bit == (register.format is Format.BIT), register.key
        assert 0 <= register.address <= 65536 - register.format.width, register.key
        assert register.scale > 0, register.key
        assert not register.installer or not register.enabled, register.key
        # Read-only values are diagnostics, never configuration.
        assert register.category != "config" or register.writable, register.key
        if register.options:
            assert (
                register.format is Format.U16
                and register.scale == 1
                and register.offset == 0
            ), register.key
        if register.offset:
            assert register.format in (Format.U16, Format.S16), register.key
        if register.table is Table.HOLDING and register.unit == "%":
            assert (
                register.format is Format.U16
                and register.offset == 0
                and 100 * register.scale <= 65535
            ), register.key
        if register.writable:
            assert register.format.width == 1, register.key
        platform = str(register.platform)
        assert register.key in translations[platform], (platform, register.key)
        # Only heat curve Y setpoints name their outdoor temperature (X) point.
        name = translations[platform][register.key]["name"]
        if x_key := register.curve_x_key:
            assert platform == "number", register.key
            assert register_by_key[x_key].device_class == "temperature", x_key
            assert name.count("{outdoor_temperature}") == 1, register.key
        else:
            assert "{" not in name, register.key
        if register.command:
            assert register.table is Table.COIL and register.writable, register.key
            assert platform == "button"
            continue
        if register.options:
            assert register.device_class is None, register.key
            assert set(translations[platform][register.key]["state"]) == set(
                register.option_names
            ), register.key
        if register.gear_limit:
            assert register.writable and register.minimum == 1, register.key
        if platform != "sensor" or register.options:
            # Only numeric sensors keep statistics or use a display precision.
            assert register.state_class is None, register.key
            assert register.precision is None, register.key
        elif register.state_class:
            state_class = SensorStateClass(register.state_class)
            if register.device_class:
                allowed = DEVICE_CLASS_STATE_CLASSES.get(
                    SensorDeviceClass(register.device_class)
                )
                assert allowed is None or state_class in allowed, register.key
        if register.device_class:
            if register.table.is_bit:
                BinarySensorDeviceClass(register.device_class)
            elif not register.options:
                assert (
                    register.unit
                    in DEVICE_CLASS_UNITS[SensorDeviceClass(register.device_class)]
                ), register.key
                if register.writable:
                    assert (
                        register.unit
                        in NUMBER_DEVICE_CLASS_UNITS[
                            NumberDeviceClass(register.device_class)
                        ]
                    ), register.key
    for derived_key in DERIVED_SENSOR_KEYS:
        assert derived_key in translations["sensor"]
        assert translations["sensor"][derived_key]["name"]
    alarm_translations = translations["sensor"][ALARM_KEY]
    assert set(alarm_translations["state_attributes"]) == {"active_alarms"}
    for register in registers:
        # The Alarm sensor names an alarm like its own binary sensor or bitfield.
        if is_alarm(register):
            assert (
                alarm_translations["state"][register.key]
                == (translations[str(register.platform)][register.key]["name"])
            ), register.key
    demand_translations = translations["sensor"][DEMAND_BITFIELD_KEY]
    demand_attributes = demand_translations["state_attributes"]
    assert set(demand_attributes) == {"bitmask", "active_demands"}
    assert (
        demand_translations["state"]
        == demand_attributes["active_demands"]["state"]
        == translations["sensor"]["first_prioritised_demand"]["state"]
    )
    assert set(demand_translations["state"]) == set(DEMAND_BITFIELD_BITS.values())
    for unit_key in UNIT_BITFIELD_KEYS:
        if unit_key in register_by_key:
            assert set(translations["sensor"][unit_key]["state_attributes"]) == {
                "bitmask",
                "active_units",
            }
    assert used_features == set(PROFILE_FEATURES[profile])

    icons = json.loads(
        (MAP_DIRECTORY.parent / "icons.json").read_text(encoding="utf-8")
    )["entity"]
    for icon_platform, mapping in icons.items():
        assert icon_platform in translations
        for key, spec in mapping.items():
            assert key in translations[icon_platform], (icon_platform, key)
            assert spec["default"].startswith("mdi:"), (icon_platform, key)
            for state_key, state_icon in spec.get("state", {}).items():
                assert state_icon.startswith("mdi:"), (icon_platform, key, state_key)
                if icon_platform in ("binary_sensor", "switch"):
                    assert state_key in ("on", "off")
                else:
                    assert state_key in translations[icon_platform][key]["state"]


def test_decoding_and_display_precision() -> None:
    domestic = {register.key: register for register in load_map(Profile.DOMESTIC)}
    mega = {register.key: register for register in load_map(Profile.MEGA)}
    assert domestic["outdoor_temperature"].decode([65036]) == -5
    assert domestic["compressor_operating_hours"].decode([2, 7]) == 131079
    assert domestic["electric_meter_kwh_total"].decode([9, 1]) == 6554.5
    assert domestic["power_output_combined"].decode([1336]) == 13360
    assert domestic["operational_mode"].decode([65535]) is None
    assert mega["comfort_wheel_setting"].decode([2250]) == 2.5
    # 200.0 °C means a missing sensor, but only on temperature inputs.
    assert domestic["outdoor_temperature"].decode([20000]) is None
    assert domestic["outdoor_temperature_sensor_bms"].decode([20000]) == 200.0
    # Suggested display precision matches native register resolution.
    assert domestic["control_software_version_major"].precision is None
    assert domestic["compressor_operating_hours"].precision == 0
    assert domestic["electric_meter_kwh_total"].precision == 1
    assert domestic["power_output_combined"].precision == 0
    assert domestic["calculated_demand_heat"].precision == 2
    assert domestic["outdoor_temperature"].precision is None
    with pytest.raises(ValueError, match="Not a single scalar register"):
        Register("counter", Table.HOLDING, 1, Format.U32_MSW).encode_write(1)


def test_shared_smart_grid_mode_and_meter_categories() -> None:
    domestic = {register.key: register for register in load_map(Profile.DOMESTIC)}
    mega = {register.key: register for register in load_map(Profile.MEGA)}
    # Both manuals document input 82 as the Smart Grid mode (footnote *4).
    assert domestic["current_smart_grid_mode"] == mega["current_smart_grid_mode"]
    # Meter power and energy are everyday readings; currents are diagnostics.
    assert domestic["electric_meter_l1_power"].category is None
    assert domestic["electric_meter_kwh_total"].category is None
    assert domestic["electric_meter_l1_current"].category == "diagnostic"


# Input registers of a reference pump (firmware 17.1.11) and the values its display
# showed: https://github.com/klconsultancy/python-thermia-genesis/issues/33
ENERGY_STATISTICS = {
    "heat_additional_heater_energy_months_1_12": (348, (0, 0), 0),
    "heat_consumed_electricity_months_1_12": (350, (87, 1), 1087),
    "heat_delivered_energy_months_1_12": (352, (233, 7), 7233),
    "heat_cop_months_1_12": (354, (67,), 6.7),
    "heat_natural_source_energy_months_1_12": (355, (234, 6), 6234),
    "hot_water_additional_heater_energy_months_1_12": (357, (39, 0), 39),
    "hot_water_consumed_electricity_months_1_12": (359, (621, 0), 621),
    "hot_water_delivered_energy_months_1_12": (361, (981, 1), 1981),
    "hot_water_cop_months_1_12": (363, (32,), 3.2),
    "hot_water_natural_source_energy_months_1_12": (364, (390, 1), 1390),
    "heat_additional_heater_energy_months_13_24": (380, (0, 0), 0),
    "heat_consumed_electricity_months_13_24": (382, (196, 1), 1196),
    "heat_delivered_energy_months_13_24": (384, (934, 7), 7934),
    "heat_cop_months_13_24": (386, (66,), 6.6),
    "heat_natural_source_energy_months_13_24": (387, (868, 6), 6868),
    "hot_water_additional_heater_energy_months_13_24": (389, (39, 0), 39),
    "hot_water_consumed_electricity_months_13_24": (391, (667, 0), 667),
    "hot_water_delivered_energy_months_13_24": (393, (75, 2), 2075),
    "hot_water_cop_months_13_24": (395, (31,), 3.1),
    "hot_water_natural_source_energy_months_13_24": (396, (453, 1), 1453),
}


def test_energy_statistics_match_reference_display() -> None:
    statistics = {
        register.key.removeprefix("statistics_"): register
        for register in load_map(Profile.DOMESTIC)
        if register.key.startswith("statistics_")
    }
    assert set(statistics) == set(ENERGY_STATISTICS)
    for key, (address, raw, value) in ENERGY_STATISTICS.items():
        register = statistics[key]
        assert (register.table, register.address) == (Table.INPUT, address), key
        assert register.format.width == len(raw), key
        assert register.decode(raw) == value, key
        # Undocumented, so opt-in. The windows roll per month, so values can drop.
        assert not register.enabled and not register.writable, key
        assert register.category == "diagnostic", key
        assert register.state_class is None, key
        is_cop = "_cop_" in key
        assert register.unit == (None if is_cop else "kWh"), key
        assert register.device_class == (None if is_cop else "energy"), key
        assert register.precision == (1 if is_cop else 0), key
    # Each 12-month window is one request.
    assert [
        (block.table, block.address, block.count)
        for block in plan_reads(statistics.values())
    ] == [(Table.INPUT, 348, 18), (Table.INPUT, 380, 18)]
    # Only verified on the Domestic models.
    assert not any(
        register.key.startswith("statistics_") for register in load_map(Profile.MEGA)
    )

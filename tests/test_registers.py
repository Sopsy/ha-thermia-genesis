"""Validate the bundled Thermia documents' register definitions."""

import json
from collections.abc import Callable
from functools import cache
from typing import Any
from unittest.mock import AsyncMock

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
from homeassistant.util import slugify
from modbus_connection import (
    AcknowledgeError,
    GatewayPathUnavailableError,
    GatewayTargetError,
    IllegalDataAddressError,
    ModbusConnectionError,
    ModbusDesyncError,
    ModbusProtocolError,
    ModbusTimeoutError,
    ServerDeviceBusyError,
)
from yaml.nodes import MappingNode

from custom_components.thermia_genesis.const import (
    PROFILE_FEATURES,
    Feature,
    InstallerAccess,
    Profile,
    matches_features,
)
from custom_components.thermia_genesis.derived import (
    ALARM_KEY,
    COP_REGISTER_KEYS,
    DEMAND_BITFIELD_BITS,
    DEMAND_BITFIELD_KEY,
    DERIVED_SENSOR_KEYS,
    NO_ALARM,
    OTHER_ALARM,
    UNIT_BITFIELD_KEYS,
    is_alarm,
)
from custom_components.thermia_genesis.registers import (
    AVAILABLE_GEARS_KEY,
    HEAT_CURVE_X_KEYS,
    MAP_DIRECTORY,
    OPERATIONAL_MODE_KEY,
    Failure,
    Format,
    InvalidResponse,
    Register,
    Table,
    classify,
    is_int,
    is_number,
    load_map,
    plan_reads,
    read_firmware,
)

_FIELD_VALIDATORS: dict[str, Callable[[Any], bool]] = {
    **dict.fromkeys(("address", "scale", "multiplier", "offset"), is_int),
    **dict.fromkeys(
        (
            "installer",
            "enabled",
            "command",
            "gear_limit",
            "requires_standby",
            "always_write",
        ),
        lambda v: isinstance(v, bool),
    ),
    **dict.fromkeys(("min", "max"), is_number),
    **dict.fromkeys(
        ("format", "category", "device_class", "unit", "state_class"),
        lambda v: v is None or isinstance(v, str),
    ),
    "precision": lambda v: v is None or is_int(v),
}
REGISTER_FIELDS = frozenset((*_FIELD_VALIDATORS, "features", "options"))


class _UniqueKeyLoader(yaml.SafeLoader):
    """Reject duplicate YAML keys in register map files."""

    def construct_mapping(
        self, node: MappingNode, deep: bool = False
    ) -> dict[object, object]:
        seen: set[object] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in seen:
                raise ValueError(f"Duplicate register map key: {key!r}")
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


@cache
def _load_json(relative: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        (MAP_DIRECTORY.parent / relative).read_text(encoding="utf-8")
    )
    return data


@pytest.mark.parametrize("map_name", ["common", "domestic", "mega"])
def test_yaml_catalog_schema_and_uniqueness(map_name: str) -> None:
    with (MAP_DIRECTORY / f"{map_name}.yaml").open(encoding="utf-8") as stream:
        document = yaml.load(stream, Loader=_UniqueKeyLoader)
    assert isinstance(document, dict)
    seen_keys: set[str] = set()
    for table_name, section in document.items():
        Table(table_name)
        assert isinstance(section, dict), table_name
        for key, raw_fields in section.items():
            assert isinstance(key, str) and key and key not in seen_keys, key
            seen_keys.add(key)
            assert isinstance(raw_fields, dict), key
            assert set(raw_fields) <= REGISTER_FIELDS, key
            for name, value in raw_fields.items():
                if validator := _FIELD_VALIDATORS.get(name):
                    assert validator(value), (key, name)
            if "features" in raw_fields:
                raw_features = raw_fields["features"]
                assert isinstance(raw_features, list) and raw_features, key
                groups: list[frozenset[Feature]] = []
                for item in raw_features:
                    if isinstance(item, str):
                        groups.append(frozenset((Feature(item),)))
                    else:
                        assert isinstance(item, list) and len(item) >= 2, key
                        parsed = [Feature(v) for v in item]
                        assert len(set(parsed)) == len(parsed), key
                        groups.append(frozenset(parsed))
                assert len(set(groups)) == len(groups), key
                assert not any(
                    a <= b
                    for i, a in enumerate(groups)
                    for j, b in enumerate(groups)
                    if i != j
                ), key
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
    by_key = {r.key: r for r in registers}
    assert len(by_key) == len(registers)
    translations = _load_json("translations/en.json")["entity"]
    occupied: set[tuple[Table, int]] = set()
    used_features: set[Feature] = set()
    seen_slugs: set[tuple[str, str]] = set()

    for required_key in (
        OPERATIONAL_MODE_KEY,
        AVAILABLE_GEARS_KEY,
        *HEAT_CURVE_X_KEYS,
        *COP_REGISTER_KEYS,
    ):
        req = by_key[required_key]
        assert req.features == () and not req.installer, required_key

    for r in registers:
        addrs = {(r.table, a) for a in r.addresses}
        assert occupied.isdisjoint(addrs), r.key
        occupied.update(addrs)
        used_features.update(f for group in r.features for f in group)
        assert r.table.is_bit == (r.format is Format.BIT), r.key
        assert 0 <= r.address <= 65536 - r.format.width, r.key
        assert r.scale > 0 and r.multiplier > 0, r.key
        if r.minimum is not None and r.maximum is not None:
            assert r.minimum <= r.maximum, r.key
        assert not r.installer or not r.enabled, r.key
        assert r.category != "config" or (r.writable and not r.command), r.key
        if r.options:
            assert r.format is Format.U16 and r.scale == 1 and r.offset == 0, r.key
        if r.offset:
            assert r.format in (Format.U16, Format.S16), r.key
        if r.table is Table.HOLDING and r.unit == "%":
            assert (
                r.format is Format.U16 and r.offset == 0 and 100 * r.scale <= 65535
            ), r.key
        if r.writable:
            assert r.format.width == 1 and r.multiplier == 1, r.key
        if r.requires_standby:
            assert r.table is Table.COIL, r.key
        if r.key == DEMAND_BITFIELD_KEY or r.key in UNIT_BITFIELD_KEYS:
            assert (
                r.format is Format.U16
                and r.scale == 1
                and r.multiplier == 1
                and r.offset == 0
                and not r.options
            ), r.key

        platform = str(r.platform)
        assert r.key in translations[platform], (platform, r.key)
        name = translations[platform][r.key]["name"]
        if x_key := r.curve_x_key:
            assert platform == "number", r.key
            assert by_key[x_key].device_class == "temperature", x_key
            assert name.count("{outdoor_temperature}") == 1, r.key
        else:
            assert "{" not in name, r.key
        slug = slugify(name.replace("{outdoor_temperature}", ""))
        assert slug and (platform, slug) not in seen_slugs, (platform, r.key, slug)
        seen_slugs.add((platform, slug))

        if r.command:
            assert (
                r.table is Table.COIL
                and r.writable
                and r.category == "diagnostic"
                and platform == "button"
            ), r.key
            continue
        if r.table is Table.HOLDING and not r.options:
            low, high = r.numeric_native_bounds
            assert low <= high, r.key
            assert r.decode([r.encode_write(low)]) == low, r.key
            assert r.decode([r.encode_write(high)]) == high, r.key
        if r.options:
            assert r.device_class is None, r.key
            assert set(translations[platform][r.key]["state"]) == set(r.option_names), (
                r.key
            )
        if r.gear_limit:
            assert (
                r.writable
                and r.format is Format.U16
                and r.scale == 1
                and r.offset == 0
                and r.minimum == 1
            ), r.key
        if platform != "sensor" or r.options:
            assert r.state_class is None and r.precision is None, r.key
        elif r.state_class:
            sc = SensorStateClass(r.state_class)
            if r.device_class:
                allowed = DEVICE_CLASS_STATE_CLASSES.get(
                    SensorDeviceClass(r.device_class)
                )
                assert allowed is None or sc in allowed, r.key
        if r.device_class:
            if r.table is Table.DISCRETE:
                BinarySensorDeviceClass(r.device_class)
            elif r.table is Table.COIL:
                pytest.fail(f"Coil register should not declare device_class: {r.key}")
            else:
                assert (
                    r.unit in DEVICE_CLASS_UNITS[SensorDeviceClass(r.device_class)]
                ), r.key
                if r.writable:
                    assert (
                        r.unit
                        in NUMBER_DEVICE_CLASS_UNITS[NumberDeviceClass(r.device_class)]
                    ), r.key

    for derived_key in DERIVED_SENSOR_KEYS:
        name = translations["sensor"][derived_key]["name"]
        assert "{" not in name, derived_key
        slug = slugify(name)
        assert slug and ("sensor", slug) not in seen_slugs, (
            "sensor",
            derived_key,
            slug,
        )
        seen_slugs.add(("sensor", slug))

    alarm_t = translations["sensor"][ALARM_KEY]
    assert set(alarm_t["state_attributes"]) == {"active_alarms"}
    active_alarm_t = alarm_t["state_attributes"]["active_alarms"]["state"]
    for r in registers:
        if is_alarm(r):
            expected_name = translations[str(r.platform)][r.key]["name"]
            assert alarm_t["state"][r.key] == expected_name, r.key
            assert active_alarm_t[r.key] == expected_name, r.key

    demand_t = translations["sensor"][DEMAND_BITFIELD_KEY]
    assert set(demand_t["state_attributes"]) == {"bitmask", "active_demands"}
    assert (
        demand_t["state"]
        == demand_t["state_attributes"]["active_demands"]["state"]
        == translations["sensor"]["first_prioritised_demand"]["state"]
    )
    assert set(demand_t["state"]) == set(DEMAND_BITFIELD_BITS.values())
    for unit_key in UNIT_BITFIELD_KEYS:
        if unit_key in by_key:
            assert set(translations["sensor"][unit_key]["state_attributes"]) == {
                "bitmask",
                "active_units",
            }
    assert used_features == set(PROFILE_FEATURES[profile])


def test_no_orphan_translations_or_icons() -> None:
    by_platform: dict[str, set[str]] = {"sensor": set(DERIVED_SENSOR_KEYS)}
    all_alarms: set[str] = set()
    for profile in Profile:
        for r in load_map(profile):
            by_platform.setdefault(str(r.platform), set()).add(r.key)
            if is_alarm(r):
                all_alarms.add(r.key)

    full_translations = _load_json("translations/en.json")
    assert set(full_translations["selector"]["profile"]["options"]) == {
        p.value for p in Profile
    }
    assert set(full_translations["selector"]["installer_access"]["options"]) == {
        a.value for a in InstallerAccess
    }
    assert set(full_translations["selector"]["installed_features"]["options"]) == {
        f.value for f in Feature
    }
    assert "{version}" in full_translations["config"]["error"]["unsupported_firmware"]
    assert "endpoint_conflict" in full_translations["config"]["error"]
    assert (
        "{version}"
        in full_translations["issues"]["unsupported_firmware"]["description"]
    )
    assert set(full_translations["config"]["abort"]) == {"already_configured"}
    assert "endpoint_conflict" not in full_translations["exceptions"]

    translations = full_translations["entity"]
    assert set(translations) == set(by_platform)
    for platform, expected_keys in by_platform.items():
        assert set(translations[platform]) == expected_keys, platform

    alarm_t = translations["sensor"][ALARM_KEY]
    assert set(alarm_t["state"]) == {NO_ALARM, OTHER_ALARM, *all_alarms}
    assert alarm_t["state_attributes"]["active_alarms"]["state"] == {
        k: v for k, v in alarm_t["state"].items() if k not in (NO_ALARM, OTHER_ALARM)
    }

    icons = _load_json("icons.json")["entity"]
    for icon_platform, entries in icons.items():
        assert icon_platform in translations
        assert set(entries) <= by_platform[icon_platform], icon_platform
        for key, spec in entries.items():
            assert spec["default"].startswith("mdi:"), (icon_platform, key)
            for state_key, state_icon in spec.get("state", {}).items():
                assert state_icon.startswith("mdi:"), (icon_platform, key, state_key)
                if icon_platform in ("binary_sensor", "switch"):
                    assert state_key in ("on", "off")
                else:
                    assert state_key in translations[icon_platform][key]["state"]


def test_decoding_and_display_precision() -> None:
    domestic = {r.key: r for r in load_map(Profile.DOMESTIC)}
    mega = {r.key: r for r in load_map(Profile.MEGA)}
    assert domestic["outdoor_temperature"].decode([65036]) == -5
    assert domestic["outdoor_temperature"].decode([0, 65036], offset=1) == -5
    assert domestic["compressor_operating_hours"].decode([0, 2, 7], offset=1) == 131079
    assert domestic["electric_meter_kwh_total"].decode([0, 9, 1], offset=1) == 6554.5
    assert domestic["power_output_combined"].format is Format.S16
    assert domestic["power_consumption_combined"].format is Format.S16
    assert domestic["power_output_combined"].decode([1336]) == 13360
    assert domestic["power_output_combined"].decode([65535]) == -10
    assert domestic["operational_mode"].decode([65535]) is None
    assert domestic["comfort_wheel_setting"].device_class == "temperature"
    assert mega["comfort_wheel_setting"].decode([2250]) == 2.5
    assert mega["comfort_wheel_setting"].encode_write(2.5) == 2250
    assert mega["comfort_wheel_setting"].encode_write(-2.5) == 1750
    assert mega["comfort_wheel_setting"].device_class == "temperature_delta"
    assert mega["enabled_immersion_heater"].writable
    # Input 47 is standard tap water valve on all Domestic units, not HGW-only.
    tap_valve = domestic["tap_water_valve_position_hgw_mix_valve_position"]
    assert tap_valve.features == () and not tap_valve.enabled
    assert domestic["flow_pressure_switch_alarm"].features == ()
    assert domestic["enable_flow_switch_pressure_switch"].features == ()
    assert domestic["external_start_brine_pump_read_only"].features == (
        frozenset((Feature.PASSIVE_COOLING,)),
        frozenset((Feature.ACTIVE_COOLING,)),
    )
    # 200.0 °C means a missing sensor, but only on temperature inputs.
    assert domestic["outdoor_temperature"].decode([20000]) is None
    assert domestic["outdoor_temperature_sensor_bms"].decode([20000]) == 200.0
    # Suggested display precision matches native register resolution.
    assert domestic["control_software_version_major"].precision is None
    assert domestic["compressor_operating_hours"].precision == 0
    assert domestic["electric_meter_kwh_total"].precision == 1
    assert domestic["electric_meter_l1_0_voltage"].precision == 1
    assert domestic["electric_meter_l1_l2_voltage"].precision == 1
    assert domestic["power_output_combined"].precision == 0
    assert domestic["calculated_demand_heat"].precision == 2
    assert domestic["outdoor_temperature"].precision is None
    with pytest.raises(ValueError, match="Not a single scalar register"):
        Register("counter", Table.HOLDING, 1, Format.U32_MSW).encode_write(1)
    with pytest.raises(ValueError, match="Command is not a setting"):
        domestic["reset_all_alarms"].encode_write(True)
    with pytest.raises(ValueError, match="Unsupported value"):
        domestic["enable_tap_water"].encode_write(1)
    with pytest.raises(ValueError, match="Unsupported value"):
        domestic["outdoor_temperature"].encode_write(1)
    # IEEE-754 float dust from template arithmetic snaps, while real fractional steps fail.
    assert domestic["comfort_wheel_setting"].encode_write(15.2 + 0.1) == 1530
    assert domestic["comfort_wheel_setting"].encode_write(16.3 + 0.1) == 1640
    assert (
        domestic["outdoor_temperature_sensor_bms"].encode_write(-50.0 - 1e-13) == 60536
    )
    step10 = Register("step10", Table.HOLDING, 1, Format.U16, multiplier=10)
    assert step10.encode_write(120) == 12
    assert step10.decode([12]) == 120
    with pytest.raises(ValueError, match="Unsupported value"):
        step10.encode_write(125)
    with pytest.raises(ValueError, match="Unsupported value"):
        domestic["comfort_wheel_setting"].encode_write(15.001)
    with pytest.raises(ValueError, match="Unsupported value"):
        domestic["maximum_allowed_gear_in_heating"].encode_write(1.5)
    assert list(plan_reads(())) == []
    assert list(plan_reads((domestic["reset_all_alarms"],))) == []
    with pytest.raises(TypeError):
        domestic["operational_mode"].options[99] = "x"  # type: ignore[index]


def test_classify_errors() -> None:
    for err, expected in (
        (ModbusConnectionError("lost"), Failure.CANNOT_CONNECT),
        (ModbusTimeoutError("timeout"), Failure.CANNOT_CONNECT),
        (GatewayPathUnavailableError(), Failure.CANNOT_CONNECT),
        (GatewayTargetError(), Failure.CANNOT_CONNECT),
        (ServerDeviceBusyError(), Failure.BUSY),
        (AcknowledgeError(), Failure.BUSY),
        (IllegalDataAddressError(), Failure.REJECTED),
        (ModbusProtocolError("bad frame"), Failure.INVALID_RESPONSE),
        (ModbusDesyncError("wrong tx"), Failure.INVALID_RESPONSE),
        (InvalidResponse("short"), Failure.INVALID_RESPONSE),
    ):
        assert classify(err) is expected, type(err).__name__


def test_feature_and_or_matching() -> None:
    domestic = {r.key: r for r in load_map(Profile.DOMESTIC)}
    mega = {r.key: r for r in load_map(Profile.MEGA)}
    restrict_sec = domestic[
        "allow_current_limiter_to_restrict_secondary_heat_pump_units"
    ].features
    assert not matches_features(restrict_sec, frozenset((Feature.ELECTRIC_METER,)))
    assert not matches_features(restrict_sec, frozenset((Feature.SECONDARY_UNITS,)))
    assert matches_features(
        restrict_sec, frozenset((Feature.ELECTRIC_METER, Feature.SECONDARY_UNITS))
    )

    for key in (
        "set_point_minimum_outdoor_temp_when_cooling_is_permitted",
        "enable_outdoor_temp_dependent_for_cooling_with_mixing_valve_1",
        "enable_internal_brine_pump_to_start_when_cooling_is_active_for_mixing_valve_1",
    ):
        feats = domestic[key].features
        assert not matches_features(feats, frozenset((Feature.DISTRIBUTION_CIRCUIT_1,)))
        assert not matches_features(feats, frozenset((Feature.PASSIVE_COOLING,)))
        assert matches_features(
            feats, frozenset((Feature.DISTRIBUTION_CIRCUIT_1, Feature.PASSIVE_COOLING))
        )
        assert matches_features(
            feats, frozenset((Feature.DISTRIBUTION_CIRCUIT_1, Feature.ACTIVE_COOLING))
        )

    assert matches_features(
        mega["enable_surplus_heat_borehole_no_chiller"].features,
        frozenset((Feature.ACTIVE_COOLING,)),
    )
    assert matches_features(
        mega["enable_surplus_heat_borehole_no_chiller"].features,
        frozenset((Feature.SURPLUS_HEAT,)),
    )

    # Mega cooling dew-point sensors are gated on cooling, not heating-only room sensor.
    for key in (
        "dew_point_room",
        "humidity_room_sensor_alarm",
        "enable_dew_point_calculation",
    ):
        assert not matches_features(
            mega[key].features, frozenset((Feature.ROOM_SENSOR,))
        )
        assert matches_features(
            mega[key].features, frozenset((Feature.PASSIVE_COOLING,))
        )

    assert domestic["surplus_heat_directional_valve_position"].features == (
        frozenset((Feature.ACTIVE_COOLING,)),
    )
    assert mega["tap_water_end_tank_sensor_alarm"].features == (
        frozenset((Feature.TAP_WATER_CONTROLLER,)),
    )
    assert domestic["stop_temp_for_cooling"].enabled
    # Mega mixing valves 2..5 cooling settings require both circuit and cooling.
    for n in range(2, 6):
        circuit = Feature(f"distribution_circuit_{n}")
        for key in (
            f"desired_cooling_temperature_setpoint_mixing_valve_{n}",
            f"seasonal_cooling_temperature_outdoor_temp_mixing_valve_{n}",
            f"enable_outdoor_temp_dependent_for_cooling_with_mixing_valve_{n}",
            f"enable_dew_point_calculation_on_mixing_valve_{n}",
            f"enable_internal_brine_pump_to_start_when_cooling_is_active_for_mixing_valve_{n}",
        ):
            feats = mega[key].features
            assert not matches_features(feats, frozenset((circuit,))), key
            assert matches_features(
                feats, frozenset((circuit, Feature.PASSIVE_COOLING))
            ), key
            assert matches_features(
                feats, frozenset((circuit, Feature.ACTIVE_COOLING))
            ), key


async def test_read_firmware_rejects_out_of_range_versions() -> None:
    for invalid in ((0, 0, 0), (100, 0, 0), (17, 100, 0), (17, 1, 65535)):
        unit = AsyncMock()
        unit.read_input_registers.return_value = list(invalid)
        with pytest.raises(InvalidResponse):
            await read_firmware(unit)


def test_shared_smart_grid_mode_and_meter_categories() -> None:
    domestic = {r.key: r for r in load_map(Profile.DOMESTIC)}
    mega = {r.key: r for r in load_map(Profile.MEGA)}
    # Both manuals document input 82 as the Smart Grid mode (footnote *4).
    assert domestic["current_smart_grid_mode"] == mega["current_smart_grid_mode"]
    # Meter power and energy are everyday readings; currents are diagnostics.
    assert domestic["electric_meter_l1_power"].category is None
    assert domestic["electric_meter_kwh_total"].category is None
    assert domestic["electric_meter_l1_current"].category == "diagnostic"

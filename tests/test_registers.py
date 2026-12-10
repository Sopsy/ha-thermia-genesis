"""Validate the bundled Thermia documents' register definitions."""

import json
from collections.abc import Callable
from functools import cache
from typing import Any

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
from yaml.nodes import MappingNode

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
)

_FIELD_VALIDATORS: dict[str, Callable[[Any], bool]] = {
    **dict.fromkeys(("address", "scale", "multiplier", "offset"), is_int),
    **dict.fromkeys(
        (
            "installer",
            "enabled",
            "writable",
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
    by_key = {r.key: r for r in registers}
    full_translations = _load_json("translations/en.json")
    assert set(full_translations["selector"]["installed_features"]["options"]) == {
        f.value for f in Feature
    }
    translations = full_translations["entity"]
    occupied: set[tuple[Table, int]] = set()
    used_features: set[Feature] = set()

    for r in registers:
        addrs = {(r.table, a) for a in r.addresses}
        assert occupied.isdisjoint(addrs), r.key
        occupied.update(addrs)
        used_features.update(r.features)
        assert r.table.is_bit == (r.format is Format.BIT), r.key
        assert 0 <= r.address <= 65536 - r.format.width, r.key
        assert r.scale > 0, r.key
        assert not r.installer or not r.enabled, r.key
        assert r.category != "config" or r.writable, r.key
        if r.options:
            assert r.format is Format.U16 and r.scale == 1 and r.offset == 0, r.key
        if r.offset:
            assert r.format in (Format.U16, Format.S16), r.key
        if r.table is Table.HOLDING and r.unit == "%":
            assert (
                r.format is Format.U16 and r.offset == 0 and 100 * r.scale <= 65535
            ), r.key
        if r.writable:
            assert r.format.width == 1, r.key

        platform = str(r.platform)
        assert r.key in translations[platform], (platform, r.key)
        name = translations[platform][r.key]["name"]
        if x_key := r.curve_x_key:
            assert platform == "number", r.key
            assert by_key[x_key].device_class == "temperature", x_key
            assert name.count("{outdoor_temperature}") == 1, r.key
        else:
            assert "{" not in name, r.key

        if r.command:
            assert r.table is Table.COIL and r.writable and platform == "button", r.key
            continue
        if r.options:
            assert r.device_class is None, r.key
            assert set(translations[platform][r.key]["state"]) == set(r.option_names), (
                r.key
            )
        if r.gear_limit:
            assert r.writable and r.minimum == 1, r.key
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
            if r.table.is_bit:
                BinarySensorDeviceClass(r.device_class)
            elif not r.options:
                assert (
                    r.unit in DEVICE_CLASS_UNITS[SensorDeviceClass(r.device_class)]
                ), r.key
                if r.writable:
                    assert (
                        r.unit
                        in NUMBER_DEVICE_CLASS_UNITS[NumberDeviceClass(r.device_class)]
                    ), r.key

    for derived_key in DERIVED_SENSOR_KEYS:
        assert translations["sensor"][derived_key]["name"]

    alarm_t = translations["sensor"][ALARM_KEY]
    assert set(alarm_t["state_attributes"]) == {"active_alarms"}
    for r in registers:
        if is_alarm(r):
            assert (
                alarm_t["state"][r.key] == translations[str(r.platform)][r.key]["name"]
            ), r.key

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

    for icon_platform, mapping in _load_json("icons.json")["entity"].items():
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
    domestic = {r.key: r for r in load_map(Profile.DOMESTIC)}
    mega = {r.key: r for r in load_map(Profile.MEGA)}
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
    domestic = {r.key: r for r in load_map(Profile.DOMESTIC)}
    mega = {r.key: r for r in load_map(Profile.MEGA)}
    # Both manuals document input 82 as the Smart Grid mode (footnote *4).
    assert domestic["current_smart_grid_mode"] == mega["current_smart_grid_mode"]
    # Meter power and energy are everyday readings; currents are diagnostics.
    assert domestic["electric_meter_l1_power"].category is None
    assert domestic["electric_meter_kwh_total"].category is None
    assert domestic["electric_meter_l1_current"].category == "diagnostic"

"""Exercise entity setup, diagnostics, derived COP/energy, alarms, bitfields, and curves."""

import logging
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from homeassistant.components.diagnostics import REDACTED
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_HOST,
    CONF_PORT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.icon import async_get_icons
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from custom_components.thermia_genesis.config_flow import DEFAULT_TITLE
from custom_components.thermia_genesis.const import (
    CONF_ALLOW_WRITES,
    CONF_FEATURES,
    CONF_INSTALLER_ACCESS,
    CONF_PROFILE,
    DOMAIN,
    Feature,
    InstallerAccess,
    Profile,
)
from custom_components.thermia_genesis.coordinator import GenesisData, cop_store
from custom_components.thermia_genesis.derived import (
    DERIVED_SENSOR_KEYS,
    AlarmSnapshot,
    CopEnergy,
)
from custom_components.thermia_genesis.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.thermia_genesis.registers import OPERATIONAL_MODE_KEY
from custom_components.thermia_genesis.sensor import GenesisSensor
from tests.conftest import (
    COORDINATOR_LOGGER,
    UNREACHABLE,
    Controller,
    configure,
    frozen_clock,
    setup_rig,
)


async def test_setup_poll_and_reconfigure(
    hass: HomeAssistant, controller: Controller, caplog: pytest.LogCaptureFixture
) -> None:
    rig = await setup_rig(hass, controller)
    assert rig.entry.title == DEFAULT_TITLE == "Thermia Genesis"
    assert rig.entry.unique_id is None
    assert rig.entry_state() is ConfigEntryState.LOADED
    assert rig.coord.update_interval == timedelta(seconds=15)
    assert isinstance(rig.coord.data, GenesisData)
    values = rig.coord.data.values
    assert values["outdoor_temperature"] == -5
    assert values[OPERATIONAL_MODE_KEY] == "auto"
    assert values["tap_water_weighted_temperature"] == 0
    assert values["brine_in_temperature"] == 0
    assert values["condenser_out_temperature"] == 0
    assert "control_software_version_major" not in values
    assert values["alarm"] == "none"
    assert rig.coord.data.alarms == AlarmSnapshot()
    for key in (
        "fixed_system_supply_set_point",
        "electric_meter_l1_power",
        "discharge_pipe_temperature",
        "system_return_line_temperature",
        "cop_30_day_heat",
        "cop_daily_cooling",
    ):
        assert key not in values
    assert all(fn in (1, 2, 3, 4) for fn, *_ in controller.requests)
    assert all(
        count <= (2000 if fn in (1, 2) else 125) for fn, _, count in controller.requests
    )
    assert len(controller.requests) < len(values)

    assert rig.eid("sensor", "electric_meter_l1_power") is None
    assert rig.reg("sensor", "brine_in_temperature").entity_category == "diagnostic"
    assert (
        rig.state("sensor", "brine_in_temperature").attributes["state_class"]
        == "measurement"
    )
    assert rig.reg("sensor", "power_output_combined").entity_category is None
    assert rig.reg("sensor", "discharge_pipe_temperature").disabled
    assert rig.state("sensor", "alarm").state == "none"
    class_a = rig.reg("binary_sensor", "alarm_active_class_a")
    assert class_a.disabled and class_a.original_device_class == "problem"

    # Settings are controls even while writes are disabled.
    mode_id = rig.req("select", OPERATIONAL_MODE_KEY)
    assert rig.eid("sensor", OPERATIONAL_MODE_KEY) is None
    assert rig.eid("sensor", "comfort_wheel_setting") is None
    assert rig.state("select", OPERATIONAL_MODE_KEY).state == "auto"
    assert not rig.coord.allow_writes

    icons = (await async_get_icons(hass, "entity", [DOMAIN]))[DOMAIN]
    assert icons["number"]["comfort_wheel_setting"]["default"] == "mdi:thermostat"
    assert icons["binary_sensor"]["compressor_control_signal"] == {
        "default": "mdi:heat-pump",
        "state": {"off": "mdi:heat-pump-outline"},
    }
    assert (
        icons["sensor"]["first_prioritised_demand"]["state"]["heat"] == "mdi:radiator"
    )
    assert "alarm_active_class_a" not in icons["binary_sensor"]
    assert "icon" not in rig.state("number", "comfort_wheel_setting").attributes

    device = rig.device()
    assert device.name == rig.entry.title and device.sw_version == "17.1.11"

    assert rig.state("binary_sensor", "compressor_control_signal").state == "off"
    caplog.set_level(logging.INFO, logger=COORDINATOR_LOGGER)
    controller.fail_code = UNREACHABLE
    await rig.refresh()
    assert (
        rig.state("binary_sensor", "compressor_control_signal").state
        == STATE_UNAVAILABLE
    )
    await rig.refresh()
    controller.fail_code = None
    await rig.refresh()
    assert rig.state("binary_sensor", "compressor_control_signal").state == "off"
    await rig.refresh()
    records = [r for r in caplog.records if r.name == COORDINATOR_LOGGER]
    messages = [r.message for r in records]
    assert sum("is unavailable" in m for m in messages) == 1
    assert messages.count(f"Fetching {DOMAIN} data recovered") == 1
    assert all(r.levelno < logging.WARNING for r in records)
    controller.fail_code = UNREACHABLE
    controller.requests.clear()
    assert (await configure(hass, controller))["reason"] == "already_configured"
    assert not controller.requests
    controller.fail_code = None

    await rig.set_options("view_only", True)
    assert rig.eid("sensor", "fixed_system_supply_set_point") is None
    setting = rig.reg("number", "fixed_system_supply_set_point")
    assert setting.disabled and setting.entity_category == "config"
    assert "fixed_system_supply_set_point" not in rig.coord.data.values
    assert rig.coord.allow_writes
    assert rig.coord.installer_access is InstallerAccess.VIEW_ONLY

    assert (await rig.reconfigure(controller.port, Profile.MEGA))["reason"] == (
        "reconfigure_successful"
    )
    assert rig.coord.profile is Profile.MEGA
    assert not rig.entry.options[CONF_ALLOW_WRITES] and not rig.coord.allow_writes
    assert rig.entry.title == DEFAULT_TITLE
    assert rig.eid("select", OPERATIONAL_MODE_KEY) == mode_id

    diagnostics = await async_get_config_entry_diagnostics(hass, rig.entry)
    assert "127.0.0.1" not in str(diagnostics)
    assert str(controller.port) not in str(diagnostics)
    assert diagnostics["entry"] == {
        "data": {CONF_HOST: REDACTED, CONF_PORT: REDACTED, CONF_PROFILE: Profile.MEGA},
        "options": {
            CONF_ALLOW_WRITES: False,
            CONF_FEATURES: [],
            CONF_INSTALLER_ACCESS: "view_only",
        },
    }
    assert diagnostics["profile"] == Profile.MEGA
    assert diagnostics["firmware"] == "17.1.11"
    assert diagnostics["installer_access"] == "view_only"
    assert diagnostics["writes_enabled"] is False
    assert diagnostics["poll_succeeded"] is True
    assert diagnostics["unsupported_registers"] == []
    assert diagnostics["registers"] == sorted(r.key for r in rig.coord.registers)
    readings = rig.coord.data.values
    assert diagnostics["readings"] == dict(sorted(readings.items()))
    polled = diagnostics["polled_registers"]
    assert isinstance(polled, list) and set(polled).isdisjoint(DERIVED_SENSOR_KEYS)
    assert diagnostics["alarms"] == {"alarms": (), "summaries": ()}
    assert "cop_30_day_heat" not in readings and "cop_daily_cooling" not in readings

    # Reconfiguring Mega -> Domestic prunes Mega-only features.
    await rig.set_options(
        "view_only", False, (Feature.POOL, Feature.TAP_WATER_CONTROLLER)
    )
    assert (await rig.reconfigure(controller.port, Profile.DOMESTIC))["reason"] == (
        "reconfigure_successful"
    )
    assert rig.entry.options[CONF_FEATURES] == [Feature.POOL]
    assert await hass.config_entries.async_unload(rig.entry.entry_id)


async def test_standby_consumption_and_energy_store_lifecycle(
    hass: HomeAssistant, controller: Controller
) -> None:
    with frozen_clock() as clock:
        controller.inputs = {1: 98, 157: 0, 158: 360}  # standby, 3600 W consumed
        rig = await setup_rig(hass, controller)
        store_path = Path(
            hass.config.path(".storage", f"{DOMAIN}.energy.{rig.entry.entry_id}")
        )
        clock.return_value += timedelta(seconds=30)
        await rig.refresh()

        assert float(rig.state("sensor", "consumed_electricity_combined").state) == 0.03
        assert rig.coord.cop.totals["combined"].consumed == pytest.approx(0.03)
        for mode in ("heat", "cooling", "hot_water", "pool"):
            assert rig.coord.cop.totals[mode] == CopEnergy()
        assert float(rig.state("sensor", "cop_daily_combined").state) == 0.0
        assert rig.state("sensor", "cop_daily_heat").state == STATE_UNKNOWN

        coord = rig.coord
        assert coord._cop_unsaved
        assert not await hass.async_add_executor_job(store_path.exists)
        assert await hass.config_entries.async_unload(rig.entry.entry_id)
        assert not coord._cop_unsaved
        assert await hass.async_add_executor_job(store_path.exists)
        stored = await cop_store(hass, rig.entry.entry_id).async_load()
        assert stored is not None and set(stored) == {"days", "totals"}
        assert list(stored["days"]) == ["2026-12-10"]
        assert list(stored["days"]["2026-12-10"]) == ["combined"]
        assert list(stored["totals"]) == ["combined"]
        assert stored["totals"]["combined"] == pytest.approx([0.0, 0.03, 0.0])

        assert await hass.config_entries.async_setup(rig.entry.entry_id)
        await hass.async_block_till_done()
        assert float(rig.state("sensor", "consumed_electricity_combined").state) == 0.03

    assert await hass.config_entries.async_remove(rig.entry.entry_id) == {
        "require_restart": False
    }
    assert not await hass.async_add_executor_job(store_path.exists)
    assert await cop_store(hass, rig.entry.entry_id).async_load() is None


async def test_cop_dependency_polling_and_rejected_power_register(
    hass: HomeAssistant, controller: Controller
) -> None:
    with frozen_clock():
        controller.inputs = {1: 4, 157: 600, 158: 150}
        rig = await setup_rig(hass, controller)

        for power_key, watts in (
            ("power_output_combined", 6000),
            ("power_output_heat", 6000),
            ("power_output_hot_water", 0),
            ("power_consumption_combined", 1500),
            ("power_consumption_heat", 1500),
            ("natural_source_power_combined", 4500),
        ):
            state = rig.state("sensor", power_key)
            assert state.attributes["unit_of_measurement"] == "W", power_key
            assert float(state.state) == watts, power_key
        assert rig.reg("sensor", "natural_source_power_heat").disabled
        assert rig.eid("sensor", "cop_daily_cooling") is None
        assert rig.eid("sensor", "cop_daily_pool") is None

        # Disabling all default-enabled COP/energy/power/demand entities invalidates the
        # cached loaded _PollPlan live (without reload) and stops polling them.
        await rig.refresh()
        coord_before_disable = rig.coord
        assert coord_before_disable._poll_plan is not None
        await rig.set_disabled(
            (
                ("sensor", k)
                for k in (
                    "first_prioritised_demand",
                    "power_output_combined",
                    "power_consumption_combined",
                    "cop_real_time",
                    "cop_daily_heat",
                    "cop_daily_hot_water",
                    "cop_daily_combined",
                    "delivered_energy_combined",
                    "consumed_electricity_combined",
                    "natural_source_energy_combined",
                    "natural_source_power_combined",
                    "power_output_heat",
                    "power_output_hot_water",
                    "power_consumption_heat",
                    "power_consumption_hot_water",
                )
            ),
            er.RegistryEntryDisabler.USER,
        )
        assert rig.coord is coord_before_disable
        assert "power_output_combined" not in rig.coord.data.values

        # Enabling only cop_real_time polls power without pulling in first_prioritised_demand.
        await rig.set_disabled((("sensor", "cop_real_time"),))
        assert float(rig.state("sensor", "cop_real_time").state) == 4.0
        assert "first_prioritised_demand" not in rig.coord.data.values

        # Enabling natural source power, monthly COP, or per-mode energy pulls in demand/power.
        derived_keys = (
            "natural_source_power_combined",
            "cop_30_day_heat",
            "delivered_energy_heat",
        )
        await rig.set_disabled(("sensor", k) for k in derived_keys)
        assert float(rig.state("sensor", "natural_source_power_combined").state) == 4500
        assert rig.state("sensor", "cop_30_day_heat").state == STATE_UNKNOWN
        assert float(rig.state("sensor", "delivered_energy_heat").state) == 0.0

        # Rejecting only first_prioritised_demand keeps cop_real_time working while
        # demand-dependent derived sensors become unavailable.
        controller.rejected = {(4, 1)}
        assert await rig.reload()
        assert float(rig.state("sensor", "cop_real_time").state) == 4.0
        assert all(
            rig.state("sensor", k).state == STATE_UNAVAILABLE for k in derived_keys
        )

        # Rejecting a required power register marks all derived sensors unavailable.
        controller.rejected = {(4, 157)}
        assert await rig.reload()
        assert rig.state("sensor", "cop_real_time").state == STATE_UNAVAILABLE
        assert all(
            rig.state("sensor", k).state == STATE_UNAVAILABLE for k in derived_keys
        )


async def test_percent_and_gear_number_bounds_bitfields_and_safety_alarm(
    hass: HomeAssistant, controller: Controller
) -> None:
    controller.available_gears = 900
    controller.inputs = {2: 0b1100, 153: 0b0101, 162: 0b0010}
    controller.holdings = {27: 6, 79: 8550}
    rig = await setup_rig(
        hass,
        controller,
        Profile.MEGA,
        (Feature.SECONDARY_UNITS, Feature.REFRIGERANT_SAFETY),
    )
    await rig.set_options("read_write", True)

    pump_key = "condenser_pump_highest_allowed_speed"
    gear_key = "maximum_allowed_gear_in_heating"
    demands_key = "currently_running_all_running_demands_bit_field"
    legacy_key = "legacy_heat_pump_compressor_running_bit_field"
    sec_key = "primary_unit_alarm_class_a_alarm_detected_on_the_genesis_secondary_heat_pump_unit"
    await rig.set_disabled(
        (
            ("number", pump_key),
            ("number", gear_key),
            ("sensor", demands_key),
            ("sensor", legacy_key),
            ("sensor", sec_key),
        )
    )

    # 1. Tightened 0-100 % bounds and live gear max_value.
    pump = rig.state("number", pump_key)
    assert (
        float(pump.state),
        pump.attributes["min"],
        pump.attributes["max"],
        pump.attributes["step"],
        pump.attributes["unit_of_measurement"],
    ) == (85.5, 0.0, 100.0, 0.01, "%")
    with pytest.raises(ServiceValidationError):
        await rig.call("number", "set_value", pump_key, value=100.5)

    gear = rig.state("number", gear_key)
    assert (float(gear.state), gear.attributes["min"], gear.attributes["max"]) == (
        6.0,
        1.0,
        9.0,
    )
    with pytest.raises(ServiceValidationError):
        await rig.call("number", "set_value", gear_key, value=10)

    controller.available_gears = 1000
    await rig.refresh()
    assert rig.state("number", gear_key).attributes["max"] == 10.0

    for invalid_gears in (0, 950):
        controller.available_gears = invalid_gears
        await rig.refresh()
        assert rig.coord.available_gears is None
        assert rig.state("number", gear_key).attributes["max"] == 65535.0

    # 2. Active demands & unit bitfields.
    demands = rig.state("sensor", demands_key)
    assert demands.state == "hot_water"
    assert demands.attributes["device_class"] == "enum"
    assert demands.attributes["options"][:4] == [
        "manual_operation",
        "defrost",
        "hot_water",
        "heat",
    ]
    assert demands.attributes["bitmask"] == 12
    assert demands.attributes["active_demands"] == ["hot_water", "heat"]

    legacy = rig.state("sensor", legacy_key)
    assert legacy.state == "2" and legacy.attributes["bitmask"] == 5
    assert legacy.attributes["active_units"] == [1, 3]

    sec = rig.state("sensor", sec_key)
    assert sec.state == "1" and sec.attributes["bitmask"] == 2
    assert sec.attributes["active_units"] == [2]

    controller.inputs = {2: 0b1_0000_1000, 153: 0, 162: 0}
    await rig.refresh()
    assert rig.state("sensor", demands_key).state == "heat"
    assert rig.state("sensor", demands_key).attributes["active_demands"] == ["heat"]

    controller.inputs = {2: 0, 153: 0, 162: 0}
    await rig.refresh()
    assert rig.state("sensor", demands_key).state == STATE_UNKNOWN
    assert rig.state("sensor", demands_key).attributes["active_demands"] == []
    assert rig.state("sensor", legacy_key).state == "0"
    assert rig.state("sensor", legacy_key).attributes["active_units"] == []

    # 3. Alarm sensor polls disabled safety sensors even without summary/class alarms.
    leak = rig.reg("binary_sensor", "refrigerant_leakage_detected")
    assert leak.disabled and leak.original_device_class == "safety"
    assert rig.state("sensor", "alarm").state == "none"

    controller.discretes = {251: True}
    await rig.refresh()
    alarm = rig.state("sensor", "alarm")
    assert alarm.state == "refrigerant_leakage_detected"
    assert alarm.attributes["active_alarms"] == ["refrigerant_leakage_detected"]


async def test_heat_curve_setpoints_name_their_outdoor_temperature(
    hass: HomeAssistant, controller: Controller
) -> None:
    points = (1700, 1000, 500, 0, -500, -1000, -1500)
    controller.inputs = {20 + i: v & 0xFFFF for i, v in enumerate(points)}
    rig = await setup_rig(hass, controller, features=(Feature.DISTRIBUTION_CIRCUIT_1,))
    y1 = "set_point_curve_y_coordinate_1_mix_valve_1_highest_outdoor_temperature"
    y5 = "set_point_curve_y_coordinate_5_mix_valve_1"
    assert (
        rig.req("number", y1)
        == "number.thermia_genesis_mixing_valve_1_curve_y1_setpoint"
    )
    assert (
        rig.req("number", y5)
        == "number.thermia_genesis_mixing_valve_1_curve_y5_setpoint"
    )
    await rig.set_disabled((("number", y1), ("number", y5)))

    def fname(key: str) -> str:
        return str(rig.state("number", key).attributes["friendly_name"])

    assert fname(y1) == "Thermia Genesis Mixing valve 1 curve Y1 setpoint (17 °C)"
    assert fname(y5) == "Thermia Genesis Mixing valve 1 curve Y5 setpoint (-5 °C)"
    assert (
        rig.reg("number", y5).original_name
        == "Mixing valve 1 curve Y5 setpoint (-5 °C)"
    )
    assert rig.reg("sensor", "heat_curve_x_coordinate_5").disabled

    controller.inputs[24] = -750 & 0xFFFF
    await rig.refresh(clear=True)
    assert controller.polled(4, 24)
    assert fname(y5) == "Thermia Genesis Mixing valve 1 curve Y5 setpoint (-7.5 °C)"
    assert (
        rig.reg("number", y5).original_name
        == "Mixing valve 1 curve Y5 setpoint (-7.5 °C)"
    )

    # Updating Y5's setpoint alone updates its value without rebuilding its name.
    controller.holdings[113] = 4150
    await rig.refresh()
    assert float(rig.state("number", y5).state) == 41.5
    assert fname(y5) == "Thermia Genesis Mixing valve 1 curve Y5 setpoint (-7.5 °C)"

    controller.rejected = {(4, 24)}
    assert await rig.reload()
    assert fname(y5) == "Thermia Genesis Mixing valve 1 curve Y5 setpoint (X5)"
    assert fname(y1) == "Thermia Genesis Mixing valve 1 curve Y1 setpoint (17 °C)"

    hass.config.units = US_CUSTOMARY_SYSTEM
    controller.rejected = set()
    assert await rig.reload()
    assert fname(y1) == "Thermia Genesis Mixing valve 1 curve Y1 setpoint (62.6 °F)"
    assert fname(y5) == "Thermia Genesis Mixing valve 1 curve Y5 setpoint (18.5 °F)"


async def test_secondary_specific_alarms_precede_combined_summaries(
    hass: HomeAssistant, controller: Controller
) -> None:
    rig = await setup_rig(hass, controller, Profile.MEGA, (Feature.SECONDARY_UNITS,))

    # Combined Class D (160) alongside specific Class A on secondary (162).
    controller.discretes = {3: True, 66: True}
    controller.inputs = {160: 0b0010, 162: 0b0010}
    await rig.refresh()
    alarm = rig.state("sensor", "alarm")
    assert alarm.state == (
        "primary_unit_alarm_class_a_alarm_detected_on_the_genesis_secondary_heat_pump_unit"
    )
    assert alarm.attributes["active_alarms"] == [
        "primary_unit_alarm_class_a_alarm_detected_on_the_genesis_secondary_heat_pump_unit",
        "primary_unit_alarm_the_combined_output_of_all_class_d_alarms",
    ]

    # Combined legacy (154) and Class E (170) alongside specific card comm loss (173).
    controller.discretes = {4: True, 66: True}
    controller.inputs = {154: 0b0001, 170: 0b0001, 173: 0b0001}
    await rig.refresh()
    assert rig.state("sensor", "alarm").state == (
        "primary_unit_alarm_the_primary_unit_can_not_communicate_with_the_corresponding_expansion_card_for_the_legacy_heat_pump"
    )

    # Combined Class D alone still serves as fallback.
    controller.discretes = {3: True, 66: True}
    controller.inputs = {160: 0b0010}
    await rig.refresh()
    assert rig.state("sensor", "alarm").state == (
        "primary_unit_alarm_the_combined_output_of_all_class_d_alarms"
    )


async def test_feature_and_gating_and_mega_comfort_wheel(
    hass: HomeAssistant, controller: Controller
) -> None:
    rig = await setup_rig(hass, controller, Profile.DOMESTIC, (Feature.ELECTRIC_METER,))
    await rig.set_options("view_only", False, (Feature.ELECTRIC_METER,))
    restrict_sec = "allow_current_limiter_to_restrict_secondary_heat_pump_units"
    mv1_cool = "set_point_for_supply_line_temp_passive_cooling_with_mixing_valve_1"
    assert rig.eid("switch", restrict_sec) is None
    assert rig.eid("number", mv1_cool) is None

    # Selecting only one side of an AND requirement keeps the entity hidden.
    await rig.set_options(
        "view_only",
        False,
        (Feature.SECONDARY_UNITS, Feature.PASSIVE_COOLING),
    )
    assert rig.eid("switch", restrict_sec) is None
    assert rig.eid("number", mv1_cool) is None

    # Selecting both features exposes the intersection entities.
    await rig.set_options(
        "view_only",
        False,
        (
            Feature.ELECTRIC_METER,
            Feature.SECONDARY_UNITS,
            Feature.DISTRIBUTION_CIRCUIT_1,
            Feature.PASSIVE_COOLING,
        ),
    )
    assert rig.eid("switch", restrict_sec) is not None
    assert rig.eid("number", mv1_cool) is not None

    # Mega: room_sensor alone does not expose cooling dew-point; comfort wheel is delta.
    controller.holdings = {5: 2250}
    assert (await rig.reconfigure(controller.port, Profile.MEGA))["reason"] == (
        "reconfigure_successful"
    )
    await rig.set_options("view_only", False, (Feature.ROOM_SENSOR,))
    assert rig.eid("sensor", "dew_point_room") is None
    assert rig.eid("binary_sensor", "humidity_room_sensor_alarm") is None
    assert rig.eid("switch", "enable_dew_point_calculation") is None
    comfort = rig.state("number", "comfort_wheel_setting")
    assert comfort.attributes["device_class"] == "temperature_delta"
    assert comfort.attributes["unit_of_measurement"] == "K"
    assert float(comfort.state) == 2.5


async def test_sensor_sentinel_unrecorded_bitmask_and_cop_failed_poll_reset(
    hass: HomeAssistant, controller: Controller
) -> None:
    assert GenesisSensor._unrecorded_attributes == frozenset({"bitmask"})
    with frozen_clock() as clock:
        controller.outdoor_temperature = 20000  # 200.0 °C missing-sensor sentinel
        controller.inputs = {1: 4, 157: 600, 158: 150}
        rig = await setup_rig(hass, controller)
        assert rig.state("sensor", "outdoor_temperature").state == STATE_UNKNOWN

        # A failed poll resets CopTracker's previous sample so outage gaps aren't integrated.
        clock.return_value += timedelta(seconds=10)
        controller.fail_code = UNREACHABLE
        await rig.refresh()
        controller.fail_code = None
        clock.return_value += timedelta(seconds=10)
        await rig.refresh()
        assert rig.coord.cop.totals["heat"].delivered == 0.0


async def test_discrete_alarm_detail_polling_priority_and_disabling_alarm(
    hass: HomeAssistant, controller: Controller
) -> None:
    controller.rejected = {(4, 13)}
    rig = await setup_rig(hass, controller, Profile.MEGA, (Feature.SECONDARY_UNITS,))
    await rig.refresh(clear=True)
    # No alarm raised: only the single summary/base discrete read runs, no detail poll.
    assert [r for r in controller.requests if r[0] == 2] == [(2, 0, 221)]
    assert not controller.polled(4, 162)
    assert rig.state("sensor", "alarm").state == "none"

    # Raising summary + disabled discretes + secondary bitfield triggers detail polling;
    # discrete alarms precede secondary bitfields by address without leaking into values.
    controller.discretes = {0: True, 9: True, 13: True}
    controller.inputs = {162: 0b0010}
    await rig.refresh(clear=True)
    assert len([r for r in controller.requests if r[0] == 2]) == 2
    assert controller.polled(4, 162)
    alarm = rig.state("sensor", "alarm")
    expected_alarms = [
        "high_pressure_switch_alarm",
        "discharge_pipe_sensor_alarm",
        "primary_unit_alarm_class_a_alarm_detected_on_the_genesis_secondary_heat_pump_unit",
    ]
    assert alarm.state == "high_pressure_switch_alarm"
    assert alarm.attributes["active_alarms"] == expected_alarms
    assert "high_pressure_switch_alarm" not in rig.coord.data.values
    assert "discharge_pipe_sensor_alarm" not in rig.coord.data.values

    diagnostics = await async_get_config_entry_diagnostics(hass, rig.entry)
    assert diagnostics["unsupported_registers"] == ["outdoor_temperature"]
    assert diagnostics["alarms"] == {
        "alarms": tuple(expected_alarms),
        "summaries": ("alarm_active_class_a",),
    }

    # Clearing alarms stops detail polling of disabled discretes and secondary alarms.
    controller.discretes = {}
    controller.inputs = {}
    await rig.refresh(clear=True)
    assert rig.state("sensor", "alarm").state == "none"
    assert [r for r in controller.requests if r[0] == 2] == [(2, 0, 221)]
    assert not controller.polled(4, 162)

    # A rejected disabled detail-alarm address is recorded unsupported without dropping
    # other active alarms.
    controller.rejected = {(4, 13), (2, 13)}
    controller.discretes = {0: True, 9: True, 13: True}
    controller.inputs = {162: 0b0010}
    await rig.refresh(clear=True)
    assert "discharge_pipe_sensor_alarm" in rig.coord.unsupported_registers
    assert rig.state("sensor", "alarm").state == "high_pressure_switch_alarm"
    assert rig.state("sensor", "alarm").attributes["active_alarms"] == [
        "high_pressure_switch_alarm",
        "primary_unit_alarm_class_a_alarm_detected_on_the_genesis_secondary_heat_pump_unit",
    ]
    controller.rejected = set()

    # Disabling sensor.alarm invalidates _PollPlan live, stops polling summary bits,
    # and skips detail polls even when an enabled discrete alarm is raised.
    await rig.set_disabled((("binary_sensor", "external_alarm_input"),))
    await rig.refresh()
    assert rig.coord._poll_plan is not None and rig.coord._poll_plan.poll_alarm
    await rig.set_disabled((("sensor", "alarm"),), er.RegistryEntryDisabler.USER)
    controller.discretes = {0: True, 9: True, 202: True}
    controller.inputs = {162: 0b0010}
    await rig.refresh(clear=True)
    assert rig.state("binary_sensor", "external_alarm_input").state == "on"
    assert [r for r in controller.requests if r[0] == 2] == [(2, 199, 22)]
    assert not controller.polled(2, 0)
    assert not controller.polled(2, 66)
    assert not controller.polled(2, 9)
    assert not controller.polled(4, 162)


async def test_unchanged_entities_skip_state_writes_and_rename_in_place(
    hass: HomeAssistant, controller: Controller
) -> None:
    rig = await setup_rig(hass, controller)
    await rig.set_disabled((("button", "reset_all_alarms"),))
    # Changing only outdoor_temperature invokes _async_write_ha_state for that entity alone.
    written: list[str] = []
    orig_write = Entity._async_write_ha_state

    def spy_write(self: Entity) -> None:
        written.append(self.entity_id)
        orig_write(self)

    outdoor_id = rig.req("sensor", "outdoor_temperature")
    with patch.object(Entity, "_async_write_ha_state", spy_write):
        controller.outdoor_temperature = 65000
        await rig.refresh()
    assert written == [outdoor_id]

    # Renaming an entity_id moves it in place without unsubscribing or rebuilding _poll_plan.
    plan_before = rig.coord._poll_plan
    assert plan_before is not None
    renamed_id = "sensor.thermia_outside_renamed"
    er.async_get(hass).async_update_entity(outdoor_id, new_entity_id=renamed_id)
    await hass.async_block_till_done()
    assert rig.coord._poll_plan is plan_before
    assert hass.states.get(outdoor_id) is None
    assert hass.states.get(renamed_id) is not None

    written.clear()
    with patch.object(Entity, "_async_write_ha_state", spy_write):
        controller.outdoor_temperature = 64900
        await rig.refresh()
    assert written == [renamed_id]

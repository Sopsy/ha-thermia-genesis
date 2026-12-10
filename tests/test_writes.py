"""Exercise guarded Modbus writes, readback verification, commands, and unit scaling."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.icon import async_get_icons
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from modbus_connection import ModbusConnectionError, ServerDeviceFailureError

from custom_components.thermia_genesis.const import DOMAIN, Feature, Profile
from custom_components.thermia_genesis.coordinator import BUSY_RETRY_AFTER, GenesisData
from custom_components.thermia_genesis.registers import (
    OPERATIONAL_MODE_KEY,
    InvalidResponse,
)
from tests.conftest import BUSY, UNREACHABLE, Controller, raises_key, setup_rig


async def test_write_preflight_and_readback(
    hass: HomeAssistant, controller: Controller
) -> None:
    controller.firmware = (17, 1, 0)
    rig = await setup_rig(hass, controller)
    controller.requests.clear()
    with raises_key(ServiceValidationError, "writes_disabled"):
        await rig.call("select", "select_option", OPERATIONAL_MODE_KEY, option="off")
    assert not controller.requests

    await rig.set_options("read_write", True)
    controller.requests.clear()
    with raises_key(ServiceValidationError, "invalid_value"):
        await rig.write(OPERATIONAL_MODE_KEY, "4")
    assert not controller.requests
    controller.outdoor_temperature = 65536 - 700
    await rig.call("select", "select_option", OPERATIONAL_MODE_KEY, option="standby")
    assert rig.coord.data.values["outdoor_temperature"] == -7
    controller.assert_write_requests([(3, 0, 1), (6, 0, 2), (3, 0, 1)])
    assert rig.state("select", OPERATIONAL_MODE_KEY).state == "standby"

    # An unchanged value is neither written nor followed by a refresh.
    controller.requests.clear()
    with patch.object(rig.coord, "async_request_refresh") as refresh:
        await rig.write(OPERATIONAL_MODE_KEY, "standby")
    refresh.assert_not_awaited()
    assert controller.requests == [(3, 0, 1)]

    # When the controller changed externally, a matching write syncs HA without writing.
    controller.mode = 3
    controller.requests.clear()
    with patch.object(rig.coord, "async_request_refresh") as refresh:
        await rig.call("select", "select_option", OPERATIONAL_MODE_KEY, option="auto")
    refresh.assert_not_awaited()
    assert controller.requests == [(3, 0, 1)]
    assert rig.state("select", OPERATIONAL_MODE_KEY).state == "auto"
    await rig.call("select", "select_option", OPERATIONAL_MODE_KEY, option="standby")

    # A select reading back a different valid option fails readback_failed.
    controller.write_transform = lambda addr, val: 3 if addr == 0 else val
    with (
        patch.object(rig.coord, "async_request_refresh") as refresh,
        raises_key(HomeAssistantError, "readback_failed"),
    ):
        await rig.call("select", "select_option", OPERATIONAL_MODE_KEY, option="off")
    await hass.async_block_till_done(wait_background_tasks=True)
    refresh.assert_awaited_once()
    controller.write_transform = None
    controller.mode = 2
    await rig.refresh()

    # Undocumented enum code on the wire does not lock out writing a valid option.
    controller.mode = 7
    controller.requests.clear()
    await rig.write(OPERATIONAL_MODE_KEY, "auto")
    controller.assert_write_requests([(3, 0, 1), (6, 0, 3), (3, 0, 1)])
    assert rig.state("select", OPERATIONAL_MODE_KEY).state == "auto"
    controller.mode = 2
    await rig.refresh()
    assert rig.coord.data.values[OPERATIONAL_MODE_KEY] == "standby"

    # A failed pre-write read neither claims write_failed nor clears the state.
    controller.fail_code = UNREACHABLE
    controller.requests.clear()
    with raises_key(HomeAssistantError, "cannot_connect"):
        await rig.write(OPERATIONAL_MODE_KEY, "auto")
    assert controller.requests == [(3, 0, 1)]
    assert rig.coord.data.values[OPERATIONAL_MODE_KEY] == "standby"
    controller.fail_code = None

    with (
        patch.object(
            rig.coord.unit, "read_holding_registers", AsyncMock(return_value=[])
        ),
        raises_key(HomeAssistantError, "invalid_controller_response") as error,
    ):
        await rig.write(OPERATIONAL_MODE_KEY, "auto")
    assert isinstance(error.value.__cause__, InvalidResponse)
    assert rig.coord.data.values[OPERATIONAL_MODE_KEY] == "standby"

    # An offline coordinator raises HomeAssistantError matching the last failure.
    controller.fail_code = BUSY
    await rig.refresh()
    assert isinstance(rig.coord.last_exception, UpdateFailed)
    assert rig.coord.last_exception.retry_after == BUSY_RETRY_AFTER == 30
    controller.fail_code = None
    controller.requests.clear()
    with raises_key(HomeAssistantError, "controller_busy") as error:
        await rig.write(OPERATIONAL_MODE_KEY, "auto")
    assert not isinstance(error.value, ServiceValidationError)
    assert not controller.requests
    controller.fail_code = UNREACHABLE
    await rig.refresh()
    controller.fail_code = None
    with raises_key(HomeAssistantError, "cannot_connect"):
        await rig.write(OPERATIONAL_MODE_KEY, "auto")
    await rig.refresh()

    # Write RPC failure wipes uncertain state, reports write_failed, and schedules refresh.
    with (
        patch.object(
            rig.coord.unit,
            "write_register",
            AsyncMock(side_effect=ServerDeviceFailureError()),
        ),
        patch.object(rig.coord, "async_request_refresh") as refresh,
        raises_key(HomeAssistantError, "write_failed"),
    ):
        await rig.write(OPERATIONAL_MODE_KEY, "auto")
    await hass.async_block_till_done(wait_background_tasks=True)
    refresh.assert_awaited_once()
    assert rig.coord.data.values[OPERATIONAL_MODE_KEY] is None
    assert rig.state("select", OPERATIONAL_MODE_KEY).state == STATE_UNKNOWN
    await rig.refresh()

    # A failed confirmation read also wipes the state and schedules refresh.
    with (
        patch.object(
            rig.coord.unit,
            "read_holding_registers",
            AsyncMock(side_effect=[[2], ModbusConnectionError("lost")]),
        ),
        patch.object(rig.coord, "async_request_refresh") as refresh,
        raises_key(HomeAssistantError, "readback_failed"),
    ):
        await rig.write(OPERATIONAL_MODE_KEY, "auto")
    await hass.async_block_till_done(wait_background_tasks=True)
    refresh.assert_awaited_once()
    assert rig.coord.data.values[OPERATIONAL_MODE_KEY] is None
    await rig.refresh()
    assert rig.coord.data.values[OPERATIONAL_MODE_KEY] == "auto"

    controller.ignore_writes = True
    controller.requests.clear()
    with (
        patch.object(rig.coord, "async_request_refresh") as refresh,
        raises_key(HomeAssistantError, "readback_failed"),
    ):
        await rig.write(OPERATIONAL_MODE_KEY, "off")
    await hass.async_block_till_done(wait_background_tasks=True)
    refresh.assert_awaited_once()
    assert controller.requests == [(3, 0, 1), (6, 0, 1), (3, 0, 1)]
    assert rig.coord.data.values[OPERATIONAL_MODE_KEY] is None
    await rig.refresh()
    assert rig.coord.data.values[OPERATIONAL_MODE_KEY] == "auto"


async def test_number_and_switch_writes(
    hass: HomeAssistant, controller: Controller
) -> None:
    rig = await setup_rig(hass, controller)
    assert rig.eid("number", "fixed_system_supply_set_point") is None
    assert rig.eid("switch", "enable_fixed_system_supply_set_point") is None
    controller.requests.clear()
    with raises_key(ServiceValidationError, "writes_disabled"):
        await rig.call("number", "set_value", "comfort_wheel_setting", value=-1.75)
    assert not controller.requests

    # Viewing installer settings creates their controls without allowing writes.
    await rig.set_options("view_only", True)
    installer_targets = (
        ("number", "fixed_system_supply_set_point"),
        ("switch", "enable_fixed_system_supply_set_point"),
    )
    assert all(rig.reg(p, k).disabled for p, k in installer_targets)
    controller.holdings[116] = 3850
    await rig.set_disabled(installer_targets)
    assert float(rig.state("number", "fixed_system_supply_set_point").state) == 38.5
    assert rig.state("switch", "enable_fixed_system_supply_set_point").state == "off"

    await rig.settle()
    with raises_key(ServiceValidationError, "installer_access_required"):
        await rig.call(
            "number", "set_value", "fixed_system_supply_set_point", value=42.25
        )
    with raises_key(ServiceValidationError, "installer_access_required"):
        await rig.call("switch", "turn_on", "enable_fixed_system_supply_set_point")
    assert not controller.requests

    # Public settings stay writable with view-only installer access and tolerate float dust.
    with raises_key(ServiceValidationError, "invalid_value"):
        await rig.call("number", "set_value", "comfort_wheel_setting", value=1.001)
    assert not controller.requests
    await rig.call("number", "set_value", "comfort_wheel_setting", value=16.3 + 0.1)
    controller.assert_write_requests([(3, 5, 1), (6, 5, 1640), (3, 5, 1)])
    assert float(rig.state("number", "comfort_wheel_setting").state) == 16.4
    await rig.settle()
    await rig.call("number", "set_value", "comfort_wheel_setting", value=-1.75)
    controller.assert_write_requests([(3, 5, 1), (6, 5, 65536 - 175), (3, 5, 1)])
    assert float(rig.state("number", "comfort_wheel_setting").state) == -1.75

    await rig.set_options("read_write", True)
    controller.requests.clear()
    await rig.call("number", "set_value", "fixed_system_supply_set_point", value=42.25)
    controller.assert_write_requests([(3, 116, 1), (6, 116, 4225), (3, 116, 1)])
    assert float(rig.state("number", "fixed_system_supply_set_point").state) == 42.25
    assert not controller.coils
    await rig.settle()
    await rig.call("switch", "turn_on", "enable_fixed_system_supply_set_point")
    controller.assert_write_requests([(1, 41, 1), (5, 41, 0xFF00), (1, 41, 1)])
    assert rig.state("switch", "enable_fixed_system_supply_set_point").state == "on"
    await rig.settle()
    await rig.call("switch", "turn_off", "enable_fixed_system_supply_set_point")
    controller.assert_write_requests([(1, 41, 1), (5, 41, 0), (1, 41, 1)])
    assert rig.state("switch", "enable_fixed_system_supply_set_point").state == "off"

    # Read-only registers are never written.
    await rig.settle()
    with raises_key(ServiceValidationError, "write_not_allowed"):
        await rig.write("outdoor_temperature", 1)
    assert not controller.requests

    # Hiding installer settings removes their controls again.
    await rig.set_options("hidden", True)
    assert rig.eid("number", "fixed_system_supply_set_point") is None
    assert rig.eid("switch", "enable_fixed_system_supply_set_point") is None
    assert rig.eid("number", "comfort_wheel_setting") is not None


async def test_reset_alarms_button(hass: HomeAssistant, controller: Controller) -> None:
    controller.firmware = (18, 0, 0)
    rig = await setup_rig(hass, controller)
    button_id = rig.req("button", "reset_all_alarms")
    assert rig.reg("button", "reset_all_alarms").disabled
    assert rig.eid("switch", "reset_all_alarms") is None
    assert rig.eid("binary_sensor", "reset_all_alarms") is None
    await rig.set_disabled((("button", "reset_all_alarms"),))
    icons = (await async_get_icons(hass, "entity", [DOMAIN]))[DOMAIN]
    assert icons["button"]["reset_all_alarms"]["default"] == "mdi:bell-check-outline"
    assert "icon" not in rig.state("button", "reset_all_alarms").attributes
    assert "reset_all_alarms" not in rig.coord.data.values
    assert not controller.polled(1, 3)

    controller.requests.clear()
    with raises_key(ServiceValidationError, "writes_disabled"):
        await rig.call("button", "press", "reset_all_alarms")
    assert not controller.requests

    await rig.set_options("hidden", True)
    alarm_reset = rig.register("reset_all_alarms")
    assert alarm_reset.command and alarm_reset.platform is Platform.BUTTON
    assert alarm_reset.category == "diagnostic"
    controller.requests.clear()
    with raises_key(ServiceValidationError, "write_not_allowed"):
        await rig.write("reset_all_alarms", False)
    with raises_key(ServiceValidationError, "write_not_allowed"):
        await rig.coord.async_press_button(rig.register("enable_tap_water"))
    assert not controller.requests

    for self_clears in (True, False, False):
        controller.alarm_active = True
        await rig.settle()
        assert rig.coord.data.values["alarm_active_class_a"] is True
        assert rig.coord.data.values["alarm"] == "other"
        controller.alarm_reset_self_clears = self_clears
        await rig.call("button", "press", "reset_all_alarms")
        assert rig.coord.data.values["alarm_active_class_a"] is False
        assert rig.coord.data.values["alarm"] == "none"
        controller.assert_write_requests([(5, 3, 0xFF00)])
        assert not controller.polled(1, 3)
        assert controller.coils[3] is not self_clears

    await rig.settle()
    controller.reject_alarm_reset = True
    with (
        patch.object(rig.coord, "async_request_refresh") as refresh,
        raises_key(HomeAssistantError, "write_failed"),
    ):
        await rig.call("button", "press", "reset_all_alarms")
    await hass.async_block_till_done(wait_background_tasks=True)
    refresh.assert_awaited_once()
    assert controller.requests == [(5, 3, 0xFF00)]
    controller.reject_alarm_reset = False

    controller.fail_code = UNREACHABLE
    await rig.refresh()
    assert rig.state("button", "reset_all_alarms").state == STATE_UNAVAILABLE
    with raises_key(HomeAssistantError, "cannot_connect"):
        await rig.coord.async_press_button(alarm_reset)
    controller.fail_code = None
    await rig.refresh()
    assert rig.state("button", "reset_all_alarms").state != STATE_UNAVAILABLE

    await rig.set_options("view_only", False)
    assert rig.eid("button", "reset_all_alarms") == button_id


async def test_setting_specific_protocol_checks(
    hass: HomeAssistant, controller: Controller
) -> None:
    rig = await setup_rig(hass, controller, features=(Feature.SMART_GRID,))
    await rig.set_options("read_write", True)
    heater_key = "enable_additional_heater_only_no_compressor"
    sg_key = "desired_power_consumption_control_control_mode"
    gear_key = "maximum_allowed_gear_in_heating"
    bms_key = "outdoor_temperature_sensor_bms"
    assert (
        rig.register(heater_key).requires_standby
        and rig.register(gear_key).gear_limit
        and rig.register(bms_key).always_write
    )

    await rig.set_disabled(
        (
            ("switch", heater_key),
            ("select", sg_key),
            ("number", gear_key),
            ("number", bms_key),
        )
    )

    # Turning on "additional heater only" requires Standby.
    controller.requests.clear()
    with raises_key(ServiceValidationError, "standby_required"):
        await rig.call("switch", "turn_on", heater_key)
    assert controller.requests == [(1, 25, 1), (3, 0, 1)]
    controller.mode = 2
    controller.requests.clear()
    await rig.call("switch", "turn_on", heater_key)
    controller.assert_write_requests(
        [(1, 25, 1), (3, 0, 1), (5, 25, 0xFF00), (1, 25, 1)]
    )
    controller.mode = 3
    await rig.settle()
    await rig.call("switch", "turn_off", heater_key)
    controller.assert_write_requests([(1, 25, 1), (5, 25, 0), (1, 25, 1)])

    await rig.settle()
    await rig.call("select", "select_option", sg_key, option="evu_or_load_up")
    controller.assert_write_requests([(3, 124, 1), (6, 124, 2), (3, 124, 1)])

    # Gear limits stay within 1..live gear count (input 4, scale 100).
    await rig.settle()
    with raises_key(ServiceValidationError, "invalid_value"):
        await rig.write(gear_key, 0)
    assert not controller.requests
    with raises_key(ServiceValidationError, "invalid_gear"):
        await rig.write(gear_key, 10)
    assert controller.requests == [(3, 27, 1), (4, 4, 1)]
    controller.available_gears = 950  # 9.5 is not a valid gear count.
    controller.requests.clear()
    with raises_key(ServiceValidationError, "invalid_gear"):
        await rig.call("number", "set_value", gear_key, value=9)
    assert controller.requests == [(3, 27, 1), (4, 4, 1)]
    controller.available_gears = 900
    controller.requests.clear()
    await rig.call("number", "set_value", gear_key, value=9)
    controller.assert_write_requests([(3, 27, 1), (4, 4, 1), (6, 27, 9), (3, 27, 1)])
    await rig.settle()
    with patch.object(rig.coord, "async_request_refresh") as refresh:
        await rig.call("number", "set_value", gear_key, value=9)
    refresh.assert_not_awaited()
    assert controller.requests == [(3, 27, 1)]

    # BMS outdoor temperature is limited to -50..200 °C, always written, and requires exact readback.
    controller.requests.clear()
    for invalid in (-50.01, 200.01):
        with raises_key(ServiceValidationError, "invalid_value"):
            await rig.write(bms_key, invalid)
    assert not controller.requests
    with patch.object(rig.coord, "async_request_refresh") as refresh:
        await rig.call("number", "set_value", bms_key, value=0)
        await rig.call("number", "set_value", bms_key, value=0)
    assert refresh.await_count == 2
    assert controller.requests == [(6, 118, 0), (3, 118, 1)] * 2
    controller.write_transform = lambda addr, val: 100 if addr == 118 else val
    with (
        patch.object(rig.coord, "async_request_refresh") as refresh,
        raises_key(HomeAssistantError, "readback_failed"),
    ):
        await rig.call("number", "set_value", bms_key, value=2)
    await hass.async_block_till_done(wait_background_tasks=True)
    refresh.assert_awaited_once()
    controller.write_transform = None
    await rig.refresh()

    # View-only installer access refuses installer settings.
    await rig.set_options("view_only", True)
    controller.requests.clear()
    with raises_key(ServiceValidationError, "installer_access_required"):
        await rig.call("number", "set_value", gear_key, value=8)
    assert not controller.requests


async def test_rejected_setting_is_never_written(
    hass: HomeAssistant, controller: Controller
) -> None:
    controller.rejected = {(3, 5)}
    rig = await setup_rig(hass, controller)
    await rig.set_options("hidden", True)
    assert "comfort_wheel_setting" in rig.coord.unsupported_registers
    assert rig.coord.data.values[OPERATIONAL_MODE_KEY] == "auto"
    assert rig.state("number", "comfort_wheel_setting").state == STATE_UNAVAILABLE

    controller.requests.clear()
    with raises_key(ServiceValidationError, "write_not_allowed"):
        await rig.write("comfort_wheel_setting", 1)
    assert not controller.requests


async def test_publish_value_does_not_stick_stale_state_across_concurrent_refresh(
    hass: HomeAssistant, controller: Controller
) -> None:
    controller.holdings = {5: 2000}
    rig = await setup_rig(hass, controller)
    await rig.set_options("hidden", True)
    assert float(rig.state("number", "comfort_wheel_setting").state) == 20.0

    entered_write, release_write = asyncio.Event(), asyncio.Event()
    entered_update = asyncio.Event()
    orig_write = rig.coord.unit.write_register
    orig_update = rig.coord._async_update_data

    async def gated_write(address: int, value: int) -> None:
        entered_write.set()
        await release_write.wait()
        await orig_write(address, value)

    async def tracked_update() -> GenesisData:
        entered_update.set()
        return await orig_update()

    controller.ignore_writes = True
    with (
        patch.object(rig.coord.unit, "write_register", side_effect=gated_write),
        patch.object(rig.coord, "_async_update_data", side_effect=tracked_update),
    ):
        write_task = asyncio.create_task(rig.write("comfort_wheel_setting", 22.0))
        await entered_write.wait()
        # Refresh captures previous_data (20.0) while waiting on _io_lock behind write.
        refresh_task = asyncio.create_task(rig.refresh())
        await entered_update.wait()

        release_write.set()
        with raises_key(HomeAssistantError, "readback_failed"):
            await write_task
        await refresh_task
        await hass.async_block_till_done()

    # HA must recover to 20.0 instead of sticking at unknown under always_update=False.
    assert float(rig.state("number", "comfort_wheel_setting").state) == 20.0
    assert not rig.coord.always_update


async def test_cancelled_write_does_not_trigger_refresh(
    hass: HomeAssistant, controller: Controller
) -> None:
    controller.holdings = {5: 2000}
    rig = await setup_rig(hass, controller)
    await rig.set_options("hidden", True)

    entered_write = asyncio.Event()

    async def hung_write(address: int, value: int) -> None:
        entered_write.set()
        await asyncio.Future()

    with (
        patch.object(rig.coord.unit, "write_register", side_effect=hung_write),
        patch.object(rig.coord, "async_request_refresh") as refresh,
    ):
        task = asyncio.create_task(rig.write("comfort_wheel_setting", 21.0))
        await entered_write.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    refresh.assert_not_called()


async def test_number_unit_conversion_clamping_rounding_and_coil_failure(
    hass: HomeAssistant, controller: Controller
) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    controller.holdings = {3: 4500, 5: 2000}
    rig = await setup_rig(hass, controller)
    await rig.set_options("hidden", True)

    # Temperature numbers convert °C <-> °F, snap to 0.01 °C resolution, and reject NaN.
    max_curve = "max_limitation_set_point_curve_radiator"
    max_state = rig.state("number", max_curve)
    assert max_state.attributes["device_class"] == "temperature"
    assert max_state.attributes["unit_of_measurement"] == "°F"
    assert float(max_state.state) == 113.0
    controller.requests.clear()
    await rig.call("number", "set_value", max_curve, value=100)
    # 100 °F is 37.777... °C, snapped to the register's 0.01 °C resolution.
    controller.assert_write_requests([(3, 3, 1), (6, 3, 3778), (3, 3, 1)])
    assert rig.coord.data.values[max_curve] == 37.78

    wheel = rig.state("number", "comfort_wheel_setting")
    assert wheel.attributes["device_class"] == "temperature"
    assert wheel.attributes["unit_of_measurement"] == "°F"
    assert float(wheel.state) == 68.0
    with raises_key(ServiceValidationError, "invalid_value"):
        await rig.call(
            "number", "set_value", "comfort_wheel_setting", value=float("nan")
        )

    # Controller clamping (37.78 -> req 70 -> clamped 65 °C), rounding (20 -> 21.33 -> 21.5 °C),
    # decreasing clamping/rounding, and exact 0.5-unit boundary (-32.49 -> -31.99).
    controller.write_transform = lambda addr, val: (
        6500
        if addr == 3 and val == 7000
        else 2150
        if addr == 5 and val == 2133
        else val
    )
    await rig.write(max_curve, 70.0)
    assert rig.coord.data.values[max_curve] == 65.0
    await rig.write("comfort_wheel_setting", 21.33)
    assert rig.coord.data.values["comfort_wheel_setting"] == 21.5

    # Decreasing clamping (21.5 -> req 18.0 -> 19.0) and rounding (19.0 -> req 17.67 -> 17.5).
    controller.write_transform = lambda addr, val: (
        1900 if val == 1800 else 1750 if val == 1767 else val
    )
    await rig.write("comfort_wheel_setting", 18.0)
    assert rig.coord.data.values["comfort_wheel_setting"] == 19.0
    await rig.write("comfort_wheel_setting", 17.67)
    assert rig.coord.data.values["comfort_wheel_setting"] == 17.5

    # Exact 0.50 rounding boundary where binary float abs(-31.99 - -32.49) > 0.5.
    controller.holdings[5] = -3300 & 0xFFFF
    await rig.refresh()
    controller.write_transform = lambda addr, val: -3199 & 0xFFFF
    await rig.write("comfort_wheel_setting", -32.49)
    assert rig.coord.data.values["comfort_wheel_setting"] == -31.99
    controller.holdings[5] = -3300 & 0xFFFF
    await rig.refresh()
    controller.write_transform = lambda addr, val: -3198 & 0xFFFF
    with raises_key(HomeAssistantError, "readback_failed"):
        await rig.write("comfort_wheel_setting", -32.49)
    controller.holdings[5] = 2150
    await rig.settle()

    # Wrong-direction readback (21.5 -> req 23.0 -> got 19.0) and excessive same-direction
    # overshoot on scale > 1 (21.5 -> req 22.0 -> got 23.0, > 0.5) both fail readback_failed.
    controller.write_transform = lambda addr, val: 1900 if addr == 5 else val
    with raises_key(HomeAssistantError, "readback_failed"):
        await rig.write("comfort_wheel_setting", 23.0)
    controller.holdings[5] = 2150
    await rig.settle()
    controller.write_transform = lambda addr, val: 2300 if addr == 5 else val
    with raises_key(HomeAssistantError, "readback_failed"):
        await rig.write("comfort_wheel_setting", 22.0)
    controller.write_transform = None
    await rig.settle()

    # Scale-1 integer registers accept clamping (5 -> req 8 -> 7) but reject +1 overshoot.
    await rig.set_options("read_write", True)
    await rig.set_disabled((("number", "maximum_allowed_gear_in_heating"),))
    controller.holdings[27] = 5
    await rig.refresh()
    controller.write_transform = lambda addr, val: 7 if addr == 27 else val
    await rig.write("maximum_allowed_gear_in_heating", 8)
    assert rig.coord.data.values["maximum_allowed_gear_in_heating"] == 7
    controller.write_transform = lambda addr, val: 9 if addr == 27 else val
    with raises_key(HomeAssistantError, "readback_failed"):
        await rig.write("maximum_allowed_gear_in_heating", 8)
    controller.write_transform = None
    await rig.settle()

    # Entity-registry custom unit override (kW -> W) converts and rounds on write.
    await rig.set_options("hidden", True, (Feature.SMART_GRID,))
    limit_eid = rig.req("number", "input_power_limit_during_power_limitation")
    er.async_get(hass).async_update_entity_options(
        limit_eid, "number", {"unit_of_measurement": "W"}
    )
    await hass.async_block_till_done()
    controller.requests.clear()
    await rig.call(
        "number", "set_value", "input_power_limit_during_power_limitation", value=3460
    )
    controller.assert_write_requests([(3, 125, 1), (6, 125, 35), (3, 125, 1)])

    # Switch (coil) write readback failure wipes uncertain state and schedules refresh.
    controller.ignore_writes = True
    with (
        patch.object(rig.coord, "async_request_refresh") as refresh,
        raises_key(HomeAssistantError, "readback_failed"),
    ):
        await rig.call("switch", "turn_on", "enable_tap_water")
    await hass.async_block_till_done(wait_background_tasks=True)
    refresh.assert_awaited_once()
    assert rig.coord.data.values["enable_tap_water"] is None
    assert rig.state("switch", "enable_tap_water").state == STATE_UNKNOWN
    controller.ignore_writes = False
    await rig.refresh()
    assert rig.state("switch", "enable_tap_water").state == "off"

    # Mega comfort wheel writes with -20 K offset (-2.5 K -> raw 1750) and handles float dust.
    controller.holdings = {5: 2000}
    assert (await rig.reconfigure(controller.port, Profile.MEGA))["reason"] == (
        "reconfigure_successful"
    )
    await rig.set_options("hidden", True)
    controller.requests.clear()
    await rig.call("number", "set_value", "comfort_wheel_setting", value=-2.5)
    controller.assert_write_requests([(3, 5, 1), (6, 5, 1750), (3, 5, 1)])
    assert float(rig.state("number", "comfort_wheel_setting").state) == -2.5
    await rig.settle()
    await rig.call("number", "set_value", "comfort_wheel_setting", value=0.2 + 0.1)
    controller.assert_write_requests([(3, 5, 1), (6, 5, 2030), (3, 5, 1)])
    assert float(rig.state("number", "comfort_wheel_setting").state) == 0.3


async def test_write_and_button_queued_during_unload(
    hass: HomeAssistant, controller: Controller
) -> None:
    rig = await setup_rig(hass, controller)
    await rig.set_options("hidden", True)
    await rig.set_disabled((("button", "reset_all_alarms"),))
    coord = rig.coord
    wheel_reg = rig.register("comfort_wheel_setting")
    reset_reg = rig.register("reset_all_alarms")

    # 1. A write queued behind an in-flight poll sees entry unloaded and refuses safely.
    entered_poll, release_poll = asyncio.Event(), asyncio.Event()
    orig_read = coord.unit.read_input_registers

    async def gated_read(address: int, count: int) -> list[int]:
        result = await orig_read(address, count)
        if not entered_poll.is_set():
            entered_poll.set()
            await release_poll.wait()
        return result

    with patch.object(coord.unit, "read_input_registers", side_effect=gated_read):
        poll_task = asyncio.create_task(coord.async_refresh())
        await entered_poll.wait()
        write_task = asyncio.create_task(coord.async_write_value(wheel_reg, 21.0))
        await asyncio.sleep(0)
        assert await hass.config_entries.async_unload(rig.entry.entry_id)
        controller.requests.clear()
        release_poll.set()
        await poll_task
        with raises_key(ServiceValidationError, "write_not_allowed"):
            await write_task
    assert not controller.requests

    # 2. Unloading while a write awaits its pre-read refuses immediately without
    #    running follow-up prerequisite reads or misreporting ClientClosedError.
    assert await hass.config_entries.async_setup(rig.entry.entry_id)
    await hass.async_block_till_done()
    coord = rig.coord
    heater_reg = rig.register("enable_additional_heater_only_no_compressor")
    entered_preread, release_preread = asyncio.Event(), asyncio.Event()
    orig_read_coils = coord.unit.read_coils

    async def gated_preread_after(address: int, count: int) -> list[bool]:
        result = await orig_read_coils(address, count)
        entered_preread.set()
        await release_preread.wait()
        return result

    with patch.object(coord.unit, "read_coils", side_effect=gated_preread_after):
        write_task = asyncio.create_task(coord.async_write_value(heater_reg, True))
        await entered_preread.wait()
        controller.requests.clear()
        assert await hass.config_entries.async_unload(rig.entry.entry_id)
        release_preread.set()
        with raises_key(ServiceValidationError, "write_not_allowed"):
            await write_task
    assert not controller.requests

    assert await hass.config_entries.async_setup(rig.entry.entry_id)
    await hass.async_block_till_done()
    coord = rig.coord
    entered_preread2, release_preread2 = asyncio.Event(), asyncio.Event()
    orig_read_holding = coord.unit.read_holding_registers

    async def gated_preread_before(address: int, count: int) -> list[int]:
        entered_preread2.set()
        await release_preread2.wait()
        return await orig_read_holding(address, count)

    with patch.object(
        coord.unit, "read_holding_registers", side_effect=gated_preread_before
    ):
        write_task = asyncio.create_task(coord.async_write_value(wheel_reg, 21.0))
        await entered_preread2.wait()
        controller.requests.clear()
        assert await hass.config_entries.async_unload(rig.entry.entry_id)
        release_preread2.set()
        with raises_key(ServiceValidationError, "write_not_allowed"):
            await write_task
    assert not controller.requests

    # 3. Unloading while a button command finishes skips the post-press refresh.
    assert await hass.config_entries.async_setup(rig.entry.entry_id)
    await hass.async_block_till_done()
    coord = rig.coord
    entered_coil, release_coil = asyncio.Event(), asyncio.Event()
    orig_write_coil = coord.unit.write_coil

    async def gated_write_coil(address: int, value: bool) -> None:
        await orig_write_coil(address, value)
        entered_coil.set()
        await release_coil.wait()

    with (
        patch.object(coord.unit, "write_coil", side_effect=gated_write_coil),
        patch.object(coord, "async_request_refresh") as refresh,
    ):
        press_task = asyncio.create_task(coord.async_press_button(reset_reg))
        await entered_coil.wait()
        assert await hass.config_entries.async_unload(rig.entry.entry_id)
        release_coil.set()
        await press_task
    refresh.assert_not_awaited()

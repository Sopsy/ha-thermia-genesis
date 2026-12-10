"""Exercise Home Assistant 2026.12 against a simulated Modbus TCP controller."""

import asyncio
import logging
import struct
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.components.diagnostics import REDACTED
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntries,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.const import (
    CONF_HOST,
    CONF_PORT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    Platform,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import (
    ConfigEntryError,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.icon import async_get_icons
from homeassistant.helpers.translation import async_get_translations
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from modbus_connection import ModbusConnectionError, ServerDeviceFailureError
from tenacity import AsyncRetrying, retry_never, stop_after_attempt, wait_none

from custom_components.thermia_genesis import async_unload_entry
from custom_components.thermia_genesis.config_flow import (
    DEFAULT_TITLE,
    default_title,
    normalize_host,
)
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
from custom_components.thermia_genesis.coordinator import (
    GenesisConfigEntry,
    GenesisCoordinator,
    GenesisData,
    cop_store,
)
from custom_components.thermia_genesis.derived import AlarmSnapshot, CopEnergy
from custom_components.thermia_genesis.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.thermia_genesis.registers import (
    OPERATIONAL_MODE_KEY,
    Failure,
    InvalidResponse,
    Register,
    Value,
)

COORDINATOR_LOGGER = f"custom_components.{DOMAIN}.coordinator"
ILLEGAL_DATA_ADDRESS = 0x02
DEVICE_FAILURE = 0x04
BUSY = 0x06
UNREACHABLE = 0x0B  # Gateway target device failed to respond.


@dataclass
class Controller:
    """Small TCP device with only the function codes used by this integration."""

    firmware: tuple[int, int, int] = (17, 1, 11)
    mode: int = 3
    outdoor_temperature: int = 65036
    alarm_active: bool = False
    holdings: dict[int, int] = field(default_factory=dict)
    coils: dict[int, bool] = field(default_factory=dict)
    discretes: dict[int, bool] = field(default_factory=dict)
    inputs: dict[int, int] = field(default_factory=dict)
    available_gears: int = 900
    rejected: set[tuple[int, int]] = field(default_factory=set)
    alarm_reset_self_clears: bool = True
    reject_alarm_reset: bool = False
    ignore_writes: bool = False
    fail_code: int | None = None
    requests: list[tuple[int, int, int]] = field(default_factory=list)
    connections: set[asyncio.StreamWriter] = field(default_factory=set)
    port: int = 0

    def response(self, function: int, address: int, operand: int) -> bytes:
        self.requests.append((function, address, operand))
        if self.fail_code is not None:
            return bytes((function | 0x80, self.fail_code))
        if function in (1, 2, 3, 4) and any(
            (function, i) in self.rejected for i in range(address, address + operand)
        ):
            return bytes((function | 0x80, ILLEGAL_DATA_ADDRESS))
        if function in (1, 2):
            source = (
                self.coils
                if function == 1
                else {**self.discretes, **({0: True} if self.alarm_active else {})}
            )
            bits = bytearray((operand + 7) // 8)
            for i in range(operand):
                if source.get(address + i, False):
                    bits[i // 8] |= 1 << (i % 8)
            payload = bytes(bits)
        elif function in (3, 4):
            values = (
                {0: self.mode, **self.holdings}
                if function == 3
                else {
                    **self.inputs,
                    **dict(zip(range(311, 314), self.firmware, strict=True)),
                    4: self.available_gears,
                    13: self.outdoor_temperature,
                }
            )
            payload = b"".join(
                struct.pack(">H", values.get(i, 0))
                for i in range(address, address + operand)
            )
        elif function in (5, 6):
            if function == 5 and address == 3 and self.reject_alarm_reset:
                return bytes((function | 0x80, DEVICE_FAILURE))
            if not self.ignore_writes:
                if function == 5:
                    assert operand in (0, 0xFF00)
                    if address == 3 and operand:
                        self.alarm_active = False
                    self.coils[address] = bool(operand) and not (
                        address == 3 and self.alarm_reset_self_clears
                    )
                elif address == 0:
                    assert operand in (1, 2, 3)
                    self.mode = operand
                else:
                    self.holdings[address] = operand
            return struct.pack(">BHH", function, address, operand)
        else:
            raise AssertionError(f"Unexpected function {function}")
        return bytes((function, len(payload))) + payload

    def assert_write_requests(self, expected: list[tuple[int, int, int]]) -> None:
        assert self.requests[: len(expected)] == expected
        assert all(fn in (1, 2, 3, 4) for fn, *_ in self.requests[len(expected) :])

    def polled(self, function: int, address: int) -> bool:
        return any(
            fn == function and start <= address < start + count
            for fn, start, count in self.requests
        )

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.connections.add(writer)
        try:
            while True:
                tx, proto, length, unit = struct.unpack(
                    ">HHHB", await reader.readexactly(7)
                )
                assert proto == 0 and unit == 1
                resp = self.response(
                    *struct.unpack(">BHH", await reader.readexactly(length - 1))
                )
                writer.write(
                    struct.pack(">HHHB", tx, proto, len(resp) + 1, unit) + resp
                )
                await writer.drain()
        except asyncio.IncompleteReadError, ConnectionError:
            pass
        finally:
            self.connections.discard(writer)
            writer.close()
            await writer.wait_closed()


@asynccontextmanager
async def serve(device: Controller) -> AsyncIterator[Controller]:
    async with await asyncio.start_server(device.handle, "127.0.0.1", 0) as server:
        device.port = server.sockets[0].getsockname()[1]
        try:
            yield device
        finally:
            writers = tuple(device.connections)
            for writer in writers:
                writer.close()
            await asyncio.gather(*(writer.wait_closed() for writer in writers))


@pytest.fixture(autouse=True)
def fast_busy_retries() -> Iterator[None]:
    """Let the transport give up on a busy controller after one retry."""
    retries = AsyncRetrying(
        retry=retry_never, stop=stop_after_attempt(2), wait=wait_none(), reraise=True
    )
    with patch("modbus_connection.tmodbus._RESPONSE_RETRIES", retries):
        yield


@pytest.fixture
async def controller() -> AsyncIterator[Controller]:
    async with serve(Controller()) as device:
        yield device


@pytest.fixture
async def hass(tmp_path: Path) -> AsyncIterator[HomeAssistant]:
    instance = HomeAssistant(str(tmp_path))
    instance.config.skip_pip = True
    loader.async_setup(instance)
    instance.config_entries = ConfigEntries(instance, {})
    try:
        assert await async_load_base_functionality(instance)
        await instance.async_start()
        yield instance
    finally:
        await instance.async_stop(force=True)


async def configure(
    hass: HomeAssistant,
    controller: Controller,
    profile: Profile = Profile.DOMESTIC,
    features: tuple[Feature, ...] = (),
) -> ConfigFlowResult:
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert flow["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {CONF_HOST: "127.0.0.1", CONF_PORT: controller.port, CONF_PROFILE: profile},
    )
    if result["type"] is FlowResultType.FORM and result["step_id"] == "features":
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {CONF_FEATURES: list(features)}
        )
    await hass.async_block_till_done()
    return result


def result_entry(result: ConfigFlowResult) -> GenesisConfigEntry:
    entry = result.get("result")
    assert isinstance(entry, ConfigEntry)
    return entry


@contextmanager
def raises_key(
    exc_type: type[HomeAssistantError], key: str
) -> Iterator[pytest.ExceptionInfo[HomeAssistantError]]:
    with pytest.raises(exc_type) as info:
        yield info
    assert info.value.translation_key == key


@dataclass
class Rig:
    """Convenience wrapper around one configured entry for concise assertions."""

    hass: HomeAssistant
    entry: GenesisConfigEntry
    controller: Controller

    @property
    def coord(self) -> GenesisCoordinator:
        return self.entry.runtime_data

    def entry_state(self) -> ConfigEntryState:
        return self.entry.state

    def eid(self, platform: str, key: str) -> str | None:
        return er.async_get(self.hass).async_get_entity_id(
            platform, DOMAIN, f"{self.entry.entry_id}:{key}"
        )

    def req(self, platform: str, key: str) -> str:
        entity_id = self.eid(platform, key)
        assert entity_id is not None
        return entity_id

    def state(self, platform: str, key: str) -> State:
        state = self.hass.states.get(self.req(platform, key))
        assert state is not None
        return state

    def reg(self, platform: str, key: str) -> er.RegistryEntry:
        item = er.async_get(self.hass).async_get(self.req(platform, key))
        assert item is not None
        return item

    def register(self, key: str) -> Register:
        return next(r for r in self.coord.registers if r.key == key)

    def device(self) -> dr.DeviceEntry:
        device = dr.async_get(self.hass).async_get_device_by_identifier(
            (DOMAIN, self.entry.entry_id), self.entry.entry_id
        )
        assert device is not None
        return device

    async def refresh(self, *, clear: bool = False) -> None:
        if clear:
            self.controller.requests.clear()
        await self.coord.async_refresh()

    async def settle(self) -> None:
        await self.coord.async_refresh()
        self.controller.requests.clear()

    async def reload(self) -> bool:
        return await self.hass.config_entries.async_reload(self.entry.entry_id)

    async def set_disabled(
        self,
        targets: Iterable[tuple[str, str]],
        disabled_by: er.RegistryEntryDisabler | None = None,
    ) -> None:
        registry = er.async_get(self.hass)
        for platform, key in targets:
            registry.async_update_entity(
                self.req(platform, key), disabled_by=disabled_by
            )
        assert await self.reload()

    async def set_options(
        self,
        access: str,
        allow: bool,
        features: tuple[Feature, ...] | None = None,
    ) -> None:
        selected = (
            list(features)
            if features is not None
            else list(self.entry.options.get(CONF_FEATURES, ()))
        )
        flow = await self.hass.config_entries.options.async_init(self.entry.entry_id)
        assert flow["type"] is FlowResultType.FORM
        saved = await self.hass.config_entries.options.async_configure(
            flow["flow_id"],
            {
                CONF_FEATURES: selected,
                CONF_INSTALLER_ACCESS: access,
                CONF_ALLOW_WRITES: allow,
            },
        )
        assert saved["type"] is FlowResultType.CREATE_ENTRY
        await self.hass.async_block_till_done()

    async def reconfigure(
        self, port: int, profile: Profile | None = None
    ) -> ConfigFlowResult:
        flow = await self.hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_RECONFIGURE, "entry_id": self.entry.entry_id},
        )
        assert flow["type"] is FlowResultType.FORM
        result = await self.hass.config_entries.flow.async_configure(
            flow["flow_id"],
            {
                CONF_HOST: "127.0.0.1",
                CONF_PORT: port,
                CONF_PROFILE: profile or self.entry.data[CONF_PROFILE],
            },
        )
        await self.hass.async_block_till_done()
        return result

    async def call(self, domain: str, service: str, key: str, **data: Any) -> None:
        await self.hass.services.async_call(
            domain, service, {"entity_id": self.req(domain, key), **data}, blocking=True
        )

    async def write(self, key: str, value: Value) -> None:
        await self.coord.async_write_value(self.register(key), value)


async def setup_rig(
    hass: HomeAssistant,
    controller: Controller,
    profile: Profile = Profile.DOMESTIC,
    features: tuple[Feature, ...] = (),
) -> Rig:
    result = await configure(hass, controller, profile, features)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    return Rig(hass, result_entry(result), controller)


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
    assert (await configure(hass, controller))["reason"] == "already_configured"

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
    readings = rig.coord.data.values
    assert diagnostics["readings"] == dict(sorted(readings.items()))
    polled = diagnostics["polled_registers"]
    assert isinstance(polled, list) and "alarm" not in polled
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
    with (
        patch.object(
            hass.config_entries, "async_unload_platforms", AsyncMock(return_value=False)
        ),
        pytest.raises(ConfigEntryError),
    ):
        await async_unload_entry(hass, rig.entry)
    assert await hass.config_entries.async_unload(rig.entry.entry_id)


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
            type(rig.coord.unit), "read_holding_registers", AsyncMock(return_value=[])
        ),
        raises_key(HomeAssistantError, "invalid_controller_response") as error,
    ):
        await rig.write(OPERATIONAL_MODE_KEY, "auto")
    assert isinstance(error.value.__cause__, InvalidResponse)
    assert rig.coord.data.values[OPERATIONAL_MODE_KEY] == "standby"

    # An offline coordinator raises HomeAssistantError(cannot_connect) before any I/O.
    controller.fail_code = UNREACHABLE
    await rig.refresh()
    controller.fail_code = None
    controller.requests.clear()
    with raises_key(HomeAssistantError, "cannot_connect") as error:
        await rig.write(OPERATIONAL_MODE_KEY, "auto")
    assert not isinstance(error.value, ServiceValidationError)
    assert not controller.requests
    await rig.refresh()

    # Write RPC failure wipes uncertain state, reports write_failed, and re-reads.
    with (
        patch.object(
            type(rig.coord.unit),
            "write_register",
            AsyncMock(side_effect=ServerDeviceFailureError()),
        ),
        patch.object(rig.coord, "async_request_refresh") as refresh,
        raises_key(HomeAssistantError, "write_failed"),
    ):
        await rig.write(OPERATIONAL_MODE_KEY, "auto")
    refresh.assert_awaited_once()
    assert rig.coord.data.values[OPERATIONAL_MODE_KEY] is None
    assert rig.state("select", OPERATIONAL_MODE_KEY).state == STATE_UNKNOWN
    await rig.refresh()

    # A failed confirmation read also wipes the state.
    with (
        patch.object(
            type(rig.coord.unit),
            "read_holding_registers",
            AsyncMock(side_effect=[[2], ModbusConnectionError("lost")]),
        ),
        patch.object(rig.coord, "async_request_refresh") as refresh,
        raises_key(HomeAssistantError, "readback_failed"),
    ):
        await rig.write(OPERATIONAL_MODE_KEY, "auto")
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

    # Public settings stay writable with view-only installer access.
    with raises_key(ServiceValidationError, "invalid_value"):
        await rig.call("number", "set_value", "comfort_wheel_setting", value=1.001)
    assert not controller.requests
    await rig.call("number", "set_value", "comfort_wheel_setting", value=-1.75)
    controller.assert_write_requests([(3, 5, 1), (6, 5, 65536 - 175), (3, 5, 1)])
    assert float(rig.state("number", "comfort_wheel_setting").state) == -1.75

    await rig.set_options("read_write", True)
    controller.requests.clear()
    await rig.call("number", "set_value", "fixed_system_supply_set_point", value=42.25)
    controller.assert_write_requests([(3, 116, 1), (6, 116, 4225), (3, 116, 1)])
    assert float(rig.state("number", "fixed_system_supply_set_point").state) == 42.25
    assert not controller.coils
    controller.requests.clear()
    await rig.call("switch", "turn_on", "enable_fixed_system_supply_set_point")
    controller.assert_write_requests([(1, 41, 1), (5, 41, 0xFF00), (1, 41, 1)])
    assert rig.state("switch", "enable_fixed_system_supply_set_point").state == "on"
    controller.requests.clear()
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


async def test_temperature_numbers_convert_and_snap_to_register_resolution(
    hass: HomeAssistant, controller: Controller
) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    controller.holdings = {3: 4500}
    rig = await setup_rig(hass, controller)
    await rig.set_options("hidden", True)
    key = "max_limitation_set_point_curve_radiator"
    state = rig.state("number", key)
    assert state.attributes["device_class"] == "temperature"
    assert state.attributes["unit_of_measurement"] == "°F"
    assert float(state.state) == 113.0

    controller.requests.clear()
    await rig.call("number", "set_value", key, value=100)
    # 100 °F is 37.777... °C, snapped to the register's 0.01 °C resolution.
    controller.assert_write_requests([(3, 3, 1), (6, 3, 3778), (3, 3, 1)])
    assert rig.coord.data.values[key] == 37.78


@pytest.mark.parametrize("profile", list(Profile))
async def test_reset_alarms_button(
    hass: HomeAssistant, controller: Controller, profile: Profile
) -> None:
    controller.firmware = (18, 0, 0)
    rig = await setup_rig(hass, controller, profile)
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
    controller.requests.clear()
    with raises_key(ServiceValidationError, "invalid_value"):
        await rig.write("reset_all_alarms", False)
    assert not controller.requests

    controller.alarm_active = True
    await rig.refresh()
    assert rig.coord.data.values["alarm_active_class_a"] is True
    assert rig.coord.data.values["alarm"] == "other"

    for self_clears in (True, False, False):
        controller.alarm_reset_self_clears = self_clears
        controller.requests.clear()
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

    # Turning on "additional heater only" requires Standby.
    controller.requests.clear()
    with raises_key(ServiceValidationError, "standby_required"):
        await rig.write(heater_key, True)
    assert controller.requests == [(1, 25, 1), (3, 0, 1)]
    controller.mode = 2
    controller.requests.clear()
    await rig.write(heater_key, True)
    controller.assert_write_requests(
        [(1, 25, 1), (3, 0, 1), (5, 25, 0xFF00), (1, 25, 1)]
    )
    controller.mode = 3
    controller.requests.clear()
    await rig.write(heater_key, False)
    controller.assert_write_requests([(1, 25, 1), (5, 25, 0), (1, 25, 1)])

    controller.requests.clear()
    await rig.write(sg_key, "evu_or_load_up")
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
        await rig.write(gear_key, 9)
    assert controller.requests == [(3, 27, 1), (4, 4, 1)]
    controller.available_gears = 900
    controller.requests.clear()
    await rig.write(gear_key, 9)
    controller.assert_write_requests([(3, 27, 1), (4, 4, 1), (6, 27, 9), (3, 27, 1)])
    await rig.settle()
    with patch.object(rig.coord, "async_request_refresh") as refresh:
        await rig.write(gear_key, 9)
    refresh.assert_not_awaited()
    assert controller.requests == [(3, 27, 1)]

    # BMS outdoor temperature is limited to -50..200 °C and always written.
    controller.requests.clear()
    for invalid in (-50.01, 200.01):
        with raises_key(ServiceValidationError, "invalid_value"):
            await rig.write(bms_key, invalid)
    assert not controller.requests
    with patch.object(rig.coord, "async_request_refresh") as refresh:
        await rig.write(bms_key, 0)
        await rig.write(bms_key, 0)
    assert refresh.await_count == 2
    assert controller.requests == [(6, 118, 0), (3, 118, 1)] * 2

    # View-only installer access refuses installer settings.
    await rig.set_options("view_only", True)
    controller.requests.clear()
    with raises_key(ServiceValidationError, "installer_access_required"):
        await rig.write(gear_key, 8)
    assert not controller.requests


async def test_firmware_checked_after_recovery(
    hass: HomeAssistant, controller: Controller, caplog: pytest.LogCaptureFixture
) -> None:
    rig = await setup_rig(hass, controller)
    await rig.set_options("read_write", True)
    caplog.set_level(logging.INFO, logger=COORDINATOR_LOGGER)

    async def restart(firmware: tuple[int, int, int]) -> None:
        controller.fail_code = UNREACHABLE
        await rig.refresh()
        assert not rig.coord.last_update_success
        controller.fail_code = None
        controller.firmware = firmware
        await rig.refresh(clear=True)

    controller.rejected = {(4, 13)}
    await rig.refresh(clear=True)
    assert not controller.polled(4, 311)
    assert rig.coord.unsupported_registers == {"outdoor_temperature"}

    await restart((17, 1, 11))
    assert rig.coord.last_update_success
    assert controller.requests[0] == (4, 311, 3)
    assert rig.coord.unsupported_registers == {"outdoor_temperature"}
    assert "firmware changed" not in caplog.text

    # Firmware update updates sw_version in place and retries rejected addresses.
    controller.rejected = set()
    await restart((18, 0, 0))
    assert rig.coord.last_update_success
    assert controller.requests[0] == (4, 311, 3)
    assert rig.coord.firmware == "18.0.0"
    assert rig.device().sw_version == "18.0.0"
    assert "firmware changed from 17.1.11 to 18.0.0" in caplog.text
    assert rig.coord.data.values["outdoor_temperature"] == -5
    assert not rig.coord.unsupported_registers
    assert not ir.async_get(hass).issues

    await rig.refresh(clear=True)
    assert not controller.polled(4, 311)
    controller.requests.clear()
    await rig.write(OPERATIONAL_MODE_KEY, "off")
    controller.assert_write_requests([(3, 0, 1), (6, 0, 1), (3, 0, 1)])

    # An implausible version from a controller still starting is retried.
    await restart((0, 0, 0))
    assert not rig.coord.last_update_success
    assert isinstance(rig.coord.last_exception, UpdateFailed)
    assert rig.coord.last_exception.translation_key == "invalid_controller_response"
    controller.firmware = (18, 0, 0)
    await rig.refresh()
    assert rig.coord.last_update_success and rig.coord.firmware == "18.0.0"

    # A release older than the baseline is reported as at setup.
    await restart((17, 0, 0))
    await hass.async_block_till_done()
    assert rig.entry_state() is ConfigEntryState.SETUP_ERROR
    assert rig.entry.error_reason_translation_key == "unsupported_firmware"
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"unsupported_firmware_{rig.entry.entry_id}"
    )
    assert issue is not None and issue.translation_placeholders == {"version": "17.0.0"}


@pytest.mark.parametrize(
    ("firmware", "fail_code", "state", "reason"),
    [
        ((0, 0, 0), None, ConfigEntryState.SETUP_RETRY, "invalid_controller_response"),
        ((17, 1, 0), UNREACHABLE, ConfigEntryState.SETUP_RETRY, "cannot_connect"),
        ((17, 1, 0), BUSY, ConfigEntryState.SETUP_RETRY, "controller_busy"),
        ((17, 1, 0), DEVICE_FAILURE, ConfigEntryState.SETUP_RETRY, "controller_error"),
    ],
)
async def test_setup_probe_failure_and_recovery(
    hass: HomeAssistant,
    controller: Controller,
    firmware: tuple[int, int, int],
    fail_code: int | None,
    state: ConfigEntryState,
    reason: str,
) -> None:
    rig = await setup_rig(hass, controller)
    controller.firmware = firmware
    controller.fail_code = fail_code
    await rig.reload()
    assert rig.entry_state() is state
    assert rig.entry.error_reason_translation_key == reason
    assert not ir.async_get(hass).issues

    controller.firmware = (17, 1, 0)
    controller.fail_code = None
    assert await rig.reload()
    assert rig.entry_state() is ConfigEntryState.LOADED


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


async def test_flow_validation(hass: HomeAssistant, controller: Controller) -> None:
    config_t = await async_get_translations(hass, "en", "config", [DOMAIN])
    exc_t = await async_get_translations(hass, "en", "exceptions", [DOMAIN])
    for failure in Failure:
        assert config_t[f"component.{DOMAIN}.config.error.{failure}"]
        assert exc_t[f"component.{DOMAIN}.exceptions.{failure}.message"]
    for key in (
        "writes_disabled",
        "installer_access_required",
        "write_not_allowed",
        "standby_required",
        "invalid_gear",
        "invalid_value",
        "write_failed",
        "readback_failed",
    ):
        assert exc_t[f"component.{DOMAIN}.exceptions.{key}.message"]

    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    async def submit(host: str) -> ConfigFlowResult:
        return await hass.config_entries.flow.async_configure(
            flow["flow_id"],
            {
                CONF_HOST: host,
                CONF_PORT: controller.port,
                CONF_PROFILE: Profile.DOMESTIC,
            },
        )

    assert (await submit("http://controller.local"))["errors"] == {
        CONF_HOST: "invalid_host"
    }
    assert not controller.requests
    controller.firmware = (17, 0, 0)
    assert (await submit("127.0.0.1"))["errors"] == {"base": "unsupported_firmware"}
    controller.fail_code = UNREACHABLE
    assert (await submit("127.0.0.1"))["errors"] == {"base": "cannot_connect"}

    controller.firmware = (17, 1, 0)
    controller.fail_code = None
    assert (await submit(" 127.0.0.1 "))["step_id"] == "features"
    created = result_entry(
        await hass.config_entries.flow.async_configure(
            flow["flow_id"], {CONF_FEATURES: [Feature.ROOM_SENSOR]}
        )
    )
    assert created.title == DEFAULT_TITLE
    assert created.data[CONF_HOST] == "127.0.0.1"
    assert created.options[CONF_FEATURES] == [Feature.ROOM_SENSOR]


def test_normalize_host_and_default_title() -> None:
    assert normalize_host("  HEAT-PUMP.Example. ") == "heat-pump.example"
    assert normalize_host("thermia") == "thermia"
    assert normalize_host("Heat_Pump.local") == "heat_pump.local"
    assert normalize_host("thermia_genesis") == "thermia_genesis"
    assert normalize_host(" [2001:DB8::1] ") == "2001:db8::1"
    assert normalize_host("192.168.1.20") == "192.168.1.20"
    for invalid in (
        "",
        ".",
        "heat-pump.local..",
        "[127.0.0.1]",
        "[not-an-ip]",
        "192.168.1.999",
        "12345",
        "-bad.local",
        "bad-.local",
        "heat pump.local",
        "controller.local:502",
        f"{'a' * 64}.local",
        f"{'a' * 60}.{'b' * 60}.{'c' * 60}.{'d' * 60}.{'e' * 20}",
    ):
        with pytest.raises(ValueError):
            normalize_host(invalid)

    assert default_title(set()) == "Thermia Genesis"
    assert default_title({"Thermia Genesis"}) == "Thermia Genesis 2"
    assert (
        default_title({"Thermia Genesis", "Thermia Genesis 2"}) == "Thermia Genesis 3"
    )
    assert default_title({"Thermia Genesis 2"}) == "Thermia Genesis"
    assert default_title({"Basement", "Thermia Genesis"}) == "Thermia Genesis 2"


async def test_native_endpoint_conflict(
    hass: HomeAssistant, controller: Controller
) -> None:
    with patch(
        f"custom_components.{DOMAIN}.config_flow.async_get_temporary_unit",
        side_effect=HomeAssistantError("Modbus endpoint conflict"),
    ):
        result = await configure(hass, controller)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "endpoint_conflict"
    assert not hass.config_entries.async_entries(DOMAIN)

    rig = await setup_rig(hass, controller)
    assert rig.entry.unique_id is None
    with patch(
        f"custom_components.{DOMAIN}.async_get_unit",
        side_effect=HomeAssistantError("Modbus endpoint conflict"),
    ):
        await rig.reload()
    assert rig.entry_state() is ConfigEntryState.SETUP_ERROR
    assert rig.entry.error_reason_translation_key == "endpoint_conflict"
    assert await rig.reload()
    assert rig.entry_state() is ConfigEntryState.LOADED


async def test_reconfigure_keeps_options_and_titles(
    hass: HomeAssistant, controller: Controller
) -> None:
    first = await setup_rig(hass, controller)
    await first.set_options("read_write", True)
    assert (await first.reconfigure(controller.port))["reason"] == (
        "reconfigure_successful"
    )
    assert first.entry.options[CONF_ALLOW_WRITES] is True
    async with serve(Controller()) as second, serve(Controller()) as third:
        second_rig = await setup_rig(hass, second)
        assert second_rig.entry.title == f"{DEFAULT_TITLE} 2"
        assert second_rig.device().name == f"{DEFAULT_TITLE} 2"

        assert (await second_rig.reconfigure(third.port))["reason"] == (
            "reconfigure_successful"
        )
        assert second_rig.entry.title == f"{DEFAULT_TITLE} 2"
        assert first.entry.title == DEFAULT_TITLE
        for rig in (first, second_rig):
            assert await hass.config_entries.async_unload(rig.entry.entry_id)


async def test_standby_consumption_and_energy_store_lifecycle(
    hass: HomeAssistant, controller: Controller
) -> None:
    start = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    with patch(
        "custom_components.thermia_genesis.coordinator.dt_util.now", return_value=start
    ) as clock:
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

    # Disabling all default-enabled COP/energy/power/demand entities stops polling them.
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

    # Rejecting a required power register marks derived sensors unavailable.
    controller.rejected = {(4, 157)}
    assert await rig.reload()
    assert all(rig.state("sensor", k).state == STATE_UNAVAILABLE for k in derived_keys)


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

    controller.rejected = {(4, 24)}
    assert await rig.reload()
    assert fname(y5) == "Thermia Genesis Mixing valve 1 curve Y5 setpoint (X5)"
    assert fname(y1) == "Thermia Genesis Mixing valve 1 curve Y1 setpoint (17 °C)"

    hass.config.units = US_CUSTOMARY_SYSTEM
    controller.rejected = set()
    assert await rig.reload()
    assert fname(y1) == "Thermia Genesis Mixing valve 1 curve Y1 setpoint (62.6 °F)"
    assert fname(y5) == "Thermia Genesis Mixing valve 1 curve Y5 setpoint (18.5 °F)"


async def test_bridged_documented_gaps_and_rejected_gap_isolation(
    hass: HomeAssistant, controller: Controller
) -> None:
    # Domestic default polls input 8..11 and 13; documented disabled input 12 is bridged.
    rig = await setup_rig(hass, controller)
    assert (4, 8, 6) in controller.requests
    assert "system_supply_line_temperature" not in rig.coord.data.values
    assert rig.coord.data.values["outdoor_temperature"] == -5

    # Rejecting bridged disabled address 12 stops bridging across it on subsequent polls.
    controller.rejected = {(4, 12)}
    await rig.refresh(clear=True)
    assert rig.coord.last_update_success
    assert rig.coord.data.values["outdoor_temperature"] == -5
    assert not rig.coord.unsupported_registers

    await rig.refresh(clear=True)
    assert not controller.polled(4, 12)
    assert (4, 8, 4) in controller.requests and (4, 13, 1) in controller.requests

    # A firmware update restores bridgeable addresses.
    controller.fail_code = UNREACHABLE
    await rig.refresh()
    controller.fail_code = None
    controller.rejected = set()
    controller.firmware = (18, 0, 0)
    await rig.refresh(clear=True)
    assert (4, 8, 6) in controller.requests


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


async def test_unload_waits_for_inflight_poll_before_flushing_cop(
    hass: HomeAssistant, controller: Controller
) -> None:
    start = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    with patch(
        "custom_components.thermia_genesis.coordinator.dt_util.now", return_value=start
    ) as clock:
        controller.inputs = {1: 4, 157: 600, 158: 150}
        rig = await setup_rig(hass, controller)
        coord = rig.coord
        assert not coord._cop_unsaved

        entered_poll, release_poll = asyncio.Event(), asyncio.Event()
        orig_read = coord.unit.read_input_registers

        async def gated_read(address: int, count: int) -> list[int]:
            entered_poll.set()
            await release_poll.wait()
            return await orig_read(address, count)

        clock.return_value += timedelta(seconds=30)
        with patch.object(coord.unit, "read_input_registers", side_effect=gated_read):
            poll_task = asyncio.create_task(rig.refresh())
            await entered_poll.wait()
            unload_task = asyncio.create_task(
                hass.config_entries.async_unload(rig.entry.entry_id)
            )
            await asyncio.sleep(0)
            release_poll.set()
            await poll_task
            assert await unload_task

        assert not coord._cop_unsaved
        assert coord._cop_store._delay_handle is None
        stored = await cop_store(hass, rig.entry.entry_id).async_load()
        assert stored is not None
        assert stored["totals"]["heat"][0] == pytest.approx(0.05)


async def test_profile_switch_does_not_inherit_old_platform_enabled_state(
    hass: HomeAssistant, controller: Controller
) -> None:
    rig = await setup_rig(
        hass, controller, Profile.MEGA, (Feature.INTERNAL_IMMERSION_HEATER,)
    )
    await rig.set_options("view_only", False)
    await rig.set_disabled((("sensor", "enabled_immersion_heater"),))
    assert "enabled_immersion_heater" in rig.coord.data.values

    # Mega -> Domestic replaces the enabled sensor with a default-disabled select
    # sharing the same unique_id; first refresh must not inherit old enabled state.
    controller.requests.clear()
    assert (await rig.reconfigure(controller.port, Profile.DOMESTIC))["reason"] == (
        "reconfigure_successful"
    )
    assert rig.eid("sensor", "enabled_immersion_heater") is None
    assert rig.reg("select", "enabled_immersion_heater").disabled
    assert not controller.polled(3, 321)

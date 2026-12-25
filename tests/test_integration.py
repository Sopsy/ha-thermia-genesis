"""Exercise Home Assistant 2026.12 against a simulated Modbus TCP controller."""

import asyncio
import logging
import struct
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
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
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.icon import async_get_icons
from homeassistant.helpers.translation import async_get_translations
from homeassistant.helpers.update_coordinator import (
    UpdateFailed,
)
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from modbus_connection import (
    ModbusConnectionError,
    ServerDeviceFailureError,
)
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
    Profile,
)
from custom_components.thermia_genesis.controller import (
    Failure,
    InvalidResponse,
)
from custom_components.thermia_genesis.coordinator import (
    GenesisConfigEntry,
    GenesisData,
    cop_store,
)
from custom_components.thermia_genesis.derived import AlarmSnapshot, CopEnergy
from custom_components.thermia_genesis.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.thermia_genesis.registers import (
    OPERATIONAL_MODE_KEY,
    Register,
)

COORDINATOR_LOGGER = f"custom_components.{DOMAIN}.coordinator"
# Modbus exception codes the simulated controller can answer with.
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
    # (function code, address) pairs answered with "illegal data address".
    rejected: set[tuple[int, int]] = field(default_factory=set)
    alarm_reset_self_clears: bool = True
    reject_alarm_reset: bool = False
    ignore_writes: bool = False
    # Exception code returned for every request while set.
    fail_code: int | None = None
    requests: list[tuple[int, int, int]] = field(default_factory=list)
    connections: set[asyncio.StreamWriter] = field(default_factory=set)
    port: int = 0

    def response(self, function: int, address: int, operand: int) -> bytes:
        self.requests.append((function, address, operand))
        if self.fail_code is not None:
            return bytes((function | 0x80, self.fail_code))
        if function in (1, 2, 3, 4) and any(
            (function, item) in self.rejected
            for item in range(address, address + operand)
        ):
            return bytes((function | 0x80, ILLEGAL_DATA_ADDRESS))
        if function in (1, 2):
            bits = bytearray((operand + 7) // 8)
            if function == 1:
                for i in range(operand):
                    if self.coils.get(address + i, False):
                        bits[i // 8] |= 1 << (i % 8)
            else:
                for i in range(operand):
                    bit_addr = address + i
                    if self.discretes.get(bit_addr, False) or (
                        self.alarm_active and bit_addr == 0
                    ):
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
        """Return whether any read request covered the address."""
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
                transaction, protocol, length, unit = struct.unpack(
                    ">HHHB", await reader.readexactly(7)
                )
                assert protocol == 0 and unit == 1
                response = self.response(
                    *struct.unpack(">BHH", await reader.readexactly(length - 1))
                )
                writer.write(
                    struct.pack(">HHHB", transaction, protocol, len(response) + 1, unit)
                    + response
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
    """Let the transport give up on a busy controller after one retry.

    tmodbus retries busy replies for up to a minute before surfacing them.
    """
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
        {
            CONF_HOST: "127.0.0.1",
            CONF_PORT: controller.port,
            CONF_PROFILE: profile,
        },
    )
    if result["type"] is FlowResultType.FORM and result["step_id"] == "features":
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"],
            {CONF_FEATURES: list(features)},
        )
    await hass.async_block_till_done()
    return result


async def reconfigure(
    hass: HomeAssistant, entry: ConfigEntry, port: int, profile: Profile | None = None
) -> ConfigFlowResult:
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert flow["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {
            CONF_HOST: "127.0.0.1",
            CONF_PORT: port,
            CONF_PROFILE: profile or entry.data[CONF_PROFILE],
        },
    )
    await hass.async_block_till_done()
    return result


def result_entry(result: ConfigFlowResult) -> GenesisConfigEntry:
    entry = result.get("result")
    assert isinstance(entry, ConfigEntry)
    return entry


def state_of(hass: HomeAssistant, entity_id: str) -> State:
    state = hass.states.get(entity_id)
    assert state is not None
    return state


def reg_entry_of(registry: er.EntityRegistry, entity_id: str) -> er.RegistryEntry:
    entry = registry.async_get(entity_id)
    assert entry is not None
    return entry


def entity_id_of(
    hass: HomeAssistant, entry: ConfigEntry, platform: str, key: str
) -> str | None:
    return er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{entry.entry_id}:{key}"
    )


def require_entity_id(
    hass: HomeAssistant, entry: ConfigEntry, platform: str, key: str
) -> str:
    entity_id = entity_id_of(hass, entry, platform, key)
    assert entity_id is not None
    return entity_id


def register_of(entry: GenesisConfigEntry, key: str) -> Register:
    return next(
        register for register in entry.runtime_data.registers if register.key == key
    )


def entry_state(entry: ConfigEntry) -> ConfigEntryState:
    return entry.state


async def set_options(
    hass: HomeAssistant,
    entry_id: str,
    access: str,
    allow: bool,
    features: tuple[Feature, ...] | None = None,
) -> None:
    entry = hass.config_entries.async_get_entry(entry_id)
    assert entry is not None
    selected_features = (
        list(features)
        if features is not None
        else list(entry.options.get(CONF_FEATURES, ()))
    )
    options = await hass.config_entries.options.async_init(entry_id)
    assert options["type"] is FlowResultType.FORM
    saved = await hass.config_entries.options.async_configure(
        options["flow_id"],
        {
            CONF_FEATURES: selected_features,
            CONF_INSTALLER_ACCESS: access,
            CONF_ALLOW_WRITES: allow,
        },
    )
    assert saved["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


async def set_number(hass: HomeAssistant, entity_id: str, value: float) -> None:
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
    )


async def settle(entry: GenesisConfigEntry, controller: Controller) -> None:
    """Run a pending debounced refresh now and forget the requests so far."""
    await entry.runtime_data.async_refresh()
    controller.requests.clear()


async def test_setup_poll_and_reconfigure(
    hass: HomeAssistant, controller: Controller, caplog: pytest.LogCaptureFixture
) -> None:
    result = await configure(hass, controller)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result_entry(result)
    assert entry.title == DEFAULT_TITLE == "Thermia Genesis"
    assert entry.unique_id is None
    assert entry.state is ConfigEntryState.LOADED
    coordinator = entry.runtime_data
    assert coordinator.update_interval == timedelta(seconds=15)
    assert isinstance(coordinator.data, GenesisData)
    values = coordinator.data.values
    assert values["outdoor_temperature"] == -5
    assert values[OPERATIONAL_MODE_KEY] == "auto"
    assert values["tap_water_weighted_temperature"] == 0
    assert values["brine_in_temperature"] == 0
    assert values["condenser_out_temperature"] == 0
    # The firmware version is only read at setup while its entities are disabled.
    assert "control_software_version_major" not in values
    assert values["alarm"] == "none"
    assert coordinator.data.alarms == AlarmSnapshot()
    for key in (
        "fixed_system_supply_set_point",
        "electric_meter_l1_power",
        "discharge_pipe_temperature",
        "system_return_line_temperature",
        "cop_30_day_heat",
        "cop_daily_cooling",
    ):
        assert key not in values
    assert all(function in (1, 2, 3, 4) for function, *_ in controller.requests)
    assert all(
        count <= (2000 if function in (1, 2) else 125)
        for function, _, count in controller.requests
    )
    assert len(controller.requests) < len(values)

    registry = er.async_get(hass)
    assert entity_id_of(hass, entry, "sensor", "electric_meter_l1_power") is None
    brine_id = require_entity_id(hass, entry, "sensor", "brine_in_temperature")
    assert reg_entry_of(registry, brine_id).entity_category == "diagnostic"
    assert state_of(hass, brine_id).attributes["state_class"] == "measurement"
    power_out_id = require_entity_id(hass, entry, "sensor", "power_output_combined")
    assert reg_entry_of(registry, power_out_id).entity_category is None
    diagnostic_id = require_entity_id(
        hass, entry, "sensor", "discharge_pipe_temperature"
    )
    assert reg_entry_of(registry, diagnostic_id).disabled
    alarm_id = require_entity_id(hass, entry, "sensor", "alarm")
    assert state_of(hass, alarm_id).state == "none"
    class_a_id = require_entity_id(hass, entry, "binary_sensor", "alarm_active_class_a")
    assert reg_entry_of(registry, class_a_id).disabled
    assert reg_entry_of(registry, class_a_id).original_device_class == "problem"

    # Settings are controls even while writes are disabled.
    mode_id = require_entity_id(hass, entry, "select", OPERATIONAL_MODE_KEY)
    comfort_id = require_entity_id(hass, entry, "number", "comfort_wheel_setting")
    assert entity_id_of(hass, entry, "sensor", OPERATIONAL_MODE_KEY) is None
    assert entity_id_of(hass, entry, "sensor", "comfort_wheel_setting") is None
    assert state_of(hass, mode_id).state == "auto"
    assert not coordinator.is_writable(register_of(entry, OPERATIONAL_MODE_KEY))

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
    assert "icon" not in state_of(hass, comfort_id).attributes

    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )
    assert device is not None
    assert device.name == entry.title
    assert device.sw_version == "17.1.11"

    running_id = require_entity_id(
        hass, entry, "binary_sensor", "compressor_control_signal"
    )
    assert state_of(hass, running_id).state == "off"
    caplog.set_level(logging.INFO, logger=COORDINATOR_LOGGER)
    controller.fail_code = UNREACHABLE
    await coordinator.async_refresh()
    assert state_of(hass, running_id).state == STATE_UNAVAILABLE
    await coordinator.async_refresh()
    controller.fail_code = None
    await coordinator.async_refresh()
    assert state_of(hass, running_id).state == "off"
    await coordinator.async_refresh()
    records = [record for record in caplog.records if record.name == COORDINATOR_LOGGER]
    messages = [record.message for record in records]
    assert sum("is unavailable" in message for message in messages) == 1
    assert messages.count(f"Fetching {DOMAIN} data recovered") == 1
    assert all(record.levelno < logging.WARNING for record in records)
    assert (await configure(hass, controller))["reason"] == "already_configured"

    await set_options(hass, entry.entry_id, "view_only", True)
    setting_id = require_entity_id(
        hass, entry, "number", "fixed_system_supply_set_point"
    )
    assert entity_id_of(hass, entry, "sensor", "fixed_system_supply_set_point") is None
    assert reg_entry_of(registry, setting_id).disabled
    assert reg_entry_of(registry, setting_id).entity_category == "config"
    assert "fixed_system_supply_set_point" not in entry.runtime_data.data.values
    assert entry.runtime_data.is_writable(register_of(entry, OPERATIONAL_MODE_KEY))
    assert not entry.runtime_data.is_writable(
        register_of(entry, "fixed_system_supply_set_point")
    )

    result = await reconfigure(hass, entry, controller.port, Profile.MEGA)
    assert result["reason"] == "reconfigure_successful"
    assert entry.runtime_data.profile is Profile.MEGA
    assert not entry.options[CONF_ALLOW_WRITES]
    assert entry.title == DEFAULT_TITLE
    # Disabling writes keeps the select instead of replacing it with a sensor.
    assert entity_id_of(hass, entry, "select", OPERATIONAL_MODE_KEY) == mode_id
    assert not entry.runtime_data.is_writable(register_of(entry, OPERATIONAL_MODE_KEY))
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert "127.0.0.1" not in str(diagnostics)
    assert str(controller.port) not in str(diagnostics)
    assert diagnostics["entry"] == {
        "data": {
            CONF_HOST: REDACTED,
            CONF_PORT: REDACTED,
            CONF_PROFILE: Profile.MEGA,
        },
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
    readings = entry.runtime_data.data.values
    assert diagnostics["readings"] == dict(sorted(readings.items()))
    polled = diagnostics["polled_registers"]
    assert isinstance(polled, list)
    assert "alarm" not in polled
    assert diagnostics["alarms"] == {"alarms": (), "summaries": ()}
    assert "cop_30_day_heat" not in readings
    assert "cop_daily_cooling" not in readings
    # Selecting a Mega-only feature and reconfiguring back to Domestic prunes invalid features.
    await set_options(
        hass,
        entry.entry_id,
        "view_only",
        False,
        features=(Feature.POOL, Feature.TAP_WATER_CONTROLLER),
    )
    result = await reconfigure(hass, entry, controller.port, Profile.DOMESTIC)
    assert result["reason"] == "reconfigure_successful"
    assert entry.options[CONF_FEATURES] == [Feature.POOL]
    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=False)
    ):
        assert not await async_unload_entry(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_write_preflight_and_readback(
    hass: HomeAssistant, controller: Controller
) -> None:
    controller.firmware = (17, 1, 0)
    entry = result_entry(await configure(hass, controller))
    select_id = require_entity_id(hass, entry, "select", OPERATIONAL_MODE_KEY)
    controller.requests.clear()
    with pytest.raises(ServiceValidationError) as failure:
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": select_id, "option": "off"},
            blocking=True,
        )
    assert failure.value.translation_key == "writes_disabled"
    assert not controller.requests

    await set_options(hass, entry.entry_id, "read_write", True)
    coordinator = entry.runtime_data
    mode = register_of(entry, OPERATIONAL_MODE_KEY)
    controller.requests.clear()
    with pytest.raises(ServiceValidationError) as failure:
        await coordinator.async_write_value(mode, "4")
    assert failure.value.translation_key == "invalid_value"
    assert not controller.requests
    controller.outdoor_temperature = 65536 - 700
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": select_id, "option": "standby"},
        blocking=True,
    )
    assert coordinator.data.values["outdoor_temperature"] == -7
    # No firmware probe precedes the write: the poll keeps track of the version.
    controller.assert_write_requests([(3, 0, 1), (6, 0, 2), (3, 0, 1)])
    assert state_of(hass, select_id).state == "standby"

    # An unchanged value is neither written nor followed by a refresh.
    controller.requests.clear()
    with patch.object(coordinator, "async_request_refresh") as refresh:
        await coordinator.async_write_value(mode, "standby")
    refresh.assert_not_awaited()
    assert controller.requests == [(3, 0, 1)]

    # Undocumented enum code on the wire does not lock out writing a valid option.
    controller.mode = 7
    controller.requests.clear()
    await coordinator.async_write_value(mode, "auto")
    controller.assert_write_requests([(3, 0, 1), (6, 0, 3), (3, 0, 1)])
    assert state_of(hass, select_id).state == "auto"
    controller.mode = 2
    await coordinator.async_refresh()
    assert coordinator.data.values[OPERATIONAL_MODE_KEY] == "standby"

    # A failed pre-write read neither claims write_failed nor clears the state.
    controller.fail_code = UNREACHABLE
    controller.requests.clear()
    with pytest.raises(HomeAssistantError) as error:
        await coordinator.async_write_value(mode, "auto")
    assert error.value.translation_key == "cannot_connect"
    assert controller.requests == [(3, 0, 1)]
    assert coordinator.data.values[OPERATIONAL_MODE_KEY] == "standby"
    controller.fail_code = None

    with (
        patch.object(
            type(coordinator.unit),
            "read_holding_registers",
            AsyncMock(return_value=[]),
        ),
        pytest.raises(HomeAssistantError) as error,
    ):
        await coordinator.async_write_value(mode, "auto")
    assert error.value.translation_key == "invalid_controller_response"
    assert isinstance(error.value.__cause__, InvalidResponse)
    assert coordinator.data.values[OPERATIONAL_MODE_KEY] == "standby"

    # An offline coordinator raises HomeAssistantError(cannot_connect) before any I/O.
    controller.fail_code = UNREACHABLE
    await coordinator.async_refresh()
    controller.fail_code = None
    controller.requests.clear()
    with pytest.raises(HomeAssistantError) as error:
        await coordinator.async_write_value(mode, "auto")
    assert not isinstance(error.value, ServiceValidationError)
    assert error.value.translation_key == "cannot_connect"
    assert not controller.requests
    await coordinator.async_refresh()

    # Write RPC failure wipes uncertain state, reports write_failed, and re-reads.
    with (
        patch.object(
            type(coordinator.unit),
            "write_register",
            AsyncMock(side_effect=ServerDeviceFailureError()),
        ),
        patch.object(coordinator, "async_request_refresh") as refresh,
        pytest.raises(HomeAssistantError) as error,
    ):
        await coordinator.async_write_value(mode, "auto")
    assert error.value.translation_key == "write_failed"
    refresh.assert_awaited_once()
    assert coordinator.data.values[OPERATIONAL_MODE_KEY] is None
    assert state_of(hass, select_id).state == STATE_UNKNOWN
    await coordinator.async_refresh()

    # A failed confirmation read also wipes the state.
    with (
        patch.object(
            type(coordinator.unit),
            "read_holding_registers",
            AsyncMock(side_effect=[[2], ModbusConnectionError("lost")]),
        ),
        patch.object(coordinator, "async_request_refresh") as refresh,
        pytest.raises(HomeAssistantError) as error,
    ):
        await coordinator.async_write_value(mode, "auto")
    assert error.value.translation_key == "readback_failed"
    refresh.assert_awaited_once()
    assert coordinator.data.values[OPERATIONAL_MODE_KEY] is None
    await coordinator.async_refresh()
    assert coordinator.data.values[OPERATIONAL_MODE_KEY] == "auto"

    controller.ignore_writes = True
    controller.requests.clear()
    with (
        patch.object(coordinator, "async_request_refresh") as refresh,
        pytest.raises(HomeAssistantError) as error,
    ):
        await coordinator.async_write_value(mode, "off")
    assert error.value.translation_key == "readback_failed"
    refresh.assert_awaited_once()
    assert controller.requests == [(3, 0, 1), (6, 0, 1), (3, 0, 1)]
    assert coordinator.data.values[OPERATIONAL_MODE_KEY] is None
    await coordinator.async_refresh()
    assert coordinator.data.values[OPERATIONAL_MODE_KEY] == "auto"


async def test_number_and_switch_writes(
    hass: HomeAssistant, controller: Controller
) -> None:
    entry = result_entry(await configure(hass, controller))
    registry = er.async_get(hass)
    number_id = require_entity_id(hass, entry, "number", "comfort_wheel_setting")
    assert entity_id_of(hass, entry, "number", "fixed_system_supply_set_point") is None
    assert (
        entity_id_of(hass, entry, "switch", "enable_fixed_system_supply_set_point")
        is None
    )
    controller.requests.clear()
    with pytest.raises(ServiceValidationError) as failure:
        await set_number(hass, number_id, -1.75)
    assert failure.value.translation_key == "writes_disabled"
    assert not controller.requests

    # Viewing installer settings creates their controls without allowing writes.
    await set_options(hass, entry.entry_id, "view_only", True)
    fixed_id = require_entity_id(hass, entry, "number", "fixed_system_supply_set_point")
    switch_id = require_entity_id(
        hass, entry, "switch", "enable_fixed_system_supply_set_point"
    )
    for setting_id in (fixed_id, switch_id):
        assert reg_entry_of(registry, setting_id).disabled
        registry.async_update_entity(setting_id, disabled_by=None)
    controller.holdings[116] = 3850
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert float(state_of(hass, fixed_id).state) == 38.5
    assert state_of(hass, switch_id).state == "off"

    await settle(entry, controller)
    with pytest.raises(ServiceValidationError) as failure:
        await set_number(hass, fixed_id, 42.25)
    assert failure.value.translation_key == "installer_access_required"
    with pytest.raises(ServiceValidationError) as failure:
        await hass.services.async_call(
            "switch", "turn_on", {"entity_id": switch_id}, blocking=True
        )
    assert failure.value.translation_key == "installer_access_required"
    assert not controller.requests

    # Public settings stay writable with view-only installer access.
    with pytest.raises(ServiceValidationError) as failure:
        await set_number(hass, number_id, 1.001)
    assert failure.value.translation_key == "invalid_value"
    assert not controller.requests
    await set_number(hass, number_id, -1.75)
    controller.assert_write_requests([(3, 5, 1), (6, 5, 65536 - 175), (3, 5, 1)])
    assert float(state_of(hass, number_id).state) == -1.75

    await set_options(hass, entry.entry_id, "read_write", True)
    controller.requests.clear()
    await set_number(hass, fixed_id, 42.25)
    controller.assert_write_requests([(3, 116, 1), (6, 116, 4225), (3, 116, 1)])
    assert float(state_of(hass, fixed_id).state) == 42.25
    assert not controller.coils
    controller.requests.clear()
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": switch_id}, blocking=True
    )
    controller.assert_write_requests([(1, 41, 1), (5, 41, 0xFF00), (1, 41, 1)])
    assert state_of(hass, switch_id).state == "on"
    controller.requests.clear()
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": switch_id}, blocking=True
    )
    controller.assert_write_requests([(1, 41, 1), (5, 41, 0), (1, 41, 1)])
    assert state_of(hass, switch_id).state == "off"

    # Read-only registers are never written.
    await settle(entry, controller)
    with pytest.raises(ServiceValidationError) as failure:
        await entry.runtime_data.async_write_value(
            register_of(entry, "outdoor_temperature"), 1
        )
    assert failure.value.translation_key == "write_not_allowed"
    assert not controller.requests

    # Hiding installer settings removes their controls again.
    await set_options(hass, entry.entry_id, "hidden", True)
    assert registry.async_get(fixed_id) is None
    assert registry.async_get(switch_id) is None
    assert registry.async_get(number_id) is not None


async def test_temperature_numbers_convert_and_snap_to_register_resolution(
    hass: HomeAssistant, controller: Controller
) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    controller.holdings = {3: 4500}
    entry = result_entry(await configure(hass, controller))
    await set_options(hass, entry.entry_id, "hidden", True)
    number_id = require_entity_id(
        hass, entry, "number", "max_limitation_set_point_curve_radiator"
    )
    state = state_of(hass, number_id)
    assert state.attributes["device_class"] == "temperature"
    assert state.attributes["unit_of_measurement"] == "°F"
    assert float(state.state) == 113.0

    controller.requests.clear()
    await set_number(hass, number_id, 100)
    # 100 °F is 37.777... °C, snapped to the register's 0.01 °C resolution.
    controller.assert_write_requests([(3, 3, 1), (6, 3, 3778), (3, 3, 1)])
    assert (
        entry.runtime_data.data.values["max_limitation_set_point_curve_radiator"]
        == 37.78
    )


@pytest.mark.parametrize("profile", list(Profile))
async def test_reset_alarms_button(
    hass: HomeAssistant, controller: Controller, profile: Profile
) -> None:
    controller.firmware = (18, 0, 0)
    entry = result_entry(await configure(hass, controller, profile))
    registry = er.async_get(hass)
    unique_id = f"{entry.entry_id}:reset_all_alarms"
    # The command is a button regardless of write access.
    button_id = registry.async_get_entity_id("button", DOMAIN, unique_id)
    assert button_id is not None
    assert reg_entry_of(registry, button_id).disabled
    assert registry.async_get_entity_id("switch", DOMAIN, unique_id) is None
    assert registry.async_get_entity_id("binary_sensor", DOMAIN, unique_id) is None
    registry.async_update_entity(button_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    icons = (await async_get_icons(hass, "entity", [DOMAIN]))[DOMAIN]
    assert icons["button"]["reset_all_alarms"]["default"] == "mdi:bell-check-outline"
    assert "icon" not in state_of(hass, button_id).attributes
    assert "reset_all_alarms" not in entry.runtime_data.data.values
    assert not controller.polled(1, 3)

    async def press() -> None:
        await hass.services.async_call(
            "button", "press", {"entity_id": button_id}, blocking=True
        )

    controller.requests.clear()
    with pytest.raises(ServiceValidationError) as failure:
        await press()
    assert failure.value.translation_key == "writes_disabled"
    assert not controller.requests

    await set_options(hass, entry.entry_id, "hidden", True)
    coordinator = entry.runtime_data
    alarm_reset = register_of(entry, "reset_all_alarms")
    assert alarm_reset.command
    assert alarm_reset.platform is Platform.BUTTON
    controller.requests.clear()
    with pytest.raises(ServiceValidationError) as failure:
        await coordinator.async_write_value(alarm_reset, False)
    assert failure.value.translation_key == "invalid_value"
    assert not controller.requests

    controller.alarm_active = True
    await coordinator.async_refresh()
    assert coordinator.data.values["alarm_active_class_a"] is True
    assert coordinator.data.values["alarm"] == "other"

    for self_clears in (True, False, False):
        controller.alarm_reset_self_clears = self_clears
        controller.requests.clear()
        await press()
        assert coordinator.data.values["alarm_active_class_a"] is False
        assert coordinator.data.values["alarm"] == "none"
        controller.assert_write_requests([(5, 3, 0xFF00)])
        assert not controller.polled(1, 3)
        assert controller.coils[3] is not self_clears

    await settle(entry, controller)
    controller.reject_alarm_reset = True
    with (
        patch.object(coordinator, "async_request_refresh") as refresh,
        pytest.raises(HomeAssistantError) as error,
    ):
        await press()
    assert error.value.translation_key == "write_failed"
    # A failed command may still have reached the controller, so it re-reads.
    refresh.assert_awaited_once()
    assert controller.requests == [(5, 3, 0xFF00)]
    controller.reject_alarm_reset = False

    controller.fail_code = UNREACHABLE
    await coordinator.async_refresh()
    assert state_of(hass, button_id).state == STATE_UNAVAILABLE
    with pytest.raises(HomeAssistantError) as error:
        await coordinator.async_press_button(alarm_reset)
    assert error.value.translation_key == "cannot_connect"
    controller.fail_code = None
    await coordinator.async_refresh()
    assert state_of(hass, button_id).state != STATE_UNAVAILABLE

    await set_options(hass, entry.entry_id, "view_only", False)
    assert registry.async_get_entity_id("button", DOMAIN, unique_id) == button_id


async def test_setting_specific_protocol_checks(
    hass: HomeAssistant, controller: Controller
) -> None:
    entry = result_entry(
        await configure(hass, controller, features=(Feature.SMART_GRID,))
    )
    await set_options(hass, entry.entry_id, "read_write", True)
    coordinator = entry.runtime_data
    heater = register_of(entry, "enable_additional_heater_only_no_compressor")
    current_smart_grid_mode = register_of(
        entry, "desired_power_consumption_control_control_mode"
    )
    gear = register_of(entry, "maximum_allowed_gear_in_heating")
    bms_temperature = register_of(entry, "outdoor_temperature_sensor_bms")
    assert heater.requires_standby
    assert gear.gear_limit
    assert bms_temperature.always_write

    # Turning on "additional heater only" requires the controller in Standby.
    controller.requests.clear()
    with pytest.raises(ServiceValidationError) as failure:
        await coordinator.async_write_value(heater, True)
    assert failure.value.translation_key == "standby_required"
    assert controller.requests == [(1, 25, 1), (3, 0, 1)]
    controller.mode = 2
    controller.requests.clear()
    await coordinator.async_write_value(heater, True)
    controller.assert_write_requests(
        [(1, 25, 1), (3, 0, 1), (5, 25, 0xFF00), (1, 25, 1)]
    )
    # Turning it off is allowed in any mode and does not read the mode.
    controller.mode = 3
    controller.requests.clear()
    await coordinator.async_write_value(heater, False)
    controller.assert_write_requests([(1, 25, 1), (5, 25, 0), (1, 25, 1)])

    controller.requests.clear()
    await coordinator.async_write_value(current_smart_grid_mode, "evu_or_load_up")
    controller.assert_write_requests([(3, 124, 1), (6, 124, 2), (3, 124, 1)])

    # Gear limits stay within 1 and the live gear count (input 4, scale 100).
    await settle(entry, controller)
    with pytest.raises(ServiceValidationError) as failure:
        await coordinator.async_write_value(gear, 0)
    assert failure.value.translation_key == "invalid_value"
    assert not controller.requests
    with pytest.raises(ServiceValidationError) as failure:
        await coordinator.async_write_value(gear, 10)
    assert failure.value.translation_key == "invalid_gear"
    assert controller.requests == [(3, 27, 1), (4, 4, 1)]
    controller.available_gears = 950  # 9.5 is not a valid gear count.
    controller.requests.clear()
    with pytest.raises(ServiceValidationError) as failure:
        await coordinator.async_write_value(gear, 9)
    assert failure.value.translation_key == "invalid_gear"
    assert controller.requests == [(3, 27, 1), (4, 4, 1)]
    controller.available_gears = 900
    controller.requests.clear()
    await coordinator.async_write_value(gear, 9)
    controller.assert_write_requests([(3, 27, 1), (4, 4, 1), (6, 27, 9), (3, 27, 1)])
    # An unchanged gear skips the gear count read, the write, and the refresh.
    await settle(entry, controller)
    with patch.object(coordinator, "async_request_refresh") as refresh:
        await coordinator.async_write_value(gear, 9)
    refresh.assert_not_awaited()
    assert controller.requests == [(3, 27, 1)]

    # The BMS outdoor temperature is limited to -50..200 °C and always written,
    # because every write also signals a fresh reading.
    controller.requests.clear()
    for invalid in (-50.01, 200.01):
        with pytest.raises(ServiceValidationError) as failure:
            await coordinator.async_write_value(bms_temperature, invalid)
        assert failure.value.translation_key == "invalid_value"
    assert not controller.requests
    with patch.object(coordinator, "async_request_refresh") as refresh:
        await coordinator.async_write_value(bms_temperature, 0)
        await coordinator.async_write_value(bms_temperature, 0)
    assert refresh.await_count == 2
    # Nothing is read before the write, since the value is written regardless.
    assert controller.requests == [(6, 118, 0), (3, 118, 1)] * 2

    # View-only installer access refuses installer settings.
    await set_options(hass, entry.entry_id, "view_only", True)
    controller.requests.clear()
    with pytest.raises(ServiceValidationError) as failure:
        await entry.runtime_data.async_write_value(gear, 8)
    assert failure.value.translation_key == "installer_access_required"
    assert not controller.requests


async def test_firmware_checked_after_recovery(
    hass: HomeAssistant, controller: Controller, caplog: pytest.LogCaptureFixture
) -> None:
    entry = result_entry(await configure(hass, controller))
    await set_options(hass, entry.entry_id, "read_write", True)
    coordinator = entry.runtime_data
    devices = dr.async_get(hass)
    caplog.set_level(logging.INFO, logger=COORDINATOR_LOGGER)

    async def restart(firmware: tuple[int, int, int]) -> None:
        """Fail one poll while the controller restarts, then poll it again."""
        controller.fail_code = UNREACHABLE
        await coordinator.async_refresh()
        assert not coordinator.last_update_success
        controller.fail_code = None
        controller.firmware = firmware
        controller.requests.clear()
        await coordinator.async_refresh()

    # Regular polls leave the version to setup and to recovery.
    controller.rejected = {(4, 13)}
    controller.requests.clear()
    await coordinator.async_refresh()
    assert not controller.polled(4, 311)
    assert coordinator.unsupported_registers == {"outdoor_temperature"}

    # Recovering on the same firmware only reads the version once more.
    await restart((17, 1, 11))
    assert coordinator.last_update_success
    assert controller.requests[0] == (4, 311, 3)
    assert coordinator.unsupported_registers == {"outdoor_temperature"}
    assert "firmware changed" not in caplog.text

    # A firmware update shows on the device without a reload, and addresses the
    # previous release rejected are read again.
    controller.rejected = set()
    await restart((18, 0, 0))
    assert coordinator.last_update_success
    assert controller.requests[0] == (4, 311, 3)
    assert str(coordinator.firmware) == "18.0.0"
    device = devices.async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )
    assert device is not None
    assert device.sw_version == "18.0.0"
    assert "firmware changed from 17.1.11 to 18.0.0" in caplog.text
    assert coordinator.data.values["outdoor_temperature"] == -5
    assert not coordinator.unsupported_registers
    assert entry.runtime_data is coordinator
    assert not ir.async_get(hass).issues

    # Genesis releases keep their registers backward compatible, so polls and
    # writes go on without reading the version again.
    controller.requests.clear()
    await coordinator.async_refresh()
    assert not controller.polled(4, 311)
    controller.requests.clear()
    await coordinator.async_write_value(register_of(entry, OPERATIONAL_MODE_KEY), "off")
    controller.assert_write_requests([(3, 0, 1), (6, 0, 1), (3, 0, 1)])

    # An implausible version from a controller still starting is retried.
    await restart((0, 0, 0))
    assert not coordinator.last_update_success
    error = coordinator.last_exception
    assert isinstance(error, UpdateFailed)
    assert error.translation_key == "invalid_controller_response"
    controller.firmware = (18, 0, 0)
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert str(coordinator.firmware) == "18.0.0"

    # A release older than the baseline is reported as at setup.
    await restart((17, 0, 0))
    await hass.async_block_till_done()
    assert entry_state(entry) is ConfigEntryState.SETUP_ERROR
    assert entry.error_reason_translation_key == "unsupported_firmware"
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"unsupported_firmware_{entry.entry_id}"
    )
    assert issue is not None
    assert issue.translation_placeholders == {"version": "17.0.0"}


@pytest.mark.parametrize(
    ("firmware", "fail_code", "state", "reason"),
    [
        # An implausible version, as from a controller still starting, is retried.
        (
            (0, 0, 0),
            None,
            ConfigEntryState.SETUP_RETRY,
            "invalid_controller_response",
        ),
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
    entry = result_entry(await configure(hass, controller))
    controller.firmware = firmware
    controller.fail_code = fail_code
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry_state(entry) is state
    assert entry.error_reason_translation_key == reason
    assert not ir.async_get(hass).issues

    controller.firmware = (17, 1, 0)
    controller.fail_code = None
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry_state(entry) is ConfigEntryState.LOADED


async def test_rejected_setting_is_never_written(
    hass: HomeAssistant, controller: Controller
) -> None:
    controller.rejected = {(3, 5)}
    entry = result_entry(await configure(hass, controller))
    await set_options(hass, entry.entry_id, "hidden", True)
    coordinator = entry.runtime_data
    assert "comfort_wheel_setting" in coordinator.unsupported_registers
    assert coordinator.data.values[OPERATIONAL_MODE_KEY] == "auto"
    number_id = require_entity_id(hass, entry, "number", "comfort_wheel_setting")
    assert state_of(hass, number_id).state == STATE_UNAVAILABLE

    controller.requests.clear()
    with pytest.raises(ServiceValidationError) as failure:
        await coordinator.async_write_value(
            register_of(entry, "comfort_wheel_setting"), 1
        )
    assert failure.value.translation_key == "write_not_allowed"
    assert not controller.requests


async def test_flow_validation(hass: HomeAssistant, controller: Controller) -> None:
    config_translations = await async_get_translations(hass, "en", "config", [DOMAIN])
    exception_translations = await async_get_translations(
        hass, "en", "exceptions", [DOMAIN]
    )
    for failure in Failure:
        assert config_translations[f"component.{DOMAIN}.config.error.{failure}"]
        assert exception_translations[
            f"component.{DOMAIN}.exceptions.{failure}.message"
        ]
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
        assert exception_translations[f"component.{DOMAIN}.exceptions.{key}.message"]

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

    result = await submit("http://controller.local")
    assert result["errors"] == {CONF_HOST: "invalid_host"}
    assert not controller.requests
    controller.firmware = (17, 0, 0)
    result = await submit("127.0.0.1")
    assert result["errors"] == {"base": "unsupported_firmware"}
    controller.fail_code = UNREACHABLE
    result = await submit("127.0.0.1")
    assert result["errors"] == {"base": "cannot_connect"}

    controller.firmware = (17, 1, 0)
    controller.fail_code = None
    result = await submit(" 127.0.0.1 ")
    assert result["step_id"] == "features"
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {CONF_FEATURES: [Feature.ROOM_SENSOR]},
    )
    created = result_entry(result)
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
    assert default_title({"Thermia Genesis", "Thermia Genesis 2"}) == (
        "Thermia Genesis 3"
    )
    # A freed or renamed title is reused.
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

    entry = result_entry(await configure(hass, controller))
    assert entry.unique_id is None
    with patch(
        f"custom_components.{DOMAIN}.async_get_unit",
        side_effect=HomeAssistantError("Modbus endpoint conflict"),
    ):
        await hass.config_entries.async_reload(entry.entry_id)
    assert entry_state(entry) is ConfigEntryState.SETUP_ERROR
    assert entry.error_reason_translation_key == "endpoint_conflict"
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry_state(entry) is ConfigEntryState.LOADED


async def test_reconfigure_keeps_options_and_titles(
    hass: HomeAssistant, controller: Controller
) -> None:
    first = result_entry(await configure(hass, controller))
    await set_options(hass, first.entry_id, "read_write", True)
    # Unchanged connection details keep the write opt-in.
    result = await reconfigure(hass, first, controller.port)
    assert result["reason"] == "reconfigure_successful"
    assert first.options[CONF_ALLOW_WRITES] is True
    async with serve(Controller()) as second, serve(Controller()) as third:
        second_entry = result_entry(await configure(hass, second))
        # Additional controllers are numbered, never named after their address.
        assert second_entry.title == f"{DEFAULT_TITLE} 2"
        device = dr.async_get(hass).async_get_device_by_identifier(
            (DOMAIN, second_entry.entry_id), second_entry.entry_id
        )
        assert device is not None
        assert device.name == f"{DEFAULT_TITLE} 2"

        # A new endpoint keeps the title.
        result = await reconfigure(hass, second_entry, third.port)
        assert result["reason"] == "reconfigure_successful"
        assert second_entry.title == f"{DEFAULT_TITLE} 2"
        assert first.title == DEFAULT_TITLE
        for entry in (first, second_entry):
            assert await hass.config_entries.async_unload(entry.entry_id)


async def test_standby_consumption_and_energy_store_lifecycle(
    hass: HomeAssistant, controller: Controller
) -> None:
    start = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    with patch(
        "custom_components.thermia_genesis.coordinator.dt_util.now",
        return_value=start,
    ) as clock:
        controller.inputs = {1: 98, 157: 0, 158: 360}  # standby, 3600 W consumed
        entry = result_entry(await configure(hass, controller))
        coordinator = entry.runtime_data
        store_path = Path(
            hass.config.path(".storage", f"{DOMAIN}.energy.{entry.entry_id}")
        )
        clock.return_value += timedelta(seconds=30)
        await coordinator.async_refresh()

        # Standby consumption counts toward the combined totals only.
        consumed_id = require_entity_id(
            hass, entry, "sensor", "consumed_electricity_combined"
        )
        assert float(state_of(hass, consumed_id).state) == 0.03
        assert coordinator.cop.totals["combined"].consumed == pytest.approx(0.03)
        for mode in ("heat", "cooling", "hot_water", "pool"):
            assert coordinator.cop.totals[mode] == CopEnergy()
        daily_combined_id = require_entity_id(
            hass, entry, "sensor", "cop_daily_combined"
        )
        assert float(state_of(hass, daily_combined_id).state) == 0.0
        assert (
            state_of(
                hass, require_entity_id(hass, entry, "sensor", "cop_daily_heat")
            ).state
            == STATE_UNKNOWN
        )

        # The totals are saved with a delay, and flushed when the entry unloads.
        assert coordinator._cop_unsaved
        assert not await hass.async_add_executor_job(store_path.exists)
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert not coordinator._cop_unsaved
        assert await hass.async_add_executor_job(store_path.exists)
        stored = await cop_store(hass, entry.entry_id).async_load()
        assert stored is not None
        assert set(stored) == {"days", "totals"}
        assert list(stored["days"]) == ["2026-12-10"]
        assert list(stored["days"]["2026-12-10"]) == ["combined"]
        assert list(stored["totals"]) == ["combined"]
        assert stored["totals"]["combined"] == pytest.approx([0.0, 0.03, 0.0])

        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert float(state_of(hass, consumed_id).state) == 0.03

    # Deleting the entry removes its energy store.
    assert await hass.config_entries.async_remove(entry.entry_id) == {
        "require_restart": False
    }
    assert not await hass.async_add_executor_job(store_path.exists)
    assert await cop_store(hass, entry.entry_id).async_load() is None


async def test_cop_dependency_polling_and_rejected_power_register(
    hass: HomeAssistant, controller: Controller
) -> None:
    controller.inputs = {1: 4, 157: 600, 158: 150}
    entry = result_entry(await configure(hass, controller))
    registry = er.async_get(hass)

    # Every power sensor reports in W, like the electric meter.
    for power_key, watts in (
        ("power_output_combined", 6000),
        ("power_output_heat", 6000),
        ("power_output_hot_water", 0),
        ("power_consumption_combined", 1500),
        ("power_consumption_heat", 1500),
        ("natural_source_power_combined", 4500),
    ):
        power_state = state_of(
            hass, require_entity_id(hass, entry, "sensor", power_key)
        )
        assert power_state.attributes["unit_of_measurement"] == "W", power_key
        assert float(power_state.state) == watts, power_key
    # Like the energy counters, only the per-mode natural source power starts off.
    natural_heat_id = require_entity_id(
        hass, entry, "sensor", "natural_source_power_heat"
    )
    assert reg_entry_of(registry, natural_heat_id).disabled

    # Disable all default-enabled COP, combined energy, and underlying power/demand entities:
    # default-disabled period COP / per-mode energy sensors must not trigger polling.
    for dep_key in (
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
    ):
        registry.async_update_entity(
            require_entity_id(hass, entry, "sensor", dep_key),
            disabled_by=er.RegistryEntryDisabler.USER,
        )

    assert entity_id_of(hass, entry, "sensor", "cop_daily_cooling") is None
    assert entity_id_of(hass, entry, "sensor", "cop_daily_pool") is None
    assert await hass.config_entries.async_reload(entry.entry_id)
    values = entry.runtime_data.data.values
    assert "power_output_combined" not in values

    # Enabling only cop_real_time polls power registers without pulling in first_prioritised_demand.
    realtime_id = require_entity_id(hass, entry, "sensor", "cop_real_time")
    registry.async_update_entity(realtime_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert float(state_of(hass, realtime_id).state) == 4.0
    assert "first_prioritised_demand" not in entry.runtime_data.data.values

    # Enabling natural source power or a monthly COP sensor pulls in the required demand/power registers.
    geo_id = require_entity_id(hass, entry, "sensor", "natural_source_power_combined")
    monthly_heat_id = require_entity_id(hass, entry, "sensor", "cop_30_day_heat")
    energy_heat_id = require_entity_id(hass, entry, "sensor", "delivered_energy_heat")
    registry.async_update_entity(geo_id, disabled_by=None)
    registry.async_update_entity(monthly_heat_id, disabled_by=None)
    registry.async_update_entity(energy_heat_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert float(state_of(hass, geo_id).state) == 4500
    assert state_of(hass, monthly_heat_id).state == STATE_UNKNOWN
    assert float(state_of(hass, energy_heat_id).state) == 0.0

    # If the controller rejects a required power register, derived power/COP/energy sensors become unavailable.
    controller.rejected = {(4, 157)}
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert state_of(hass, geo_id).state == STATE_UNAVAILABLE
    assert state_of(hass, monthly_heat_id).state == STATE_UNAVAILABLE
    assert state_of(hass, energy_heat_id).state == STATE_UNAVAILABLE


async def test_percent_and_gear_number_bounds_bitfields_and_safety_alarm(
    hass: HomeAssistant, controller: Controller
) -> None:
    controller.available_gears = 900
    controller.inputs = {
        2: 0b0000_0000_1100,  # hot_water (bit 2) + heat (bit 3)
        153: 0b0101,  # legacy compressor running on units 1 and 3
        162: 0b0010,  # Genesis secondary Class A on unit 2
    }
    controller.holdings = {27: 6, 79: 8550}
    entry = result_entry(
        await configure(
            hass,
            controller,
            Profile.MEGA,
            features=(Feature.SECONDARY_UNITS, Feature.REFRIGERANT_SAFETY),
        )
    )
    await set_options(hass, entry.entry_id, "read_write", True)
    registry = er.async_get(hass)

    def ent_id(platform: str, key: str) -> str:
        return require_entity_id(hass, entry, platform, key)

    for platform, key in (
        ("number", "condenser_pump_highest_allowed_speed"),
        ("number", "maximum_allowed_gear_in_heating"),
        ("sensor", "currently_running_all_running_demands_bit_field"),
        ("sensor", "legacy_heat_pump_compressor_running_bit_field"),
        (
            "sensor",
            "primary_unit_alarm_class_a_alarm_detected_on_the_genesis_secondary_heat_pump_unit",
        ),
    ):
        registry.async_update_entity(ent_id(platform, key), disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    coordinator = entry.runtime_data

    # 1. Tightened 0-100 % bounds on pump/valve settings and live gear max_value.
    pump_id = ent_id("number", "condenser_pump_highest_allowed_speed")
    pump_state = state_of(hass, pump_id)
    assert float(pump_state.state) == 85.5
    assert pump_state.attributes["min"] == 0.0
    assert pump_state.attributes["max"] == 100.0
    assert pump_state.attributes["step"] == 0.01
    assert pump_state.attributes["unit_of_measurement"] == "%"
    with pytest.raises(ServiceValidationError):
        await set_number(hass, pump_id, 100.5)

    gear_id = ent_id("number", "maximum_allowed_gear_in_heating")
    gear_state = state_of(hass, gear_id)
    assert float(gear_state.state) == 6.0
    assert gear_state.attributes["min"] == 1.0
    assert gear_state.attributes["max"] == 9.0
    with pytest.raises(ServiceValidationError):
        await set_number(hass, gear_id, 10)

    controller.available_gears = 1000
    await coordinator.async_refresh()
    assert state_of(hass, gear_id).attributes["max"] == 10.0

    # Invalid/zero available_gears falls back to raw u16 ceiling (65535.0).
    for invalid_gears in (0, 950):
        controller.available_gears = invalid_gears
        await coordinator.async_refresh()
        assert coordinator.available_gears is None
        assert state_of(hass, gear_id).attributes["max"] == 65535.0

    # 2. Active demands names the first running demand and lists all of them;
    # unit bitfields count the set units and list their numbers.
    demands_id = ent_id("sensor", "currently_running_all_running_demands_bit_field")
    demands_state = state_of(hass, demands_id)
    assert demands_state.state == "hot_water"
    assert demands_state.attributes["device_class"] == "enum"
    assert demands_state.attributes["options"][:4] == [
        "manual_operation",
        "defrost",
        "hot_water",
        "heat",
    ]
    assert demands_state.attributes["bitmask"] == 12
    assert demands_state.attributes["active_demands"] == ["hot_water", "heat"]

    legacy_id = ent_id("sensor", "legacy_heat_pump_compressor_running_bit_field")
    legacy_state = state_of(hass, legacy_id)
    assert legacy_state.state == "2"
    assert legacy_state.attributes["bitmask"] == 5
    assert legacy_state.attributes["active_units"] == [1, 3]

    sec_alarm_id = ent_id(
        "sensor",
        "primary_unit_alarm_class_a_alarm_detected_on_the_genesis_secondary_heat_pump_unit",
    )
    sec_alarm_state = state_of(hass, sec_alarm_id)
    assert sec_alarm_state.state == "1"
    assert sec_alarm_state.attributes["bitmask"] == 2
    assert sec_alarm_state.attributes["active_units"] == [2]

    # The reserved bit 8 only shows in the raw bitmask.
    controller.inputs = {2: 0b1_0000_1000, 153: 0, 162: 0}
    await coordinator.async_refresh()
    assert state_of(hass, demands_id).state == "heat"
    assert state_of(hass, demands_id).attributes["active_demands"] == ["heat"]

    # Zero bitmasks report no demand and no set units.
    controller.inputs = {2: 0, 153: 0, 162: 0}
    await coordinator.async_refresh()
    assert state_of(hass, demands_id).state == STATE_UNKNOWN
    assert state_of(hass, demands_id).attributes["active_demands"] == []
    assert state_of(hass, legacy_id).state == "0"
    assert state_of(hass, legacy_id).attributes["active_units"] == []

    # 3. The refrigerant leak binary sensor is a disabled safety sensor, but the
    # Alarm sensor polls it itself, even without a summary or class alarm.
    leak_entity = reg_entry_of(
        registry, ent_id("binary_sensor", "refrigerant_leakage_detected")
    )
    assert leak_entity.disabled
    assert leak_entity.original_device_class == "safety"
    alarm_id = ent_id("sensor", "alarm")
    assert state_of(hass, alarm_id).state == "none"

    controller.discretes = {251: True}
    await coordinator.async_refresh()
    alarm_state = state_of(hass, alarm_id)
    assert alarm_state.state == "refrigerant_leakage_detected"
    assert alarm_state.attributes["active_alarms"] == ["refrigerant_leakage_detected"]


async def test_heat_curve_setpoints_name_their_outdoor_temperature(
    hass: HomeAssistant, controller: Controller
) -> None:
    outdoor_points = (1700, 1000, 500, 0, -500, -1000, -1500)
    controller.inputs = {
        20 + index: value & 0xFFFF for index, value in enumerate(outdoor_points)
    }
    entry = result_entry(
        await configure(hass, controller, features=(Feature.DISTRIBUTION_CIRCUIT_1,))
    )
    registry = er.async_get(hass)
    y1_id = require_entity_id(
        hass,
        entry,
        "number",
        "set_point_curve_y_coordinate_1_mix_valve_1_highest_outdoor_temperature",
    )
    y5_id = require_entity_id(
        hass, entry, "number", "set_point_curve_y_coordinate_5_mix_valve_1"
    )
    # Entity IDs stay free of the outdoor temperature, which may change.
    assert y1_id == "number.thermia_genesis_mixing_valve_1_curve_y1_setpoint"
    assert y5_id == "number.thermia_genesis_mixing_valve_1_curve_y5_setpoint"
    for setpoint_id in (y1_id, y5_id):
        registry.async_update_entity(setpoint_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    coordinator = entry.runtime_data
    assert (
        state_of(hass, y1_id).attributes["friendly_name"]
        == "Thermia Genesis Mixing valve 1 curve Y1 setpoint (17 °C)"
    )
    assert (
        state_of(hass, y5_id).attributes["friendly_name"]
        == "Thermia Genesis Mixing valve 1 curve Y5 setpoint (-5 °C)"
    )
    assert (
        reg_entry_of(registry, y5_id).original_name
        == "Mixing valve 1 curve Y5 setpoint (-5 °C)"
    )
    # The X point sensors stay disabled, but the setpoints still poll them.
    x5_id = require_entity_id(hass, entry, "sensor", "heat_curve_x_coordinate_5")
    assert reg_entry_of(registry, x5_id).disabled
    controller.requests.clear()
    controller.inputs[24] = -750 & 0xFFFF
    await coordinator.async_refresh()
    assert controller.polled(4, 24)
    assert (
        state_of(hass, y5_id).attributes["friendly_name"]
        == "Thermia Genesis Mixing valve 1 curve Y5 setpoint (-7.5 °C)"
    )
    assert (
        reg_entry_of(registry, y5_id).original_name
        == "Mixing valve 1 curve Y5 setpoint (-7.5 °C)"
    )

    # An unreadable point falls back to its number.
    controller.rejected = {(4, 24)}
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert (
        state_of(hass, y5_id).attributes["friendly_name"]
        == "Thermia Genesis Mixing valve 1 curve Y5 setpoint (X5)"
    )
    assert (
        state_of(hass, y1_id).attributes["friendly_name"]
        == "Thermia Genesis Mixing valve 1 curve Y1 setpoint (17 °C)"
    )


async def test_energy_statistics_are_opt_in_and_may_be_rejected(
    hass: HomeAssistant, controller: Controller
) -> None:
    controller.inputs = {352: 233, 353: 7, 354: 67, 382: 196, 383: 1}
    entry = result_entry(await configure(hass, controller))
    registry = er.async_get(hass)
    delivered_id, cop_id, previous_id = (
        require_entity_id(hass, entry, "sensor", f"statistics_heat_{key}")
        for key in (
            "delivered_energy_months_1_12",
            "cop_months_1_12",
            "consumed_electricity_months_13_24",
        )
    )

    # Undocumented registers are neither shown nor polled until a user enables them.
    for entity_id in (delivered_id, cop_id, previous_id):
        assert reg_entry_of(registry, entity_id).disabled
        assert hass.states.get(entity_id) is None
    assert not controller.polled(4, 352)
    assert not controller.polled(4, 382)

    for entity_id in (delivered_id, cop_id, previous_id):
        registry.async_update_entity(entity_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    delivered = state_of(hass, delivered_id)
    assert float(delivered.state) == 7233
    assert delivered.attributes["unit_of_measurement"] == "kWh"
    assert delivered.attributes["device_class"] == "energy"
    assert "state_class" not in delivered.attributes
    assert delivered.attributes["friendly_name"].startswith(
        "Thermia Genesis Heat delivered energy months"
    )
    assert float(state_of(hass, cop_id).state) == 6.7
    assert float(state_of(hass, previous_id).state) == 1196

    # A new month can lower the rolling total.
    controller.inputs |= {352: 156}
    await entry.runtime_data.async_refresh()
    assert float(state_of(hass, delivered_id).state) == 7156

    # A controller without these registers only loses the affected sensors.
    controller.rejected = {(4, address) for address in range(348, 366)}
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert state_of(hass, delivered_id).state == STATE_UNAVAILABLE
    assert state_of(hass, cop_id).state == STATE_UNAVAILABLE
    assert float(state_of(hass, previous_id).state) == 1196
    outdoor_id = require_entity_id(hass, entry, "sensor", "outdoor_temperature")
    assert float(state_of(hass, outdoor_id).state) == -5

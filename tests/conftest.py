"""Shared Home Assistant 2026.12 and simulated Modbus TCP test fixtures."""

import asyncio
import struct
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant import loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntries,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from tenacity import AsyncRetrying, retry_never, stop_after_attempt, wait_none

from custom_components.thermia_genesis.const import (
    CONF_ALLOW_WRITES,
    CONF_FEATURES,
    CONF_INSTALLER_ACCESS,
    CONF_PROFILE,
    DOMAIN,
    Feature,
    Profile,
)
from custom_components.thermia_genesis.coordinator import (
    GenesisConfigEntry,
    GenesisCoordinator,
)
from custom_components.thermia_genesis.registers import Register, Value

COORDINATOR_LOGGER = f"custom_components.{DOMAIN}.coordinator"
ILLEGAL_DATA_ADDRESS = 0x02
ILLEGAL_DATA_VALUE = 0x03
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
    max_read_count: int | None = None
    reject_spanning: set[tuple[int, int, int]] = field(default_factory=set)
    write_transform: Callable[[int, int], int] | None = None
    alarm_reset_self_clears: bool = True
    reject_alarm_reset: bool = False
    ignore_writes: bool = False
    fail_code: int | None = None
    drop_next: bool = False
    requests: list[tuple[int, int, int]] = field(default_factory=list)
    errors: list[BaseException] = field(default_factory=list)
    port: int = 0

    def response(self, function: int, address: int, operand: int) -> bytes:
        self.requests.append((function, address, operand))
        if self.fail_code is not None:
            return bytes((function | 0x80, self.fail_code))
        if (
            function in (3, 4)
            and self.max_read_count is not None
            and operand > self.max_read_count
        ):
            return bytes((function | 0x80, ILLEGAL_DATA_VALUE))
        if function in (1, 2, 3, 4) and (
            any(
                (function, i) in self.rejected
                for i in range(address, address + operand)
            )
            or any(
                fn == function and address <= a and b < address + operand
                for fn, a, b in self.reject_spanning
            )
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
            if function == 3:
                assert 0 not in self.holdings, "Use controller.mode for holding 0"
                values = {0: self.mode, **self.holdings}
            else:
                reserved = {4, 13, 311, 312, 313} & self.inputs.keys()
                assert not reserved, f"Use dedicated Controller fields for {reserved}"
                values = {
                    **self.inputs,
                    **dict(zip(range(311, 314), self.firmware, strict=True)),
                    4: self.available_gears,
                    13: self.outdoor_temperature,
                }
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
                    self.mode = (
                        self.write_transform(address, operand)
                        if self.write_transform
                        else operand
                    )
                else:
                    self.holdings[address] = (
                        self.write_transform(address, operand)
                        if self.write_transform
                        else operand
                    )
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
        try:
            while True:
                tx, proto, length, unit = struct.unpack(
                    ">HHHB", await reader.readexactly(7)
                )
                assert proto == 0 and unit == 1
                pdu = await reader.readexactly(length - 1)
                assert len(pdu) == 5, f"Unexpected PDU length {len(pdu)}"
                if self.drop_next:
                    self.drop_next = False
                    break
                resp = self.response(*struct.unpack(">BHH", pdu))
                writer.write(
                    struct.pack(">HHHB", tx, proto, len(resp) + 1, unit) + resp
                )
                await writer.drain()
        except asyncio.IncompleteReadError, ConnectionError:
            pass
        except Exception as err:  # noqa: BLE001
            self.errors.append(err)
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()


@asynccontextmanager
async def serve(device: Controller) -> AsyncIterator[Controller]:
    server = await asyncio.start_server(device.handle, "127.0.0.1", 0)
    device.port = server.sockets[0].getsockname()[1]
    try:
        yield device
    finally:
        server.close()
        server.close_clients()
        await server.wait_closed()
        if device.errors:
            raise AssertionError(
                f"Simulated controller raised {len(device.errors)} error(s)"
            ) from device.errors[0]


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
    assert info.value.translation_domain == DOMAIN
    assert info.value.translation_key == key


@contextmanager
def frozen_clock(
    start: datetime = datetime(2026, 12, 10, 10, 0, tzinfo=UTC),
) -> Iterator[MagicMock]:
    """Patch coordinator clock to a controllable UTC timestamp."""
    with patch(
        "custom_components.thermia_genesis.coordinator.dt_util.now", return_value=start
    ) as clock:
        yield clock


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
        if disabled_by is None:
            assert await self.reload()
        else:
            await self.hass.async_block_till_done()
            await self.refresh()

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

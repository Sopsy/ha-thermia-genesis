"""Thermia's documented version probe, wire validation, and error classes."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from homeassistant.const import CONF_HOST, CONF_PORT
from modbus_connection import (
    AcknowledgeError,
    GatewayPathUnavailableError,
    GatewayTargetError,
    ModbusConnectionError,
    ModbusError,
    ModbusExceptionError,
    ModbusTcpParams,
    ModbusTimeoutError,
    ModbusUnit,
    ServerDeviceBusyError,
)

from .registers import RawValue, Table

VERSION_ADDRESS = 311  # Thermia §§3.3: Major, Minor, Micro.
MIN_FIRMWARE = (17, 1)


def connection_params(data: Mapping[str, Any]) -> ModbusTcpParams:
    """Return the native TCP connection parameters for an entry."""
    return ModbusTcpParams(host=data[CONF_HOST], port=data[CONF_PORT])


class GenesisError(Exception):
    """A controller answer that does not match the Thermia definitions."""


class InvalidResponse(GenesisError):
    """The response was inconsistent with the Thermia register definition."""


class UnsupportedFirmware(GenesisError):
    """The controller is older than the supported baseline."""


class Failure(StrEnum):
    """Why an exchange with the controller failed, as a translation key."""

    CANNOT_CONNECT = "cannot_connect"
    BUSY = "controller_busy"
    REJECTED = "controller_error"
    INVALID_RESPONSE = "invalid_controller_response"


def classify(err: ModbusError | GenesisError) -> Failure:
    """Separate an unreachable controller from one that answered with an error."""
    if isinstance(
        err,
        ModbusConnectionError
        | ModbusTimeoutError
        | GatewayPathUnavailableError
        | GatewayTargetError,
    ):
        return Failure.CANNOT_CONNECT
    if isinstance(err, ServerDeviceBusyError | AcknowledgeError):
        return Failure.BUSY
    if isinstance(err, ModbusExceptionError):
        return Failure.REJECTED
    return Failure.INVALID_RESPONSE


@dataclass(frozen=True, slots=True)
class Firmware:
    """Genesis control software version."""

    major: int
    minor: int
    micro: int

    @classmethod
    def from_wire(cls, major: int, minor: int, micro: int) -> Firmware:
        """Validate the documented Major, Minor, and Micro fields."""
        if not 0 < major < 100 or minor >= 100 or micro == 65535:
            raise InvalidResponse("Invalid control software version")
        return cls(major, minor, micro)

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.micro}"


async def read_wire(
    unit: ModbusUnit, table: Table, address: int, count: int
) -> Sequence[RawValue]:
    """Read one address range and verify the returned item count."""
    if table is Table.COIL:
        values: Sequence[RawValue] = await unit.read_coils(address, count)
    elif table is Table.DISCRETE:
        values = await unit.read_discrete_inputs(address, count)
    elif table is Table.HOLDING:
        values = await unit.read_holding_registers(address, count)
    else:
        values = await unit.read_input_registers(address, count)

    if len(values) != count:
        raise InvalidResponse(f"Invalid response for {table} at address {address}")
    return values


async def read_firmware(unit: ModbusUnit) -> Firmware:
    """Probe the documented version fields and enforce the minimum release."""
    major, minor, micro = await read_wire(unit, Table.INPUT, VERSION_ADDRESS, 3)
    version = Firmware.from_wire(major, minor, micro)
    if (version.major, version.minor) < MIN_FIRMWARE:
        raise UnsupportedFirmware(str(version))
    return version

"""Thermia register catalog, Modbus wire helpers, and contiguous read planner."""

import math
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from enum import StrEnum
from fractions import Fraction
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, TypeGuard

import yaml
from homeassistant.const import CONF_HOST, CONF_PORT, Platform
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

from .const import Feature, FeatureGroups, Profile

MAP_DIRECTORY = Path(__file__).with_name("register_maps")
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
VERSION_ADDRESS: Final = 311  # Thermia §§3.3: Major, Minor, Micro.
MIN_FIRMWARE: Final = (17, 1)
MISSING_TEMPERATURE_SENTINEL: Final = 200
OPERATIONAL_MODE_KEY: Final = "operational_mode"
STANDBY_MODE: Final = "standby"
AVAILABLE_GEARS_KEY: Final = "compressor_available_gears"
# The address lists document only one set of outdoor temperature (X) points,
# which the system and mixing valve curves' Y setpoints share.
HEAT_CURVE_X_KEYS: Final = (
    "heat_curve_x_coordinate_1_highest_outdoor_temperature",
    "heat_curve_x_coordinate_2",
    "heat_curve_x_coordinate_3",
    "heat_curve_x_coordinate_4",
    "heat_curve_x_coordinate_5",
    "heat_curve_x_coordinate_6",
    "heat_curve_x_coordinate_7_lowest_outdoor_temperature",
)
_CURVE_Y_POINT = re.compile(r"_y_coordinate_([1-7])(?:_|$)")
_UNIT_DEVICE_CLASS: Final = {
    "°C": "temperature",
    "K": "temperature_delta",
    "W": "power",
    "kW": "power",
    "kWh": "energy",
    "A": "current",
    "V": "voltage",
    "bar": "pressure",
    "h": "duration",
    "s": "duration",
}

type RawValue = int | bool
type Value = int | float | bool | str | None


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


def connection_params(data: Mapping[str, Any]) -> ModbusTcpParams:
    """Return the native TCP connection parameters for an entry."""
    return ModbusTcpParams(host=data[CONF_HOST], port=data[CONF_PORT])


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


def is_int(value: object) -> TypeGuard[int]:
    """Return whether value is an integer (excluding booleans)."""
    return isinstance(value, int) and not isinstance(value, bool)


def is_number(value: object) -> TypeGuard[int | float]:
    """Return whether value is a finite int or float (excluding booleans)."""
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def gear_count(value: Value) -> int | None:
    """Return a decoded gear count when it is a positive whole number."""
    return (
        int(value)
        if is_number(value) and value >= 1 and float(value).is_integer()
        else None
    )


class Table(StrEnum):
    """Modbus address spaces."""

    INPUT = "input"
    HOLDING = "holding"
    DISCRETE = "discrete"
    COIL = "coil"

    @property
    def is_bit(self) -> bool:
        """Whether this table is made up of single bits."""
        return self in (Table.COIL, Table.DISCRETE)

    @property
    def max_read(self) -> int:
        """Return the largest number of addresses one request may read."""
        return 2000 if self.is_bit else 125


class Format(StrEnum):
    """Supported wire formats."""

    BIT = "bit"
    U16 = "u16"
    S16 = "s16"
    U32_LSW = "u32_lsw"
    U32_MSW = "u32_msw"

    @property
    def width(self) -> int:
        """Return the number of addresses used by one value."""
        return 2 if self in (Format.U32_LSW, Format.U32_MSW) else 1


async def read_wire(
    unit: ModbusUnit, table: Table, address: int, count: int
) -> Sequence[RawValue]:
    """Read one address range and verify the returned item count."""
    if table is Table.INPUT:
        values: Sequence[RawValue] = await unit.read_input_registers(address, count)
    elif table is Table.HOLDING:
        values = await unit.read_holding_registers(address, count)
    elif table is Table.DISCRETE:
        values = await unit.read_discrete_inputs(address, count)
    else:
        values = await unit.read_coils(address, count)
    if len(values) != count:
        raise InvalidResponse(f"Invalid response for {table} at address {address}")
    return values


async def read_firmware(unit: ModbusUnit) -> str:
    """Probe the documented version fields and enforce the minimum release."""
    major, minor, micro = (
        int(v) for v in await read_wire(unit, Table.INPUT, VERSION_ADDRESS, 3)
    )
    if not 0 < major < 100 or minor >= 100 or micro == 65535:
        raise InvalidResponse("Invalid control software version")
    version = f"{major}.{minor}.{micro}"
    if (major, minor) < MIN_FIRMWARE:
        raise UnsupportedFirmware(version)
    return version


@dataclass(frozen=True, slots=True)
class Register:
    """One documented value in a Thermia map."""

    key: str
    table: Table
    address: int
    format: Format
    scale: int = 1
    multiplier: int = 1
    offset: int = 0
    options: Mapping[int, str] = field(default_factory=dict)
    features: FeatureGroups = ()
    installer: bool = False
    enabled: bool = True
    category: str | None = None
    device_class: str | None = None
    unit: str | None = None
    state_class: str | None = None
    precision: int | None = None
    minimum: float | None = None
    maximum: float | None = None
    command: bool = False
    gear_limit: bool = False
    requires_standby: bool = False
    always_write: bool = False

    @property
    def writable(self) -> bool:
        """Whether this register lives in a writable Modbus table."""
        return self.table in (Table.COIL, Table.HOLDING)

    @property
    def addresses(self) -> range:
        """Return the zero-based Modbus addresses occupied by this register."""
        return range(self.address, self.address + self.format.width)

    @property
    def platform(self) -> Platform:
        """Return the entity platform that represents this register."""
        if self.command:
            return Platform.BUTTON
        if self.writable:
            if self.table.is_bit:
                return Platform.SWITCH
            return Platform.SELECT if self.options else Platform.NUMBER
        return Platform.BINARY_SENSOR if self.table.is_bit else Platform.SENSOR

    @property
    def curve_x_key(self) -> str | None:
        """Return the outdoor temperature point of a heat curve Y setpoint."""
        if self.writable and (match := _CURVE_Y_POINT.search(self.key)):
            return HEAT_CURVE_X_KEYS[int(match[1]) - 1]
        return None

    @property
    def option_names(self) -> list[str]:
        """Return the translated option keys in wire-code order."""
        return list(self.options.values())

    def _to_native(self, value: int) -> int | float:
        value = (value + self.offset * self.scale) * self.multiplier
        return value if self.scale == 1 else value / self.scale

    def _to_wire(self, value: float) -> Fraction:
        return (Fraction(str(value)) / self.multiplier - self.offset) * self.scale

    def _wire_bounds(self) -> tuple[int, int]:
        if self.format is Format.S16:
            low, high = -32768, 32767
        elif self.format is Format.U16:
            low = 0
            high = (
                100 * self.scale
                if self.table is Table.HOLDING and self.unit == "%"
                else 65535
            )
        else:
            raise ValueError(f"Not a single scalar register: {self.key}")
        if self.minimum is not None:
            low = max(low, math.ceil(self._to_wire(self.minimum)))
        if self.maximum is not None:
            high = min(high, math.floor(self._to_wire(self.maximum)))
        return low, high

    @property
    def numeric_native_bounds(self) -> tuple[float, float]:
        """Return the scalar bounds in the displayed engineering unit."""
        low, high = self._wire_bounds()
        return float(self._to_native(low)), float(self._to_native(high))

    def decode(self, data: Sequence[RawValue], offset: int = 0) -> Value:
        """Decode an already validated response using the documented format."""
        if self.format is Format.BIT:
            return bool(data[offset])
        value = int(data[offset])
        if self.format is Format.S16 and value >= 32768:
            value -= 65536
        elif self.format is Format.U32_LSW:
            value |= int(data[offset + 1]) << 16
        elif self.format is Format.U32_MSW:
            value = (value << 16) | int(data[offset + 1])
        if self.options:
            return self.options.get(value)
        native = self._to_native(value)
        if (
            self.table is Table.INPUT
            and self.device_class == "temperature"
            and native == MISSING_TEMPERATURE_SENTINEL
        ):
            return None
        return native

    def encode_write(self, value: Value) -> RawValue:
        """Encode an exact, representable wire value without rounding or wrapping."""
        if self.command:
            raise ValueError(f"Command is not a setting: {self.key}")
        if self.table is Table.COIL and isinstance(value, bool):
            return value
        if self.table is Table.HOLDING:
            if self.options and isinstance(value, str):
                if (
                    raw := next(
                        (r for r, o in self.options.items() if o == value), None
                    )
                ) is not None:
                    return raw
            elif not self.options and is_number(value):
                raw_num = self._to_wire(value)
                nearest = round(raw_num)
                low, high = self._wire_bounds()
                if low <= nearest <= high and abs(raw_num - nearest) * 10**9 <= 1:
                    return nearest & 0xFFFF
        raise ValueError(f"Unsupported value for {self.key}")


def _parse_features(raw: Sequence[str | Sequence[str]]) -> FeatureGroups:
    return tuple(
        frozenset((Feature(item),))
        if isinstance(item, str)
        else frozenset(Feature(v) for v in item)
        for item in raw
    )


_NO_OPTIONS: Final[Mapping[int, str]] = MappingProxyType({})


def _parse_register(table: Table, key: str, raw: Mapping[str, Any]) -> Register:
    scale: int = raw.get("scale", 1)
    unit: str | None = raw.get("unit")
    options: Mapping[int, str] = raw.get("options", {})
    features = _parse_features(raw.get("features", ()))
    installer = bool(raw.get("installer", False))
    command = bool(raw.get("command", False))
    gear_limit = bool(raw.get("gear_limit", False))
    writable = table in (Table.COIL, Table.HOLDING)
    device_class: str | None = raw.get(
        "device_class", _UNIT_DEVICE_CLASS.get(unit or "")
    )
    alarm_bit = table is Table.DISCRETE and device_class in ("problem", "safety")
    state_class: str | None = raw.get(
        "state_class",
        ("total_increasing" if unit in ("h", "kWh") else "measurement")
        if table is Table.INPUT and unit and not options
        else None,
    )
    precision: int | None = None
    if state_class is not None:
        if scale == 1:
            precision = 0
        elif scale == 10 or unit in ("%", "V"):
            precision = 1
        elif device_class is None and unit is None:
            precision = 2
    return Register(
        key=key,
        table=table,
        address=raw["address"],
        format=Format(raw.get("format", "bit" if table.is_bit else "u16")),
        scale=scale,
        multiplier=raw.get("multiplier", 1),
        offset=raw.get("offset", 0),
        options=(
            MappingProxyType(dict(sorted(options.items()))) if options else _NO_OPTIONS
        ),
        features=features,
        installer=installer,
        enabled=bool(raw.get("enabled", not (features or installer or alarm_bit))),
        category=raw.get(
            "category",
            "diagnostic"
            if (command or table is Table.DISCRETE)
            else "config"
            if writable
            else None,
        ),
        device_class=device_class,
        unit=unit,
        state_class=state_class,
        precision=raw.get("precision", precision),
        minimum=raw.get("min", 1 if gear_limit else None),
        maximum=raw.get("max"),
        command=command,
        gear_limit=gear_limit,
        requires_standby=bool(raw.get("requires_standby", False)),
        always_write=bool(raw.get("always_write", False)),
    )


@cache
def load_map(profile: Profile) -> tuple[Register, ...]:
    """Merge model overrides and additions into the shared Thermia definitions."""
    merged: dict[str, dict[str, dict[str, Any]]] = {}
    for name in ("common", profile.value):
        with (MAP_DIRECTORY / f"{name}.yaml").open(encoding="utf-8") as stream:
            doc: dict[str, dict[str, dict[str, Any]]] = yaml.load(
                stream, Loader=_YAML_LOADER
            )
        for table, entries in doc.items():
            section = merged.setdefault(table, {})
            for key, fields in entries.items():
                section[key] = section.get(key, {}) | fields
    return tuple(
        sorted(
            (
                _parse_register(Table(table), key, fields)
                for table, entries in merged.items()
                for key, fields in entries.items()
            ),
            key=lambda reg: (reg.table, reg.address),
        )
    )


@dataclass(frozen=True, slots=True)
class ReadBlock:
    """A contiguous read contained in one address table."""

    table: Table
    address: int
    count: int
    registers: tuple[Register, ...]


_NO_MAX_READ: Final[Mapping[Table, int]] = MappingProxyType({})


def plan_reads(
    registers: Iterable[Register],
    split_before: AbstractSet[tuple[Table, int]] = frozenset(),
    max_read: Mapping[Table, int] = _NO_MAX_READ,
    excluded: AbstractSet[tuple[Table, int]] = frozenset(),
) -> Iterator[ReadBlock]:
    """Batch same-table registers up to read limits, respecting split points."""
    block: list[Register] = []
    start = end = 0
    for r in sorted(registers, key=lambda reg: (reg.table, reg.address)):
        if r.command:
            continue
        last = r.address + r.format.width
        if block and (
            block[0].table is not r.table
            or last - start > max_read.get(r.table, r.table.max_read)
            or (r.table, r.address) in split_before
            or (
                excluded
                and end < r.address
                and any(
                    t is r.table and end <= addr < r.address for t, addr in excluded
                )
            )
        ):
            yield ReadBlock(block[0].table, start, end - start, tuple(block))
            block.clear()
        if not block:
            start = end = r.address
        block.append(r)
        end = max(end, last)
    if block:
        yield ReadBlock(block[0].table, start, end - start, tuple(block))

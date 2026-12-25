"""Load Thermia register definitions and plan reads of contiguous addresses."""

import math
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction
from functools import cache
from pathlib import Path
from typing import Any, Final, TypeGuard

import yaml
from homeassistant.const import Platform

from .const import Feature, Profile

MAP_DIRECTORY = Path(__file__).with_name("register_maps")
# The libyaml parser is an order of magnitude faster than the pure Python one.
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
# Modbus application protocol limits for a single read request.
MAX_REGISTER_READ: Final = 125
MAX_BIT_READ: Final = 2000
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

type RawValue = int | bool
type Value = int | float | bool | str | None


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
    if is_number(value) and value >= 1 and float(value).is_integer():
        return int(value)
    return None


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
        return MAX_BIT_READ if self.is_bit else MAX_REGISTER_READ


class Format(StrEnum):
    """Supported wire formats."""

    BIT = "bit"
    U16 = "u16"
    S16 = "s16"
    U32_LSW = "u32_lsw"
    U32_MSW = "u32_msw"
    # Undocumented energy statistics: kWh below 1000, then whole MWh.
    KWH_MWH = "kwh_mwh"

    @property
    def width(self) -> int:
        """Return the number of addresses used by one value."""
        return 2 if self in (Format.U32_LSW, Format.U32_MSW, Format.KWH_MWH) else 1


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
    options: tuple[tuple[int, str], ...] = ()
    features: tuple[Feature, ...] = ()
    installer: bool = False
    enabled: bool = True
    writable: bool = False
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
        return [option for _, option in self.options]

    def decode(self, data: Sequence[RawValue]) -> Value:
        """Decode an already validated response using the documented format."""
        if self.format is Format.BIT:
            return bool(data[0])
        value = int(data[0])
        if self.format is Format.S16 and value >= 32768:
            value -= 65536
        elif self.format is Format.U32_LSW:
            value |= int(data[1]) << 16
        elif self.format is Format.U32_MSW:
            value = (value << 16) | int(data[1])
        elif self.format is Format.KWH_MWH:
            value += int(data[1]) * 1000
        if self.options:
            return next((option for raw, option in self.options if raw == value), None)
        native = self._to_native_value(value)
        if (
            self.table is Table.INPUT
            and self.device_class == "temperature"
            and native == MISSING_TEMPERATURE_SENTINEL
        ):
            return None
        return native

    def _to_native_value(self, value: int) -> int | float:
        value = (value + self.offset * self.scale) * self.multiplier
        return value if self.scale == 1 else value / self.scale

    def _to_wire_value(self, value: float) -> Fraction:
        return (Fraction(str(value)) / self.multiplier - self.offset) * self.scale

    @property
    def numeric_wire_bounds(self) -> tuple[int, int]:
        """Return the documented bounds of a scalar as a register value."""
        if self.format is Format.S16:
            low, high = -32768, 32767
        elif self.format is Format.U16:
            low, high = 0, 65535
            if self.table is Table.HOLDING and self.unit == "%":
                high = 100 * self.scale
        else:
            raise ValueError(f"Not a single scalar register: {self.key}")
        if self.minimum is not None:
            low = max(low, math.ceil(self._to_wire_value(self.minimum)))
        if self.maximum is not None:
            high = min(high, math.floor(self._to_wire_value(self.maximum)))
        return low, high

    @property
    def numeric_native_bounds(self) -> tuple[float, float]:
        """Return the scalar bounds in the displayed engineering unit."""
        low, high = self.numeric_wire_bounds
        return float(self._to_native_value(low)), float(self._to_native_value(high))

    def encode_write(self, value: Value) -> RawValue:
        """Encode an exact, representable wire value without rounding or wrapping."""
        if self.command:
            raise ValueError(f"Command is not a setting: {self.key}")
        if self.table is Table.COIL and isinstance(value, bool):
            return value
        if self.table is Table.HOLDING:
            if self.options and isinstance(value, str):
                for raw, option in self.options:
                    if value == option:
                        return raw
            elif not self.options and is_number(value):
                raw_number = self._to_wire_value(value)
                low, high = self.numeric_wire_bounds
                if low <= raw_number <= high and raw_number.denominator == 1:
                    return raw_number.numerator & 0xFFFF
        raise ValueError(f"Unsupported value for {self.key}")


def _load_file(name: str) -> dict[str, dict[str, Any]]:
    with (MAP_DIRECTORY / f"{name}.yaml").open(encoding="utf-8") as stream:
        data: dict[str, dict[str, Any]] = yaml.load(stream, Loader=_YAML_LOADER)
    return data


def _default_precision(fields: Mapping[str, Any]) -> int | None:
    """Match the display precision to the register's native resolution."""
    if fields.get("state_class") is None:
        return None
    scale = fields.get("scale", 1)
    if scale == 1:
        return 0
    if scale == 10 or fields.get("unit") == "%":
        return 1
    if fields.get("device_class") is None and fields.get("unit") is None:
        return 2
    return None


def _parse_register(key: str, fields: Mapping[str, Any]) -> Register:
    table = Table(fields["table"])
    fmt = Format(fields.get("format", "bit" if table.is_bit else "u16"))
    features = tuple(Feature(v) for v in fields.get("features", ()))
    installer = bool(fields.get("installer", False))
    options_map: Mapping[int, str] = fields.get("options", {})
    return Register(
        key,
        table,
        fields["address"],
        fmt,
        scale=fields.get("scale", 1),
        multiplier=fields.get("multiplier", 1),
        offset=fields.get("offset", 0),
        options=tuple(sorted(options_map.items())),
        features=features,
        installer=installer,
        enabled=fields.get("enabled", not (features or installer)),
        writable=fields.get("writable", table in (Table.COIL, Table.HOLDING)),
        category=fields.get("category"),
        device_class=fields.get("device_class"),
        unit=fields.get("unit"),
        state_class=fields.get("state_class"),
        precision=fields.get("precision", _default_precision(fields)),
        minimum=fields.get("min"),
        maximum=fields.get("max"),
        command=fields.get("command", False),
        gear_limit=fields.get("gear_limit", False),
        requires_standby=fields.get("requires_standby", False),
        always_write=fields.get("always_write", False),
    )


@cache
def load_map(profile: Profile) -> tuple[Register, ...]:
    """Merge model overrides and additions into the shared Thermia definitions."""
    common = _load_file("common")
    for key, fields in _load_file(profile.value).items():
        common[key] = common.get(key, {}) | fields
    return tuple(_parse_register(key, fields) for key, fields in common.items())


@dataclass(frozen=True, slots=True)
class ReadBlock:
    """A contiguous read contained in one address table."""

    table: Table
    address: int
    count: int
    registers: tuple[Register, ...]


def plan_reads(registers: Iterable[Register]) -> Iterator[ReadBlock]:
    """Batch adjacent values without crossing address holes or tables."""
    block: list[Register] = []
    start = end = 0
    for register in sorted(registers, key=lambda r: (r.table, r.address)):
        if register.command:
            continue
        last = register.address + register.format.width
        if block and (
            block[0].table is not register.table
            or register.address > end
            or last - start > register.table.max_read
        ):
            yield ReadBlock(block[0].table, start, end - start, tuple(block))
            block.clear()
        if not block:
            start = end = register.address
        block.append(register)
        end = max(end, last)
    if block:
        yield ReadBlock(block[0].table, start, end - start, tuple(block))

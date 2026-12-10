"""Derived COP calculations, bitfield decoders, and the active alarm."""

from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Final, Literal, NamedTuple, TypedDict

from .const import Feature
from .registers import Register, Table, Value, is_int, is_number

REALTIME_COP_KEY: Final = "cop_real_time"
ALARM_KEY: Final = "alarm"
NO_ALARM: Final = "none"
OTHER_ALARM: Final = "other"

DEMAND_MODES: Final = ("heat", "cooling", "hot_water", "pool")
COP_MODES: Final = (*DEMAND_MODES, "combined")
NATURAL_DEMAND_MODES: Final = ("heat", "hot_water", "pool")
NATURAL_SOURCE_MODES: Final = (*NATURAL_DEMAND_MODES, "combined")
COP_PERIODS: Final = ("daily", "30_day", "365_day")
MODE_FEATURES: Final[dict[str, tuple[Feature, ...]]] = {
    "cooling": (Feature.ACTIVE_COOLING, Feature.PASSIVE_COOLING),
    "pool": (Feature.POOL,),
}

COP_DEMAND_KEY: Final = "first_prioritised_demand"
COP_POWER_OUTPUT_KEY: Final = "power_output_combined"
COP_POWER_CONSUMED_KEY: Final = "power_consumption_combined"
COP_POWER_KEYS: Final = frozenset((COP_POWER_OUTPUT_KEY, COP_POWER_CONSUMED_KEY))
COP_REGISTER_KEYS: Final = frozenset((COP_DEMAND_KEY, *COP_POWER_KEYS))

# Demands without a mode (defrost, manual operation, standby, no demand, off)
# only count toward the combined totals.
DEMAND_TO_COP_MODE: Final = {
    "heat": "heat",
    "active_cooling": "cooling",
    "passive_cooling": "cooling",
    "hot_water": "hot_water",
    "anti_legionella": "hot_water",
    "pool": "pool",
}

# Raised together with the specific alarms, which they do not identify.
SUMMARY_ALARM_KEYS: Final = (
    "sum_alarm",
    "alarm_active_class_a",
    "alarm_active_class_b",
    "alarm_active_class_c",
    "alarm_active_class_d_genesis_secondary",
    "alarm_active_class_e_legacy_secondary",
)
SECONDARY_COMBINED_ALARM_BITFIELD_KEYS: Final = frozenset(
    (
        "legacy_heat_pump_reporting_alarm_bit_field",
        "primary_unit_alarm_the_combined_output_of_all_class_d_alarms",
        "primary_unit_alarm_the_combined_output_of_all_class_e_alarms",
    )
)
SECONDARY_ALARM_BITFIELD_KEYS: Final = (
    SECONDARY_COMBINED_ALARM_BITFIELD_KEYS
    | frozenset(
        (
            "primary_unit_alarm_the_primary_unit_has_lost_communication_with_one_or_more_genesis_secondaries",
            "primary_unit_alarm_class_a_alarm_detected_on_the_genesis_secondary_heat_pump_unit",
            "primary_unit_alarm_class_b_alarm_detected_on_the_genesis_secondary_heat_pump_unit",
            "primary_unit_alarm_general_legacy_heat_pump_alarm",
            "primary_unit_alarm_the_primary_unit_can_not_communicate_with_the_corresponding_expansion_card_for_the_legacy_heat_pump",
        )
    )
)

DEMAND_BITFIELD_KEY: Final = "currently_running_all_running_demands_bit_field"
DEMAND_BITFIELD_BITS: Final[dict[int, str]] = {
    0: "manual_operation",
    1: "defrost",
    2: "hot_water",
    3: "heat",
    4: "active_cooling",
    5: "pool",
    6: "anti_legionella",
    7: "passive_cooling",
    9: "standby",
    10: "no_demand",
    11: "off",
}
UNIT_BITFIELD_KEYS: Final = SECONDARY_ALARM_BITFIELD_KEYS | frozenset(
    (
        "legacy_heat_pump_compressor_running_bit_field",
        "legacy_heat_pump_start_signal_bit_field",
        "legacy_heat_pump_tap_water_signal_bit_field",
    )
)

type DerivedKind = Literal["cop", "energy", "power", "alarm"]


class DerivedSpec(NamedTuple):
    """Declarative metadata and polling dependencies for one derived sensor."""

    key: str
    kind: DerivedKind
    enabled: bool = True
    features: tuple[Feature, ...] = ()
    deps: frozenset[str] = frozenset()


_DERIVED_GROUPS: Final[
    tuple[tuple[str, DerivedKind, tuple[str, ...], str | None], ...]
] = (
    *(
        (f"cop_{p}", "cop", COP_MODES, None if p == "daily" else "")
        for p in COP_PERIODS
    ),
    ("delivered_energy", "energy", COP_MODES, "combined"),
    ("consumed_electricity", "energy", COP_MODES, "combined"),
    ("natural_source_energy", "energy", NATURAL_SOURCE_MODES, "combined"),
    ("power_output", "power", DEMAND_MODES, None),
    ("power_consumption", "power", DEMAND_MODES, None),
    ("natural_source_power", "power", NATURAL_SOURCE_MODES, "combined"),
)
DERIVED_SENSORS: Final = (
    DerivedSpec(REALTIME_COP_KEY, "cop", deps=COP_POWER_KEYS),
    *(
        DerivedSpec(
            f"{prefix}_{mode}",
            kind,
            enabled=only_enabled is None or mode == only_enabled,
            features=MODE_FEATURES.get(mode, ()),
            deps=COP_REGISTER_KEYS,
        )
        for prefix, kind, modes, only_enabled in _DERIVED_GROUPS
        for mode in modes
    ),
    DerivedSpec(ALARM_KEY, "alarm"),
)
DERIVED_SENSOR_KEYS: Final = frozenset(spec.key for spec in DERIVED_SENSORS)


class CopEnergy(NamedTuple):
    """Thermal output, electricity used, and natural-source heat, all in kWh."""

    delivered: float = 0.0
    consumed: float = 0.0
    natural_source: float = 0.0

    @property
    def cop(self) -> float | None:
        """Return the ratio of delivered energy to consumed electricity."""
        return round(self.delivered / self.consumed, 2) if self.consumed else None

    def add(self, other: CopEnergy) -> CopEnergy:
        """Return the component-wise sum of two energy records."""
        return CopEnergy(
            self.delivered + other.delivered,
            self.consumed + other.consumed,
            self.natural_source + other.natural_source,
        )


NO_ENERGY: Final = CopEnergy()


class _PowerSample(NamedTuple):
    timestamp: datetime
    demand: str
    output: float
    consumed: float
    natural_source: float

    def energy(self, seconds: float) -> CopEnergy:
        hours = seconds / 3_600_000  # Power is in W and energy in kWh.
        return CopEnergy(
            self.output * hours, self.consumed * hours, self.natural_source * hours
        )


def _add_energy(target: dict[str, CopEnergy], demand: str, energy: CopEnergy) -> None:
    for mode in ("combined", DEMAND_TO_COP_MODE.get(demand)):
        if mode:
            target[mode] = target.get(mode, NO_ENERGY).add(energy)


class CopStorageData(TypedDict):
    """Persisted rolling daily buckets and cumulative lifetime kWh totals."""

    days: dict[str, dict[str, tuple[float, float, float]]]
    totals: dict[str, tuple[float, float, float]]


class CopTracker:
    """Integrate power over observed intervals and aggregate rolling daily buckets."""

    def __init__(self) -> None:
        self._buckets: dict[date, dict[str, CopEnergy]] = {}
        self.totals: dict[str, CopEnergy] = dict.fromkeys(COP_MODES, NO_ENERGY)
        self._previous: _PowerSample | None = None

    def reset_sample(self) -> None:
        """Stop integrating across a failed poll, without clearing energy totals."""
        self._previous = None

    def _accumulate(self, previous: _PowerSample, now: datetime) -> bool:
        start, end = previous.timestamp.astimezone(UTC), now.astimezone(UTC)
        elapsed = end - start
        if not timedelta(0) < elapsed <= timedelta(seconds=30) or not (
            previous.output or previous.consumed
        ):
            return False
        total = elapsed.total_seconds()
        _add_energy(self.totals, previous.demand, previous.energy(total))
        # Split intervals crossing local midnight while measuring duration in UTC.
        local_day = previous.timestamp.astimezone(now.tzinfo).date()
        now_day = now.date()
        slices: tuple[tuple[date, float], ...] = ((now_day, total),)
        if local_day < now_day:
            midnight = datetime.combine(now_day, time.min, now.tzinfo).astimezone(UTC)
            before = min(max(0.0, (midnight - start).total_seconds()), total)
            slices = ((local_day, before), (now_day, total - before))
        for day, seconds in slices:
            if seconds > 0:
                _add_energy(
                    self._buckets.setdefault(day, {}),
                    previous.demand,
                    previous.energy(seconds),
                )
        return True

    def _prune(self, today: date) -> bool:
        oldest = today - timedelta(days=364)
        expired = [day for day in self._buckets if not oldest <= day <= today]
        for day in expired:
            del self._buckets[day]
        return bool(expired)

    def period_energy(self, today: date) -> dict[str, CopEnergy]:
        """Return the energy behind each daily, 30-day, and 365-day COP."""
        self._prune(today)
        month_start = today - timedelta(days=29)
        totals = {
            f"cop_{period}_{mode}": NO_ENERGY
            for period in COP_PERIODS
            for mode in COP_MODES
        }
        for day, bucket in self._buckets.items():
            periods = (
                COP_PERIODS
                if day == today
                else ("30_day", "365_day")
                if day >= month_start
                else ("365_day",)
            )
            for mode, energy in bucket.items():
                for period in periods:
                    key = f"cop_{period}_{mode}"
                    totals[key] = totals[key].add(energy)
        return totals

    def update(
        self,
        now: datetime,
        data: dict[str, Value],
        include_keys: AbstractSet[str] | None = None,
    ) -> bool:
        """Publish COPs and kWh readings; return whether persisted totals changed."""
        previous, self._previous = self._previous, None
        output = data.get(COP_POWER_OUTPUT_KEY)
        consumed = data.get(COP_POWER_CONSUMED_KEY)
        derived: dict[str, Value] = {}

        if data.keys() >= COP_POWER_KEYS:
            derived[REALTIME_COP_KEY] = (
                round(output / consumed, 2)
                if is_number(output)
                and is_number(consumed)
                and min(output, consumed) > 0
                else None
            )
        if not data.keys() >= COP_REGISTER_KEYS:
            if include_keys is None or REALTIME_COP_KEY in include_keys:
                data.update(derived)
            return False

        demand = data[COP_DEMAND_KEY]
        active_mode = (
            DEMAND_TO_COP_MODE.get(demand) if isinstance(demand, str) else None
        )
        changed = False
        natural: float | None = None
        if (
            isinstance(demand, str)
            and is_number(output)
            and is_number(consumed)
            and min(output, consumed) >= 0
        ):
            natural_value = (
                max(0.0, float(output) - float(consumed))
                if active_mode in NATURAL_DEMAND_MODES
                else 0.0
            )
            natural = natural_value
            self._previous = _PowerSample(
                now, demand, float(output), float(consumed), natural_value
            )
            if previous is not None:
                changed = self._accumulate(previous, now)

        # Power is attributed to the first prioritised demand; other modes read 0 W.
        derived["natural_source_power_combined"] = natural
        for prefix, power, modes in (
            ("power_output", output, DEMAND_MODES),
            ("power_consumption", consumed, DEMAND_MODES),
            ("natural_source_power", natural, NATURAL_DEMAND_MODES),
        ):
            active = (
                float(power) if isinstance(demand, str) and is_number(power) else None
            )
            for mode in modes:
                derived[f"{prefix}_{mode}"] = (
                    None if active is None else active if active_mode == mode else 0.0
                )

        today = now.date()
        expired = self._prune(today)
        derived.update(
            (key, energy.cop) for key, energy in self.period_energy(today).items()
        )
        for mode, total in self.totals.items():
            derived[f"delivered_energy_{mode}"] = round(total.delivered, 2)
            derived[f"consumed_electricity_{mode}"] = round(total.consumed, 2)
            if mode in NATURAL_SOURCE_MODES:
                derived[f"natural_source_energy_{mode}"] = round(
                    total.natural_source, 2
                )

        data.update(
            derived
            if include_keys is None
            else {k: v for k, v in derived.items() if k in include_keys}
        )
        return changed or expired

    def snapshot(self) -> CopStorageData:
        """Serialize daily kWh buckets and cumulative totals."""
        return {
            "days": {
                day.isoformat(): dict(bucket) for day, bucket in self._buckets.items()
            },
            "totals": {
                mode: energy
                for mode, energy in self.totals.items()
                if energy != NO_ENERGY
            },
        }

    def restore(self, today: date, data: CopStorageData) -> None:
        """Restore in-window buckets and cumulative totals without offline imputation."""
        oldest = today - timedelta(days=364)
        for day_iso, bucket in data["days"].items():
            if oldest <= (day := date.fromisoformat(day_iso)) <= today:
                self._buckets[day] = {
                    mode: CopEnergy(*values) for mode, values in bucket.items()
                }
        for mode, values in data["totals"].items():
            self.totals[mode] = CopEnergy(*values)


def bitfield_units(bitmask: int) -> list[int]:
    """Return 1-based secondary unit numbers set in a 16-bit unit bitfield."""
    return [bit + 1 for bit in range(16) if bitmask & (1 << bit)]


def demand_bitfield_keys(bitmask: int) -> list[str]:
    """Return the running demands in the Genesis demand bitfield (*6), in bit order."""
    return [name for bit, name in DEMAND_BITFIELD_BITS.items() if bitmask & (1 << bit)]


def is_alarm(register: Register) -> bool:
    """Return whether the register reports one specific alarm."""
    return register.key in SECONDARY_ALARM_BITFIELD_KEYS or (
        register.table is Table.DISCRETE
        and register.device_class in ("problem", "safety")
        and register.key not in SUMMARY_ALARM_KEYS
    )


@dataclass(frozen=True, slots=True)
class AlarmSnapshot:
    """Register keys of the alarms and summary alarms active in one poll."""

    alarms: tuple[str, ...] = ()
    summaries: tuple[str, ...] = ()

    @property
    def raised(self) -> bool:
        """Return whether any alarm is active."""
        return bool(self.alarms or self.summaries)

    @property
    def state(self) -> str:
        """Return the first active alarm, or whether an unlisted one is raised."""
        return (
            self.alarms[0]
            if self.alarms
            else OTHER_ALARM
            if self.summaries
            else NO_ALARM
        )


def build_alarm_snapshot(
    alarm_registers: tuple[Register, ...], data: Mapping[str, Value]
) -> AlarmSnapshot:
    """Collect the active alarms, in register order, and summary alarms."""
    return AlarmSnapshot(
        alarms=tuple(
            r.key
            for r in alarm_registers
            if (v := data.get(r.key)) is True or (is_int(v) and v > 0)
        ),
        summaries=tuple(k for k in SUMMARY_ALARM_KEYS if data.get(k) is True),
    )

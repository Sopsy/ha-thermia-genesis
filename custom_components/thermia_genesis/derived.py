"""Derived COP calculations, bitfield decoders, and the active alarm."""

from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Final, TypedDict

from .const import Feature
from .registers import Register, Table, Value, is_int, is_number

REALTIME_COP_KEY: Final = "cop_real_time"
ALARM_KEY: Final = "alarm"
NO_ALARM: Final = "none"
OTHER_ALARM: Final = "other"

COP_MODES: Final = ("heat", "cooling", "hot_water", "pool", "combined")
DEMAND_MODES: Final = ("heat", "cooling", "hot_water", "pool")
NATURAL_SOURCE_MODES: Final = ("heat", "hot_water", "pool", "combined")
COP_PERIODS: Final = ("daily", "30_day", "365_day")
PERIOD_COP_KEYS: Final = tuple(
    f"cop_{period}_{mode}" for period in COP_PERIODS for mode in COP_MODES
)
COP_SENSOR_KEYS: Final = frozenset((REALTIME_COP_KEY, *PERIOD_COP_KEYS))
DELIVERED_ENERGY_KEYS: Final = tuple(f"delivered_energy_{mode}" for mode in COP_MODES)
CONSUMED_ENERGY_KEYS: Final = tuple(
    f"consumed_electricity_{mode}" for mode in COP_MODES
)
NATURAL_SOURCE_ENERGY_KEYS: Final = tuple(
    f"natural_source_energy_{mode}" for mode in NATURAL_SOURCE_MODES
)
ENERGY_SENSOR_KEYS: Final = (
    *DELIVERED_ENERGY_KEYS,
    *CONSUMED_ENERGY_KEYS,
    *NATURAL_SOURCE_ENERGY_KEYS,
)
ENERGY_SENSOR_KEY_SET: Final = frozenset(ENERGY_SENSOR_KEYS)
# Live power split by demand; the combined output and consumption are the
# heat pump's own registers, so only the per-demand values are derived.
NATURAL_SOURCE_POWER_KEYS: Final = tuple(
    f"natural_source_power_{mode}" for mode in NATURAL_SOURCE_MODES
)
POWER_SENSOR_KEYS: Final = (
    *(f"power_output_{mode}" for mode in DEMAND_MODES),
    *(f"power_consumption_{mode}" for mode in DEMAND_MODES),
    *NATURAL_SOURCE_POWER_KEYS,
)
POWER_SENSOR_KEY_SET: Final = frozenset(POWER_SENSOR_KEYS)
DEMAND_POWER_DERIVED_KEYS: Final = frozenset(
    (*PERIOD_COP_KEYS, *ENERGY_SENSOR_KEYS, *POWER_SENSOR_KEYS)
)
ALL_DERIVED_KEYS: Final = (
    REALTIME_COP_KEY,
    *PERIOD_COP_KEYS,
    *ENERGY_SENSOR_KEYS,
    *POWER_SENSOR_KEYS,
    ALARM_KEY,
)
DERIVED_SENSOR_KEYS: Final = frozenset(ALL_DERIVED_KEYS)
DEFAULT_DISABLED_DERIVED_KEYS: Final = frozenset(
    (
        *(key for key in PERIOD_COP_KEYS if not key.startswith("cop_daily_")),
        # Per-mode energy and natural source power; the combined ones stay enabled.
        *(
            key
            for key in (*ENERGY_SENSOR_KEYS, *NATURAL_SOURCE_POWER_KEYS)
            if not key.endswith("_combined")
        ),
    )
)
MODE_FEATURES: Final[dict[str, tuple[Feature, ...]]] = {
    "cooling": (Feature.ACTIVE_COOLING, Feature.PASSIVE_COOLING),
    "pool": (Feature.POOL,),
}
DERIVED_SENSOR_FEATURES: Final[dict[str, tuple[Feature, ...]]] = {
    key: features
    for mode, features in MODE_FEATURES.items()
    for key in ALL_DERIVED_KEYS
    if key.endswith(f"_{mode}")
}
MONTHLY_COP_WINDOW_DAYS: Final = 30
YEARLY_COP_WINDOW_DAYS: Final = 365
MAX_COP_SAMPLE_GAP: Final = timedelta(seconds=30)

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
DISCRETE_ALARM_DEVICE_CLASSES: Final = frozenset(("problem", "safety"))
SECONDARY_ALARM_BITFIELD_KEYS: Final = frozenset(
    (
        "primary_unit_alarm_the_combined_output_of_all_class_d_alarms",
        "primary_unit_alarm_the_primary_unit_has_lost_communication_with_one_or_more_genesis_secondaries",
        "primary_unit_alarm_class_a_alarm_detected_on_the_genesis_secondary_heat_pump_unit",
        "primary_unit_alarm_class_b_alarm_detected_on_the_genesis_secondary_heat_pump_unit",
        "legacy_heat_pump_reporting_alarm_bit_field",
        "primary_unit_alarm_the_combined_output_of_all_class_e_alarms",
        "primary_unit_alarm_general_legacy_heat_pump_alarm",
        "primary_unit_alarm_the_primary_unit_can_not_communicate_with_the_corresponding_expansion_card_for_the_legacy_heat_pump",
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
LEGACY_OPERATIONAL_BITFIELD_KEYS: Final = (
    "legacy_heat_pump_compressor_running_bit_field",
    "legacy_heat_pump_start_signal_bit_field",
    "legacy_heat_pump_tap_water_signal_bit_field",
)
UNIT_BITFIELD_KEYS: Final = SECONDARY_ALARM_BITFIELD_KEYS | frozenset(
    LEGACY_OPERATIONAL_BITFIELD_KEYS
)


def active_derived_keys(features: frozenset[Feature]) -> tuple[str, ...]:
    """Return derived sensor keys exposed for the selected optional features."""
    return tuple(
        key
        for key in ALL_DERIVED_KEYS
        if not (required := DERIVED_SENSOR_FEATURES.get(key))
        or any(feature in features for feature in required)
    )


type CopEnergyTuple = tuple[float, float, float]


@dataclass(frozen=True, slots=True)
class CopEnergy:
    """Thermal output, electricity used and natural-source heat, all in kWh."""

    delivered: float = 0.0
    consumed: float = 0.0
    natural_source: float = 0.0

    @property
    def cop(self) -> float | None:
        """Return the ratio of delivered energy to consumed electricity."""
        return round(self.delivered / self.consumed, 2) if self.consumed else None

    def __add__(self, other: CopEnergy) -> CopEnergy:
        return CopEnergy(
            self.delivered + other.delivered,
            self.consumed + other.consumed,
            self.natural_source + other.natural_source,
        )

    def as_tuple(self) -> CopEnergyTuple:
        """Return the stored representation."""
        return self.delivered, self.consumed, self.natural_source


NO_ENERGY: Final = CopEnergy()


def _add_energy(target: dict[str, CopEnergy], demand: str, energy: CopEnergy) -> None:
    """Add energy to the combined total and to the demand's own mode."""
    for mode in ("combined", DEMAND_TO_COP_MODE.get(demand)):
        if mode:
            target[mode] = target.get(mode, NO_ENERGY) + energy


@dataclass(frozen=True, slots=True)
class _PowerSample:
    timestamp: datetime
    demand: str
    output: float
    consumed: float

    @property
    def natural_source(self) -> float:
        if DEMAND_TO_COP_MODE.get(self.demand) not in ("heat", "hot_water", "pool"):
            return 0.0
        return max(0.0, self.output - self.consumed)

    def energy(self, seconds: float) -> CopEnergy:
        # Power is in W and energy in kWh.
        hours = seconds / 3600 / 1000
        return CopEnergy(
            self.output * hours, self.consumed * hours, self.natural_source * hours
        )


class CopStorageData(TypedDict):
    """Persisted rolling daily buckets and cumulative lifetime kWh totals."""

    days: dict[str, dict[str, CopEnergyTuple]]
    totals: dict[str, CopEnergyTuple]


def _first_day_to_keep(today: date) -> date:
    return today - timedelta(days=YEARLY_COP_WINDOW_DAYS - 1)


class CopTracker:
    """Integrate power over observed intervals and aggregate rolling daily buckets."""

    def __init__(self) -> None:
        self._buckets: dict[date, dict[str, CopEnergy]] = {}
        self.totals: dict[str, CopEnergy] = dict.fromkeys(COP_MODES, NO_ENERGY)
        self._previous: _PowerSample | None = None
        # Energy of the completed days in each rolling window, summed once a day.
        self._history: dict[str, CopEnergy] = {}
        self._history_day: date | None = None

    def reset_sample(self) -> None:
        """Stop integrating across a failed poll, without clearing energy totals."""
        self._previous = None

    def _add_bucket(self, day: date, demand: str, energy: CopEnergy) -> None:
        _add_energy(self._buckets.setdefault(day, {}), demand, energy)

    def _accumulate(self, previous: _PowerSample, now: datetime) -> bool:
        start = previous.timestamp.astimezone(UTC)
        end = now.astimezone(UTC)
        elapsed = end - start
        if not timedelta(0) < elapsed <= MAX_COP_SAMPLE_GAP or not (
            previous.output or previous.consumed
        ):
            return False

        total_seconds = elapsed.total_seconds()
        _add_energy(self.totals, previous.demand, previous.energy(total_seconds))

        # Use the last observed power and demand until the next poll, splitting
        # at local midnight in the active timezone while measuring time in UTC.
        local_day = previous.timestamp.astimezone(now.tzinfo).date()
        now_day = now.date()
        if local_day < now_day:
            midnight = datetime.combine(now_day, time.min, now.tzinfo).astimezone(UTC)
            before_seconds = min(
                max(0.0, (midnight - start).total_seconds()),
                total_seconds,
            )
            after_seconds = total_seconds - before_seconds
            if before_seconds > 0:
                self._add_bucket(
                    local_day, previous.demand, previous.energy(before_seconds)
                )
                # The finished day joins the rolling windows on the next refresh.
                self._history_day = None
            if after_seconds > 0:
                self._add_bucket(
                    now_day, previous.demand, previous.energy(after_seconds)
                )
        else:
            self._add_bucket(now_day, previous.demand, previous.energy(total_seconds))
        return True

    def _refresh_history(self, today: date) -> bool:
        """Expire old buckets and re-sum the completed days once per day."""
        if self._history_day == today:
            return False
        oldest = _first_day_to_keep(today)
        expired = [day for day in self._buckets if not oldest <= day <= today]
        for day in expired:
            del self._buckets[day]
        month_start = today - timedelta(days=MONTHLY_COP_WINDOW_DAYS - 1)
        history: dict[str, CopEnergy] = {}
        for day, bucket in self._buckets.items():
            if day == today:
                continue
            for mode, energy in bucket.items():
                yearly = f"cop_365_day_{mode}"
                history[yearly] = history.get(yearly, NO_ENERGY) + energy
                if day >= month_start:
                    monthly = f"cop_30_day_{mode}"
                    history[monthly] = history.get(monthly, NO_ENERGY) + energy
        self._history = history
        self._history_day = today
        return bool(expired)

    def period_energy(self, today: date) -> dict[str, CopEnergy]:
        """Return the energy behind each daily, 30-day, and 365-day COP."""
        self._refresh_history(today)
        current = self._buckets.get(today, {})
        energy: dict[str, CopEnergy] = {}
        for mode in COP_MODES:
            today_energy = current.get(mode, NO_ENERGY)
            energy[f"cop_daily_{mode}"] = today_energy
            for period in ("30_day", "365_day"):
                key = f"cop_{period}_{mode}"
                energy[key] = self._history.get(key, NO_ENERGY) + today_energy
        return energy

    def update(
        self,
        now: datetime,
        data: dict[str, Value],
        include_keys: AbstractSet[str] | None = None,
    ) -> bool:
        """Publish COPs and kWh readings; return whether persisted totals changed."""

        def wanted(key: str) -> bool:
            return include_keys is None or key in include_keys

        previous = self._previous
        self.reset_sample()
        output = data.get(COP_POWER_OUTPUT_KEY)
        consumed = data.get(COP_POWER_CONSUMED_KEY)
        if data.keys() >= COP_POWER_KEYS and wanted(REALTIME_COP_KEY):
            data[REALTIME_COP_KEY] = (
                round(output / consumed, 2)
                if is_number(output)
                and is_number(consumed)
                and min(output, consumed) > 0
                else None
            )
        if not data.keys() >= COP_REGISTER_KEYS:
            return False
        demand = data[COP_DEMAND_KEY]
        changed = False
        if (
            isinstance(demand, str)
            and is_number(output)
            and is_number(consumed)
            and min(output, consumed) >= 0
        ):
            self._previous = _PowerSample(now, demand, float(output), float(consumed))
            if previous is not None:
                changed = self._accumulate(previous, now)

        # Power is attributed to the first prioritised demand; the other
        # modes report zero rather than unknown while the demand is known.
        active_mode = (
            DEMAND_TO_COP_MODE.get(demand) if isinstance(demand, str) else None
        )
        natural_source = self._previous.natural_source if self._previous else None
        if wanted(natural_key := "natural_source_power_combined"):
            data[natural_key] = natural_source
        for prefix, power in (
            ("power_output", output),
            ("power_consumption", consumed),
            ("natural_source_power", natural_source),
        ):
            for mode in DEMAND_MODES:
                power_key = f"{prefix}_{mode}"
                if power_key not in POWER_SENSOR_KEY_SET or not wanted(power_key):
                    continue
                if not isinstance(demand, str) or not is_number(power):
                    data[power_key] = None
                else:
                    data[power_key] = float(power) if active_mode == mode else 0.0
        today = now.date()
        expired = self._refresh_history(today)
        for key, window in self.period_energy(today).items():
            if wanted(key):
                data[key] = window.cop
        for mode in COP_MODES:
            energy = self.totals[mode]
            if wanted(delivered_key := f"delivered_energy_{mode}"):
                data[delivered_key] = round(energy.delivered, 2)
            if wanted(consumed_key := f"consumed_electricity_{mode}"):
                data[consumed_key] = round(energy.consumed, 2)
            if mode in NATURAL_SOURCE_MODES and wanted(
                natural_key := f"natural_source_energy_{mode}"
            ):
                data[natural_key] = round(energy.natural_source, 2)
        return changed or expired

    def snapshot(self) -> CopStorageData:
        """Serialize daily kWh buckets and cumulative totals."""
        return {
            "days": {
                day.isoformat(): {
                    mode: energy.as_tuple() for mode, energy in bucket.items()
                }
                for day, bucket in self._buckets.items()
            },
            "totals": {
                mode: energy.as_tuple()
                for mode, energy in self.totals.items()
                if energy != NO_ENERGY
            },
        }

    def restore(self, today: date, data: CopStorageData) -> None:
        """Restore in-window buckets and cumulative totals without offline imputation."""
        oldest = _first_day_to_keep(today)
        for day_iso, bucket in data["days"].items():
            if oldest <= (day := date.fromisoformat(day_iso)) <= today:
                self._buckets[day] = {
                    mode: CopEnergy(*values) for mode, values in bucket.items()
                }
        for mode, values in data["totals"].items():
            self.totals[mode] = CopEnergy(*values)
        self._history_day = None


def _set_bits(bitmask: int) -> list[int]:
    return [bit for bit in range(16) if bitmask & (1 << bit)]


def bitfield_units(bitmask: int) -> list[int]:
    """Return 1-based secondary unit numbers set in a 16-bit unit bitfield."""
    return [bit + 1 for bit in _set_bits(bitmask)]


def demand_bitfield_keys(bitmask: int) -> list[str]:
    """Return the running demands in the Genesis demand bitfield (*6), in bit order."""
    return [name for bit, name in DEMAND_BITFIELD_BITS.items() if bitmask & (1 << bit)]


def is_alarm(register: Register) -> bool:
    """Return whether the register reports one specific alarm."""
    return register.key in SECONDARY_ALARM_BITFIELD_KEYS or (
        register.table is Table.DISCRETE
        and register.device_class in DISCRETE_ALARM_DEVICE_CLASSES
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
        if self.alarms:
            return self.alarms[0]
        return OTHER_ALARM if self.summaries else NO_ALARM


def build_alarm_snapshot(
    alarm_registers: tuple[Register, ...], data: Mapping[str, Value]
) -> AlarmSnapshot:
    """Collect the active alarms, in register order, and summary alarms."""
    return AlarmSnapshot(
        alarms=tuple(
            register.key
            for register in alarm_registers
            if (value := data.get(register.key)) is True
            or (is_int(value) and value > 0)
        ),
        summaries=tuple(key for key in SUMMARY_ALARM_KEYS if data.get(key) is True),
    )

"""Derived COP calculations, bitfield decoders, and the active alarm."""

from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Final, Literal, NamedTuple, TypedDict

from .const import Feature, FeatureGroups
from .registers import Register, Table, Value, is_int, is_number

REALTIME_COP_KEY: Final = "cop_real_time"
ALARM_KEY: Final = "alarm"
NO_ALARM: Final = "none"
OTHER_ALARM: Final = "other"

DEMAND_MODES: Final = ("heat", "cooling", "hot_water", "pool")
COP_MODES: Final = (*DEMAND_MODES, "combined")
NATURAL_DEMAND_MODES: Final = ("heat", "hot_water", "pool")
NATURAL_SOURCE_MODES: Final = (*NATURAL_DEMAND_MODES, "combined")
MODE_FEATURES: Final[dict[str, FeatureGroups]] = {
    "cooling": (
        frozenset((Feature.ACTIVE_COOLING,)),
        frozenset((Feature.PASSIVE_COOLING,)),
    ),
    "pool": (frozenset((Feature.POOL,)),),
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
    features: FeatureGroups = ()
    deps: frozenset[str] = frozenset()


_DERIVED_GROUPS: Final[
    tuple[tuple[str, DerivedKind, tuple[str, ...], tuple[str, ...]], ...]
] = (
    ("cop_daily", "cop", COP_MODES, COP_MODES),
    ("cop_30_day", "cop", COP_MODES, ()),
    ("cop_365_day", "cop", COP_MODES, ()),
    ("delivered_energy", "energy", COP_MODES, ("combined",)),
    ("consumed_electricity", "energy", COP_MODES, ("combined",)),
    ("natural_source_energy", "energy", NATURAL_SOURCE_MODES, ("combined",)),
    ("power_output", "power", DEMAND_MODES, DEMAND_MODES),
    ("power_consumption", "power", DEMAND_MODES, DEMAND_MODES),
    ("natural_source_power", "power", NATURAL_SOURCE_MODES, ("combined",)),
)
DERIVED_SENSORS: Final = (
    DerivedSpec(REALTIME_COP_KEY, "cop", deps=COP_POWER_KEYS),
    *(
        DerivedSpec(
            f"{prefix}_{mode}",
            kind,
            enabled=mode in enabled_modes,
            features=MODE_FEATURES.get(mode, ()),
            deps=COP_REGISTER_KEYS,
        )
        for prefix, kind, modes, enabled_modes in _DERIVED_GROUPS
        for mode in modes
    ),
    DerivedSpec(ALARM_KEY, "alarm"),
)
DERIVED_SENSOR_KEYS: Final = frozenset(spec.key for spec in DERIVED_SENSORS)
COP_DERIVED_KEYS: Final = DERIVED_SENSOR_KEYS - {ALARM_KEY}
COP_TRACKED_KEYS: Final = frozenset(
    spec.key
    for spec in DERIVED_SENSORS
    if spec.kind == "energy" or (spec.kind == "cop" and spec.key != REALTIME_COP_KEY)
)
_POWER_MODE_KEYS: Final = tuple(
    (mode, f"power_output_{mode}", f"power_consumption_{mode}") for mode in DEMAND_MODES
)
_NATURAL_POWER_MODE_KEYS: Final = tuple(
    (mode, f"natural_source_power_{mode}") for mode in NATURAL_DEMAND_MODES
)
_MODE_KEYS: Final = tuple(
    (
        mode,
        f"cop_daily_{mode}",
        f"cop_30_day_{mode}",
        f"cop_365_day_{mode}",
        f"delivered_energy_{mode}",
        f"consumed_electricity_{mode}",
        f"natural_source_energy_{mode}" if mode in NATURAL_SOURCE_MODES else None,
    )
    for mode in COP_MODES
)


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


def _parse_energy(raw: object) -> CopEnergy:
    if (
        not isinstance(raw, list | tuple)
        or len(raw) != 3
        or not all(is_number(v) and v >= 0 for v in raw)
    ):
        raise ValueError("Invalid energy record")
    return CopEnergy(float(raw[0]), float(raw[1]), float(raw[2]))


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
        self._day: date | None = None
        self._past_30: dict[str, CopEnergy] = {}
        self._past_365: dict[str, CopEnergy] = {}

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
        energy = previous.energy(total)
        _add_energy(self.totals, previous.demand, energy)
        # Split intervals crossing local midnight while measuring duration in UTC.
        local_day = previous.timestamp.astimezone(now.tzinfo).date()
        now_day = now.date()
        if local_day < now_day:
            midnight = datetime.combine(now_day, time.min, now.tzinfo).astimezone(UTC)
            before = min(max(0.0, (midnight - start).total_seconds()), total)
            for day, seconds in ((local_day, before), (now_day, total - before)):
                if seconds > 0:
                    _add_energy(
                        self._buckets.setdefault(day, {}),
                        previous.demand,
                        previous.energy(seconds),
                    )
            # A historical day bucket changed; refresh cached rolling windows.
            self._day = None
        else:
            _add_energy(self._buckets.setdefault(now_day, {}), previous.demand, energy)
        return True

    def _sync_day(self, today: date) -> bool:
        """Prune expired days and cache rolling <today totals once per calendar day."""
        if today == self._day:
            return False
        oldest = today - timedelta(days=364)
        expired = [day for day in self._buckets if day < oldest]
        for day in expired:
            del self._buckets[day]
        month_start = today - timedelta(days=29)
        past_30: dict[str, CopEnergy] = {}
        past_365: dict[str, CopEnergy] = {}
        for day, bucket in self._buckets.items():
            if day >= today:
                continue
            in_month = day >= month_start
            for mode, energy in bucket.items():
                past_365[mode] = past_365.get(mode, NO_ENERGY).add(energy)
                if in_month:
                    past_30[mode] = past_30.get(mode, NO_ENERGY).add(energy)
        self._past_30 = past_30
        self._past_365 = past_365
        self._day = today
        return bool(expired)

    def update(
        self,
        now: datetime,
        data: dict[str, Value],
        include_keys: AbstractSet[str] | None = None,
    ) -> bool:
        """Publish COPs and kWh readings; return whether persisted totals changed."""
        previous, self._previous = self._previous, None
        wanted = COP_DERIVED_KEYS if include_keys is None else include_keys
        if not wanted:
            return False
        output = data.get(COP_POWER_OUTPUT_KEY)
        consumed = data.get(COP_POWER_CONSUMED_KEY)

        if REALTIME_COP_KEY in wanted and data.keys() >= COP_POWER_KEYS:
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
        active_mode = (
            DEMAND_TO_COP_MODE.get(demand) if isinstance(demand, str) else None
        )
        track_energy = not wanted.isdisjoint(COP_TRACKED_KEYS)
        changed = False
        natural: float | None = None
        if isinstance(demand, str) and is_number(output) and is_number(consumed):
            delivered = max(0.0, float(output))
            used = max(0.0, float(consumed))
            natural = (
                max(0.0, delivered - used)
                if active_mode in NATURAL_DEMAND_MODES
                else 0.0
            )
            if track_energy:
                self._previous = _PowerSample(now, demand, delivered, used, natural)
                if previous is not None:
                    changed = self._accumulate(previous, now)

        # Power is attributed to the first prioritised demand; other modes read 0 W.
        if "natural_source_power_combined" in wanted:
            data["natural_source_power_combined"] = natural
        out_val = (
            float(output) if isinstance(demand, str) and is_number(output) else None
        )
        cons_val = (
            float(consumed) if isinstance(demand, str) and is_number(consumed) else None
        )
        for mode, out_k, cons_k in _POWER_MODE_KEYS:
            is_active = active_mode == mode
            if out_k in wanted:
                data[out_k] = None if out_val is None else out_val if is_active else 0.0
            if cons_k in wanted:
                data[cons_k] = (
                    None if cons_val is None else cons_val if is_active else 0.0
                )
        for mode, nat_k in _NATURAL_POWER_MODE_KEYS:
            if nat_k in wanted:
                data[nat_k] = (
                    None if natural is None else natural if active_mode == mode else 0.0
                )

        if not track_energy:
            return False

        today = now.date()
        expired = self._sync_day(today)
        today_bucket = self._buckets.get(today, {})
        for mode, daily_k, month_k, year_k, deliv_k, cons_k, nat_energy_k in _MODE_KEYS:
            day_e = today_bucket.get(mode, NO_ENERGY)
            if daily_k in wanted:
                data[daily_k] = day_e.cop
            if month_k in wanted:
                data[month_k] = self._past_30.get(mode, NO_ENERGY).add(day_e).cop
            if year_k in wanted:
                data[year_k] = self._past_365.get(mode, NO_ENERGY).add(day_e).cop
            total = self.totals[mode]
            if deliv_k in wanted:
                data[deliv_k] = round(total.delivered, 2)
            if cons_k in wanted:
                data[cons_k] = round(total.consumed, 2)
            if nat_energy_k is not None and nat_energy_k in wanted:
                data[nat_energy_k] = round(total.natural_source, 2)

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
        if (
            not isinstance(data, Mapping)
            or not isinstance(days := data["days"], Mapping)
            or not isinstance(totals := data["totals"], Mapping)
        ):
            raise TypeError("Malformed COP storage")
        oldest = today - timedelta(days=364)
        buckets: dict[date, dict[str, CopEnergy]] = {}
        for day_iso, bucket in days.items():
            if not isinstance(day_iso, str) or not isinstance(bucket, Mapping):
                raise TypeError("Malformed COP day bucket")
            day = date.fromisoformat(day_iso)
            parsed = {mode: _parse_energy(values) for mode, values in bucket.items()}
            if any(mode not in COP_MODES for mode in parsed):
                raise ValueError("Unknown COP mode")
            if day >= oldest:
                buckets[day] = parsed
        restored_totals = dict.fromkeys(COP_MODES, NO_ENERGY)
        for mode, values in totals.items():
            if mode not in restored_totals:
                raise ValueError("Unknown COP mode")
            restored_totals[mode] = _parse_energy(values)
        self._buckets = buckets
        self.totals = restored_totals
        self._previous = None
        self._day = None


def bitfield_units(bitmask: int) -> list[int]:
    """Return 1-based secondary unit numbers set in a 16-bit unit bitfield."""
    return [bit + 1 for bit in range(16) if bitmask & (1 << bit)] if bitmask else []


def first_demand_bitfield_key(bitmask: int) -> str | None:
    """Return the highest-priority running demand in the Genesis demand bitfield (*6)."""
    return next(
        (name for bit, name in DEMAND_BITFIELD_BITS.items() if bitmask & (1 << bit)),
        None,
    )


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


NO_ALARMS: Final = AlarmSnapshot()


def build_alarm_snapshot(
    alarm_keys: tuple[str, ...], data: Mapping[str, Value]
) -> AlarmSnapshot:
    """Collect the active alarms, in register order, and summary alarms."""
    alarms = tuple(
        key
        for key in alarm_keys
        if (v := data.get(key)) is True or (is_int(v) and v > 0)
    )
    summaries = tuple(k for k in SUMMARY_ALARM_KEYS if data.get(k) is True)
    return AlarmSnapshot(alarms, summaries) if alarms or summaries else NO_ALARMS

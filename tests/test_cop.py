"""Check energy-based COP calculations independently of Modbus polling."""

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.thermia_genesis.derived import (
    COP_DEMAND_KEY,
    COP_POWER_CONSUMED_KEY,
    COP_POWER_OUTPUT_KEY,
    CopTracker,
)
from custom_components.thermia_genesis.registers import Value


def sample(demand: str, delivered: Value, consumed: Value) -> dict[str, Value]:
    return {
        COP_DEMAND_KEY: demand,
        COP_POWER_OUTPUT_KEY: delivered,
        COP_POWER_CONSUMED_KEY: consumed,
    }


def test_cop_tracker_filters_keys_and_rolls_windows_once_per_day() -> None:
    tracker = CopTracker()
    start = datetime(2026, 7, 1, 23, 59, 30, tzinfo=UTC)
    include = frozenset(
        (
            "cop_real_time",
            "cop_daily_heat",
            "cop_30_day_heat",
            "cop_365_day_heat",
            "delivered_energy_combined",
        )
    )

    def poll(at: datetime, data: dict[str, Value]) -> tuple[bool, dict[str, Value]]:
        return tracker.update(at, data, include), data

    changed, first = poll(start, sample("heat", 9000, 3000))
    assert not changed
    assert set(first) - set(sample("heat", 9000, 3000)) == include

    changed, second = poll(start + timedelta(seconds=20), sample("heat", 9000, 3000))
    assert changed
    assert second["cop_daily_heat"] == second["cop_30_day_heat"] == 3.0
    assert "cop_daily_cooling" not in second
    assert "natural_source_power_combined" not in second
    assert second["delivered_energy_combined"] == 0.05

    # The interval across midnight closes July 1 into the rolling windows.
    third_time = start + timedelta(seconds=35)
    third_day = third_time.date()
    changed, third = poll(third_time, sample("no_demand", 0, 0))
    assert changed
    assert third["cop_daily_heat"] == third["cop_30_day_heat"] == 3.0
    monthly = tracker.period_energy(third_day)["cop_30_day_heat"]
    assert monthly.delivered == pytest.approx(0.0875)

    # Idle polls leave the persisted energy untouched.
    changed, _ = poll(start + timedelta(seconds=50), sample("no_demand", 0, 0))
    assert not changed

    changed, idle_day = poll(
        start + timedelta(days=1, minutes=1), sample("no_demand", 0, 0)
    )
    assert not changed
    assert idle_day["cop_daily_heat"] is None
    assert idle_day["cop_30_day_heat"] == 3.0

    # A year later, expiring July 1 changes the persisted buckets once.
    later = datetime.combine(
        third_day + timedelta(days=364), datetime.min.time(), UTC
    ) + timedelta(hours=12)
    changed, expired = poll(later, sample("no_demand", 0, 0))
    assert changed
    assert expired["cop_30_day_heat"] is None
    assert expired["cop_365_day_heat"] == 3.0
    assert list(tracker.snapshot()["days"]) == [third_day.isoformat()]
    changed, _ = poll(later + timedelta(minutes=1), sample("no_demand", 0, 0))
    assert not changed


def test_power_per_demand_is_zero_outside_its_demand() -> None:
    tracker = CopTracker()
    now = datetime(2026, 7, 1, 12, tzinfo=UTC)
    modes = ("heat", "cooling", "hot_water", "pool")
    output_keys = tuple(f"power_output_{mode}" for mode in modes)
    consumption_keys = tuple(f"power_consumption_{mode}" for mode in modes)
    natural_keys = tuple(
        f"natural_source_power_{mode}" for mode in ("heat", "hot_water", "pool")
    )
    keys = (*output_keys, *consumption_keys, *natural_keys)

    def powers(
        demand: Value, delivered: Value, consumed: Value = 2500
    ) -> dict[str, Value]:
        data = sample(demand, delivered, consumed)  # type: ignore[arg-type]
        tracker.update(now, data, frozenset(keys))
        assert "natural_source_power_cooling" not in data
        return {key: data[key] for key in keys}

    assert powers("heat", 13360) == {
        **dict.fromkeys(keys, 0.0),
        "power_output_heat": 13360,
        "power_consumption_heat": 2500,
        "natural_source_power_heat": 10860,
    }
    hot_water = powers("anti_legionella", 7000)
    assert hot_water["power_output_hot_water"] == 7000
    assert hot_water["power_consumption_hot_water"] == 2500
    assert hot_water["natural_source_power_hot_water"] == 4500
    cooling = powers("passive_cooling", 1500, 200)
    assert cooling["power_output_cooling"] == 1500
    assert cooling["power_consumption_cooling"] == 200
    assert {cooling[key] for key in natural_keys} == {0.0}
    assert set(powers("defrost", 4000).values()) == {0.0}
    assert set(powers("no_demand", 0, 0).values()) == {0.0}
    # Unknown demand or power stays unknown instead of reporting zero.
    assert set(powers(None, 5000).values()) == {None}
    missing_output = powers("heat", None)
    assert {missing_output[key] for key in output_keys} == {None}
    assert missing_output["power_consumption_heat"] == 2500
    missing_consumed = powers("heat", 5000, None)
    assert {missing_consumed[key] for key in consumption_keys} == {None}
    assert {missing_consumed[key] for key in natural_keys} == {None}
    assert missing_consumed["power_output_heat"] == 5000

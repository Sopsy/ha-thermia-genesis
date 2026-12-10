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
            "realtime_cop",
            "daily_cop_heat",
            "monthly_cop_heat",
            "yearly_cop_heat",
            "delivered_energy_combined",
        )
    )

    def poll(at: datetime, data: dict[str, Value]) -> tuple[bool, dict[str, Value]]:
        return tracker.update(at, data, include), data

    changed, first = poll(start, sample("heat", 9.0, 3.0))
    assert not changed
    assert set(first) - set(sample("heat", 9.0, 3.0)) == include

    changed, second = poll(start + timedelta(seconds=20), sample("heat", 9.0, 3.0))
    assert changed
    assert second["daily_cop_heat"] == second["monthly_cop_heat"] == 3.0
    assert "daily_cop_cooling" not in second
    assert "geothermal_power" not in second
    assert second["delivered_energy_combined"] == 0.05

    # The interval across midnight closes July 1 into the rolling windows.
    third_time = start + timedelta(seconds=35)
    third_day = third_time.date()
    changed, third = poll(third_time, sample("no_demand", 0, 0))
    assert changed
    assert third["daily_cop_heat"] == third["monthly_cop_heat"] == 3.0
    monthly = tracker.period_energy(third_day)["monthly_cop_heat"]
    assert monthly.delivered == pytest.approx(0.0875)

    # Idle polls leave the persisted energy untouched.
    changed, _ = poll(start + timedelta(seconds=50), sample("no_demand", 0, 0))
    assert not changed

    changed, idle_day = poll(
        start + timedelta(days=1, minutes=1), sample("no_demand", 0, 0)
    )
    assert not changed
    assert idle_day["daily_cop_heat"] is None
    assert idle_day["monthly_cop_heat"] == 3.0

    # A year later, expiring July 1 changes the persisted buckets once.
    later = datetime.combine(
        third_day + timedelta(days=364), datetime.min.time(), UTC
    ) + timedelta(hours=12)
    changed, expired = poll(later, sample("no_demand", 0, 0))
    assert changed
    assert expired["monthly_cop_heat"] is None
    assert expired["yearly_cop_heat"] == 3.0
    assert list(tracker.snapshot()["days"]) == [third_day.isoformat()]
    changed, _ = poll(later + timedelta(minutes=1), sample("no_demand", 0, 0))
    assert not changed

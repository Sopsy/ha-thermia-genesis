"""Check energy-based COP calculations independently of Modbus polling."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.thermia_genesis.derived import (
    COP_DEMAND_KEY,
    COP_POWER_CONSUMED_KEY,
    COP_POWER_OUTPUT_KEY,
    CopTracker,
)
from custom_components.thermia_genesis.registers import Value


def sample(demand: Value, delivered: Value, consumed: Value) -> dict[str, Value]:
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
            "natural_source_energy_combined",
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
    assert second["natural_source_energy_combined"] == 0.03

    # The interval across midnight closes July 1 into the rolling windows.
    third_time = start + timedelta(seconds=35)
    third_day = third_time.date()
    changed, third = poll(third_time, sample("no_demand", 0, 0))
    assert changed
    assert third["cop_daily_heat"] == third["cop_30_day_heat"] == 3.0
    assert tracker.totals["heat"].delivered == pytest.approx(0.0875)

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
    keys = (
        *output_keys,
        *consumption_keys,
        *natural_keys,
        "natural_source_power_combined",
    )

    def powers(
        demand: Value, delivered: Value, consumed: Value = 2500
    ) -> dict[str, Value]:
        data = sample(demand, delivered, consumed)
        tracker.update(now, data, frozenset(keys))
        assert "natural_source_power_cooling" not in data
        return {key: data[key] for key in keys}

    assert powers("heat", 13360) == {
        **dict.fromkeys(keys, 0.0),
        "power_output_heat": 13360,
        "power_consumption_heat": 2500,
        "natural_source_power_heat": 10860,
        "natural_source_power_combined": 10860,
    }
    hot_water = powers("anti_legionella", 7000)
    assert hot_water["power_output_hot_water"] == 7000
    assert hot_water["power_consumption_hot_water"] == 2500
    assert hot_water["natural_source_power_hot_water"] == 4500
    assert hot_water["natural_source_power_combined"] == 4500
    cooling = powers("passive_cooling", 1500, 200)
    assert cooling["power_output_cooling"] == 1500
    assert cooling["power_consumption_cooling"] == 200
    assert cooling["natural_source_power_combined"] == 0.0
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


def test_cop_local_timezone_dst_reset_and_restore() -> None:
    tz = ZoneInfo("Europe/Stockholm")
    tracker = CopTracker()

    # Local midnight split in UTC+2 (20s on July 1, 10s on July 2).
    t1 = datetime(2026, 7, 1, 23, 59, 40, tzinfo=tz)
    t2 = datetime(2026, 7, 2, 0, 0, 10, tzinfo=tz)
    assert not tracker.update(t1, sample("heat", 10800, 3600))
    assert tracker.update(t2, sample("heat", 10800, 3600))
    snap = tracker.snapshot()
    assert snap["days"]["2026-07-01"]["heat"][0] == pytest.approx(0.06)
    assert snap["days"]["2026-07-02"]["heat"][0] == pytest.approx(0.03)

    # Interval ending exactly on local midnight allocates 100% to the previous day.
    exact_midnight = CopTracker()
    assert not exact_midnight.update(
        datetime(2026, 7, 1, 23, 59, 45, tzinfo=tz), sample("heat", 10800, 3600)
    )
    assert exact_midnight.update(
        datetime(2026, 7, 2, 0, 0, 0, tzinfo=tz), sample("no_demand", 0, 0)
    )
    assert list(exact_midnight.snapshot()["days"]) == ["2026-07-01"]

    # reset_sample() breaks integration across a failed poll.
    tracker.reset_sample()
    assert not tracker.update(t2 + timedelta(seconds=15), sample("heat", 10800, 3600))
    # Backward clock step does not integrate.
    assert not tracker.update(t2 + timedelta(seconds=5), sample("heat", 10800, 3600))

    # Spring-forward DST (01:59:50+01 -> 03:00:10+02 is 20 actual seconds).
    dst_tracker = CopTracker()
    spring_before = datetime(2026, 3, 29, 1, 59, 50, tzinfo=tz)
    spring_after = datetime(2026, 3, 29, 3, 0, 10, tzinfo=tz)
    assert not dst_tracker.update(spring_before, sample("heat", 18000, 3600))
    assert dst_tracker.update(spring_after, sample("no_demand", 0, 0))
    assert dst_tracker.totals["heat"].delivered == pytest.approx(0.1)

    # Fall-back DST (02:59:50+02 -> 02:00:10+01 is 20 actual seconds).
    fall_before = datetime(2026, 10, 25, 2, 59, 50, tzinfo=tz, fold=0)
    fall_after = datetime(2026, 10, 25, 2, 0, 10, tzinfo=tz, fold=1)
    assert not dst_tracker.update(fall_before, sample("heat", 18000, 3600))
    assert dst_tracker.update(fall_after, sample("no_demand", 0, 0))
    assert dst_tracker.totals["heat"].delivered == pytest.approx(0.2)

    # restore() drops expired (>365-day) buckets but preserves future-dated ones
    # (e.g. unsynced no-RTC boot clock or westward timezone shift) without counting them yet.
    restored = CopTracker()
    today = date(2026, 12, 10)
    tomorrow = today + timedelta(days=1)
    restored.restore(
        today,
        {
            "days": {
                (today - timedelta(days=365)).isoformat(): {"heat": (10.0, 2.0, 8.0)},
                (today - timedelta(days=364)).isoformat(): {"heat": (4.0, 1.0, 3.0)},
                (today - timedelta(days=30)).isoformat(): {"heat": (3.0, 1.0, 2.0)},
                (today - timedelta(days=29)).isoformat(): {"heat": (6.0, 2.0, 4.0)},
                today.isoformat(): {"heat": (2.0, 1.0, 1.0)},
                tomorrow.isoformat(): {"heat": (99.0, 1.0, 98.0)},
            },
            "totals": {"heat": (25.0, 7.0, 18.0), "combined": (25.0, 7.0, 18.0)},
        },
    )
    snap_days = restored.snapshot()["days"]
    assert (today - timedelta(days=365)).isoformat() not in snap_days
    assert tomorrow.isoformat() in snap_days
    data = sample("no_demand", 0, 0)
    assert not restored.update(datetime(2026, 12, 10, 12, tzinfo=UTC), data)
    assert data["cop_daily_heat"] == 2.0
    assert data["cop_30_day_heat"] == round(8.0 / 3.0, 2)
    assert data["cop_365_day_heat"] == 3.0
    assert tomorrow.isoformat() in restored.snapshot()["days"]
    # Same-day second call hits cached rolling totals cleanly.
    data2 = sample("no_demand", 0, 0)
    assert not restored.update(datetime(2026, 12, 10, 12, 0, 15, tzinfo=UTC), data2)
    assert data2["cop_30_day_heat"] == round(8.0 / 3.0, 2)
    assert data2["cop_365_day_heat"] == 3.0
    # Once the clock reaches tomorrow (NTP sync / time passes), the preserved bucket resumes
    # and the day that rolled past 365 days expires.
    data3 = sample("no_demand", 0, 0)
    assert restored.update(datetime(2026, 12, 11, 12, tzinfo=UTC), data3)
    assert (today - timedelta(days=364)).isoformat() not in restored.snapshot()["days"]
    assert data3["cop_daily_heat"] == 99.0

    # Moving local date backward (westward timezone shift) does not wipe the newer bucket.
    westward = CopTracker()
    assert not westward.update(
        datetime(2026, 12, 27, 0, 10, 0, tzinfo=tz), sample("heat", 7200, 3600)
    )
    assert westward.update(
        datetime(2026, 12, 27, 0, 10, 15, tzinfo=tz), sample("no_demand", 0, 0)
    )
    assert not westward.update(
        datetime(2026, 12, 26, 18, 10, 30, tzinfo=ZoneInfo("America/New_York")),
        sample("no_demand", 0, 0),
    )
    assert "2026-12-27" in westward.snapshot()["days"]


def test_cop_gap_skip_and_edge_power_cases() -> None:
    tracker = CopTracker()
    t0 = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)

    # Active poll followed by a >30s gap skips energy accumulation.
    assert not tracker.update(t0, sample("heat", 9000, 3000))
    assert not tracker.update(t0 + timedelta(seconds=31), sample("heat", 9000, 3000))
    assert tracker.totals["heat"].delivered == 0.0

    # An intervening unknown demand or power reading breaks integration across a <30s span.
    unknown_break = CopTracker()
    assert not unknown_break.update(t0, sample("heat", 9000, 3000))
    assert not unknown_break.update(
        t0 + timedelta(seconds=10), sample(None, 9000, 3000)
    )
    assert not unknown_break.update(
        t0 + timedelta(seconds=20), sample("heat", 9000, 3000)
    )
    assert unknown_break.totals["heat"].delivered == 0.0

    # output < consumed clamps natural_source to 0.0 (e.g., immersion heater).
    low_out = sample("heat", 2000, 3000)
    assert tracker.update(t0 + timedelta(seconds=46), low_out)
    assert low_out["natural_source_power_combined"] == 0.0
    assert low_out["natural_source_power_heat"] == 0.0

    # Negative thermal output during defrost clamps delivered to 0 while keeping electricity.
    defrost = sample("defrost", -500, 2000)
    assert tracker.update(t0 + timedelta(seconds=61), defrost)
    assert defrost["cop_real_time"] is None
    assert defrost["natural_source_power_combined"] == 0.0
    before_consumed = tracker.totals["combined"].consumed
    before_delivered = tracker.totals["combined"].delivered
    assert tracker.update(t0 + timedelta(seconds=76), sample("heat", 3600, 0))
    assert tracker.totals["combined"].delivered == pytest.approx(before_delivered)
    assert tracker.totals["combined"].consumed > before_consumed

    # Positive output with zero consumption leaves COP unknown but adds delivered energy.
    zero_cons = sample("heat", 3600, 0)
    before_heat = tracker.totals["heat"].delivered
    assert tracker.update(t0 + timedelta(seconds=91), zero_cons)
    assert zero_cons["cop_real_time"] is None
    assert tracker.totals["heat"].delivered > before_heat

    # Small negative consumed offset clamps to 0 W without blanking natural_source_power.
    neg_cons = sample("heat", 3600, -10)
    assert tracker.update(t0 + timedelta(seconds=106), neg_cons)
    assert neg_cons["cop_real_time"] is None
    assert neg_cons["power_consumption_heat"] == -10.0
    assert neg_cons["natural_source_power_combined"] == 3600.0
    assert neg_cons["natural_source_power_heat"] == 3600.0

    # Active cooling with output > consumed never accumulates natural-source energy.
    cooling_tracker = CopTracker()
    assert not cooling_tracker.update(t0, sample("active_cooling", 6000, 1500))
    c_data = sample("active_cooling", 6000, 1500)
    assert cooling_tracker.update(t0 + timedelta(seconds=30), c_data)
    assert c_data["natural_source_power_combined"] == 0.0
    assert c_data["natural_source_energy_combined"] == 0.0
    assert cooling_tracker.totals["combined"].natural_source == 0.0

    # When no rolling-COP or energy sensor is requested, tracking and persistence stay off.
    untracked = CopTracker()
    assert not untracked.update(t0, sample("heat", 9000, 3000), frozenset())
    power_only = frozenset(("cop_real_time", "power_output_heat"))
    d1 = sample("heat", 9000, 3000)
    assert not untracked.update(t0, d1, power_only)
    assert d1["cop_real_time"] == 3.0 and d1["power_output_heat"] == 9000.0
    d2 = sample("heat", 9000, 3000)
    assert not untracked.update(t0 + timedelta(seconds=15), d2, power_only)
    assert untracked.totals["combined"].delivered == 0.0
    assert untracked.snapshot() == {"days": {}, "totals": {}}


def test_cop_restore_rejects_malformed_payloads_atomically() -> None:
    tracker = CopTracker()
    today = date(2026, 12, 10)
    valid: dict[str, object] = {
        "days": {today.isoformat(): {"heat": [2.0, 1.0, 1.0]}},
        "totals": {"heat": [2.0, 1.0, 1.0], "combined": [2.0, 1.0, 1.0]},
    }
    tracker.restore(today, valid)  # type: ignore[arg-type]
    before = tracker.snapshot()

    malformed: list[object] = [
        [],
        {},
        {"days": None, "totals": {}},
        {"days": [], "totals": {}},
        {"days": {}, "totals": None},
        {"days": {today.isoformat(): []}, "totals": {}},
        {"days": {123: {}}, "totals": {}},
        {"days": {"not-a-date": {}}, "totals": {}},
        {"days": {today.isoformat(): {"bogus": [1.0, 1.0, 0.0]}}, "totals": {}},
        {"days": {}, "totals": {"bogus": [1.0, 1.0, 0.0]}},
        {"days": {}, "totals": {"heat": [1.0]}},
        {"days": {}, "totals": {"heat": ["1.0", "2.0", "3.0"]}},
        {"days": {}, "totals": {"heat": [True, 1.0, 0.0]}},
        {"days": {}, "totals": {"heat": [-1.0, 1.0, 0.0]}},
        {"days": {}, "totals": {"heat": [float("nan"), 1.0, 0.0]}},
        {"days": {}, "totals": {"heat": "abc"}},
    ]
    for payload in malformed:
        with pytest.raises((KeyError, TypeError, ValueError)):
            tracker.restore(today, payload)  # type: ignore[arg-type]
        assert tracker.snapshot() == before

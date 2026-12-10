"""Exercise coordinator polling, bisection, firmware recovery, timeouts, and unload races."""

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util.file import write_utf8_file_atomic
from modbus_connection import ModbusTimeoutError

from custom_components.thermia_genesis.const import DOMAIN, Feature, Profile
from custom_components.thermia_genesis.coordinator import (
    GenesisCoordinator,
    GenesisData,
    cop_store,
)
from custom_components.thermia_genesis.registers import OPERATIONAL_MODE_KEY, Table
from tests.conftest import (
    BUSY,
    COORDINATOR_LOGGER,
    DEVICE_FAILURE,
    UNREACHABLE,
    Controller,
    frozen_clock,
    raises_key,
    setup_rig,
)


async def test_firmware_checked_after_recovery(
    hass: HomeAssistant, controller: Controller, caplog: pytest.LogCaptureFixture
) -> None:
    rig = await setup_rig(hass, controller)
    await rig.set_options("read_write", True)
    caplog.set_level(logging.INFO, logger=COORDINATOR_LOGGER)

    async def restart(firmware: tuple[int, int, int]) -> None:
        controller.fail_code = UNREACHABLE
        await rig.refresh()
        assert not rig.coord.last_update_success
        controller.fail_code = None
        controller.firmware = firmware
        await rig.refresh(clear=True)

    controller.rejected = {(4, 13)}
    await rig.refresh(clear=True)
    assert not controller.polled(4, 311)
    assert rig.coord.unsupported_registers == {"outdoor_temperature"}

    await restart((17, 1, 11))
    assert rig.coord.last_update_success
    assert controller.requests[0] == (4, 311, 3)
    assert rig.coord.unsupported_registers == {"outdoor_temperature"}
    assert "firmware changed" not in caplog.text

    # Firmware update updates sw_version in place and retries rejected addresses.
    controller.rejected = set()
    await restart((18, 0, 0))
    assert rig.coord.last_update_success
    assert controller.requests[0] == (4, 311, 3)
    assert rig.coord.firmware == "18.0.0"
    assert rig.device().sw_version == "18.0.0"
    assert "firmware changed from 17.1.11 to 18.0.0" in caplog.text
    assert rig.coord.data.values["outdoor_temperature"] == -5
    assert not rig.coord.unsupported_registers
    assert not ir.async_get(hass).issues

    await rig.refresh(clear=True)
    assert not controller.polled(4, 311)
    controller.requests.clear()
    await rig.write(OPERATIONAL_MODE_KEY, "off")
    controller.assert_write_requests([(3, 0, 1), (6, 0, 1), (3, 0, 1)])

    # An implausible version from a controller still starting is retried.
    await restart((0, 0, 0))
    assert not rig.coord.last_update_success
    assert isinstance(rig.coord.last_exception, UpdateFailed)
    assert rig.coord.last_exception.translation_key == "invalid_controller_response"
    controller.firmware = (18, 0, 0)
    await rig.refresh()
    assert rig.coord.last_update_success and rig.coord.firmware == "18.0.0"

    # A release older than the baseline is reported as at setup.
    await restart((17, 0, 0))
    await hass.async_block_till_done()
    assert rig.entry_state() is ConfigEntryState.SETUP_ERROR
    assert rig.entry.error_reason_translation_key == "unsupported_firmware"
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"unsupported_firmware_{rig.entry.entry_id}"
    )
    assert issue is not None and issue.translation_placeholders == {"version": "17.0.0"}


@pytest.mark.parametrize(
    ("firmware", "fail_code", "reason"),
    [
        ((0, 0, 0), None, "invalid_controller_response"),
        ((17, 1, 0), UNREACHABLE, "cannot_connect"),
        ((17, 1, 0), BUSY, "controller_busy"),
        ((17, 1, 0), DEVICE_FAILURE, "controller_error"),
    ],
)
async def test_setup_probe_failure_and_recovery(
    hass: HomeAssistant,
    controller: Controller,
    firmware: tuple[int, int, int],
    fail_code: int | None,
    reason: str,
) -> None:
    rig = await setup_rig(hass, controller)
    controller.firmware = firmware
    controller.fail_code = fail_code
    await rig.reload()
    assert rig.entry_state() is ConfigEntryState.SETUP_RETRY
    assert rig.entry.error_reason_translation_key == reason
    assert not ir.async_get(hass).issues

    controller.firmware = (17, 1, 0)
    controller.fail_code = None
    assert await rig.reload()
    assert rig.entry_state() is ConfigEntryState.LOADED


async def test_batching_gap_and_limit_bisection(
    hass: HomeAssistant, controller: Controller
) -> None:
    # Domestic default batches all same-table registers into 5 requests (plus firmware).
    rig = await setup_rig(hass, controller)
    await rig.refresh(clear=True)
    assert len(controller.requests) == 5
    assert (4, 1, 67) in controller.requests
    assert (4, 157, 2) in controller.requests
    assert (3, 0, 17) in controller.requests
    assert (2, 0, 221) in controller.requests
    assert (1, 8, 1) in controller.requests
    assert "system_supply_line_temperature" not in rig.coord.data.values
    assert rig.coord.data.values["outdoor_temperature"] == -5

    # Rejecting a bridged gap (address 12) bisects and remembers the split point.
    controller.rejected = {(4, 12)}
    await rig.refresh(clear=True)
    assert rig.coord.last_update_success
    assert rig.coord.data.values["outdoor_temperature"] == -5
    assert not rig.coord.unsupported_registers

    await rig.refresh(clear=True)
    assert not controller.polled(4, 12)
    assert rig.coord.data.values["outdoor_temperature"] == -5

    # Rejecting a contiguous adjacent pair (no gap: input 8 & 9) converges without looping.
    controller.rejected = set()
    controller.reject_spanning = {(4, 8, 9)}
    await rig.refresh(clear=True)
    assert rig.coord.last_update_success
    await rig.refresh(clear=True)
    assert all(
        not (fn == 4 and a <= 8 and a + c > 9) for fn, a, c in controller.requests
    )

    # Reload clears splits cleanly, then test IllegalDataValueError limit convergence.
    controller.reject_spanning = set()
    assert await rig.reload()
    assert not rig.coord._split_before

    controller.max_read_count = 16
    await rig.refresh(clear=True)
    assert rig.coord.last_update_success
    await rig.refresh(clear=True)
    assert all(c <= 16 for fn, _, c in controller.requests if fn in (3, 4))
    assert not rig.coord._split_before
    assert rig.coord._max_read[Table.INPUT] <= 16
    assert rig.coord._max_read[Table.HOLDING] <= 16

    # IllegalDataValueError on a single register fails the poll (not marked unsupported).
    controller.max_read_count = 0
    await rig.refresh(clear=True)
    assert not rig.coord.last_update_success
    assert isinstance(rig.coord.last_exception, UpdateFailed)
    assert rig.coord.last_exception.translation_key == "controller_error"
    assert not rig.coord.unsupported_registers

    # A firmware update clears learned read limits and restores full batching.
    controller.max_read_count = None
    controller.firmware = (18, 0, 0)
    await rig.refresh(clear=True)
    assert rig.coord.last_update_success
    assert not rig.coord._max_read
    assert (4, 1, 67) in controller.requests

    # A 3-word block (u16 + u32) failing with max_read_count=2 learns limit 2 (not 1),
    # and subsequent blocks in the same table re-plan immediately without failing again.
    await rig.set_disabled(
        (("sensor", "tap_water_valve_position_hgw_mix_valve_position"),)
    )
    controller.max_read_count = 2
    await rig.refresh(clear=True)
    assert rig.coord.last_update_success
    assert rig.coord._max_read[Table.INPUT] == 2
    # Input 157..158 (count 2) and any remaining input blocks did not exceed 2 once learned.
    await rig.refresh(clear=True)
    assert all(c <= 2 for fn, _, c in controller.requests if fn in (3, 4))
    assert (4, 48, 2) in controller.requests
    assert (4, 50, 2) in controller.requests
    assert (4, 8, 2) in controller.requests
    controller.max_read_count = None

    # A multi-block table re-plans later blocks on the same poll once block 1 learns a limit.
    assert await hass.config_entries.async_remove(rig.entry.entry_id) == {
        "require_restart": False
    }
    mega_rig = await setup_rig(
        hass,
        controller,
        Profile.MEGA,
        (Feature.DISTRIBUTION_CIRCUIT_1, Feature.DISTRIBUTION_CIRCUIT_2),
    )
    controller.max_read_count = 16
    await mega_rig.refresh(clear=True)
    assert mega_rig.coord.last_update_success
    # Only the first input block (1..125) and its bisections exceeded 16; the second
    # planned input block (address >= 147) was re-planned before hitting the wire.
    assert not any(
        fn == 4 and addr >= 147 and c > 16 for fn, addr, c in controller.requests
    )
    assert await hass.config_entries.async_unload(mega_rig.entry.entry_id)


@pytest.mark.parametrize("pause_address", [1, 157])
async def test_unload_does_not_block_on_inflight_poll_and_discards_it(
    hass: HomeAssistant, controller: Controller, pause_address: int
) -> None:
    with frozen_clock() as clock:
        controller.inputs = {1: 4, 157: 600, 158: 150}
        rig = await setup_rig(hass, controller)
        coord = rig.coord
        # First completed interval produces 0.05 kWh unsaved energy.
        clock.return_value += timedelta(seconds=30)
        await rig.refresh()
        assert coord._cop_unsaved and coord._cop_dirty
        before_data = coord.data

        entered_poll, release_poll = asyncio.Event(), asyncio.Event()
        orig_read = coord.unit.read_input_registers

        async def gated_read(address: int, count: int) -> list[int]:
            result = await orig_read(address, count)
            if address == pause_address:
                entered_poll.set()
                await release_poll.wait()
            return result

        clock.return_value += timedelta(seconds=30)
        with (
            patch.object(coord.unit, "read_input_registers", side_effect=gated_read),
            patch.object(
                coord._cop_store,
                "async_delay_save",
                wraps=coord._cop_store.async_delay_save,
            ) as delay_save,
        ):
            poll_task = asyncio.create_task(rig.refresh())
            await entered_poll.wait()
            # Unload completes immediately without waiting on the in-flight Modbus read.
            assert await hass.config_entries.async_unload(rig.entry.entry_id)
            controller.requests.clear()
            release_poll.set()
            await poll_task

        assert not controller.requests
        delay_save.assert_not_called()
        assert coord.data is before_data
        assert coord.cop.totals["heat"].delivered == pytest.approx(0.05)
        stored = await cop_store(hass, rig.entry.entry_id).async_load()
        assert stored is not None
        # Only the pre-unload 0.05 kWh was persisted; the discarded in-flight poll was not.
        assert stored["totals"]["heat"][0] == pytest.approx(0.05)


async def test_unload_waits_for_inflight_delayed_cop_save(
    hass: HomeAssistant, controller: Controller
) -> None:
    with (
        frozen_clock() as clock,
        patch("custom_components.thermia_genesis.coordinator.COP_SAVE_DELAY", 0),
    ):
        controller.inputs = {1: 4, 157: 600, 158: 150}
        rig = await setup_rig(hass, controller)
        coord = rig.coord

        entered_write = asyncio.Event()
        release_write = threading.Event()
        reached_flush, flush_done = asyncio.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()
        orig_flush = coord.async_flush_cop
        gated = False

        def gated_write(
            filename: str,
            utf8_data: str | bytes,
            private: bool = False,
            *,
            mode: str = "w",
        ) -> None:
            nonlocal gated
            if filename == coord._cop_store.path and not gated:
                gated = True
                loop.call_soon_threadsafe(entered_write.set)
                release_write.wait(timeout=5)
            write_utf8_file_atomic(filename, utf8_data, private, mode=mode)

        async def tracked_flush() -> None:
            reached_flush.set()
            await orig_flush()
            flush_done.set()

        with (
            patch(
                "homeassistant.helpers.storage.write_utf8_file_atomic",
                side_effect=gated_write,
            ),
            patch.object(coord, "async_flush_cop", side_effect=tracked_flush),
        ):
            clock.return_value += timedelta(seconds=30)
            await rig.refresh()
            # COP_SAVE_DELAY=0 lets HA's real delayed-save timer start writing.
            await entered_write.wait()
            assert not coord._cop_unsaved and coord._cop_dirty

            unload_task = asyncio.create_task(
                hass.config_entries.async_unload(rig.entry.entry_id)
            )
            await reached_flush.wait()
            await asyncio.sleep(0)
            assert not flush_done.is_set()

            release_write.set()
            assert await unload_task
            assert flush_done.is_set()

        assert not coord._cop_dirty
        assert await hass.config_entries.async_setup(rig.entry.entry_id)
        await hass.async_block_till_done()
        assert float(rig.state("sensor", "delivered_energy_combined").state) == 0.05


async def test_unload_skips_queued_poll(
    hass: HomeAssistant, controller: Controller
) -> None:
    rig = await setup_rig(hass, controller)
    # Hold _io_lock with a real write while queueing a poll behind it, then unload.
    await rig.set_options("hidden", True)
    coord = rig.coord
    before_data = coord.data
    entered_write, release_write = asyncio.Event(), asyncio.Event()
    entered_update = asyncio.Event()
    orig_write = coord.unit.write_register
    orig_update = coord._async_update_data

    async def gated_write(address: int, value: int) -> None:
        entered_write.set()
        await release_write.wait()
        await orig_write(address, value)

    async def tracked_update() -> GenesisData:
        entered_update.set()
        return await orig_update()

    with (
        patch.object(coord.unit, "write_register", side_effect=gated_write),
        patch.object(coord, "_async_update_data", side_effect=tracked_update),
        patch.object(coord, "async_request_refresh") as refresh,
    ):
        write_task = asyncio.create_task(rig.write("comfort_wheel_setting", 21.0))
        await entered_write.wait()
        poll_task = asyncio.create_task(coord.async_refresh())
        await entered_update.wait()
        assert coord._io_lock.locked()
        assert await hass.config_entries.async_unload(rig.entry.entry_id)
        controller.requests.clear()
        release_write.set()
        with raises_key(HomeAssistantError, "write_failed"):
            await write_task
        await poll_task

    refresh.assert_not_awaited()
    assert coord.last_update_success
    assert coord.data is not before_data
    assert coord.data.values["comfort_wheel_setting"] is None
    assert not controller.requests


async def test_timeout_disconnect_corrupt_storage_and_unsupported_alarm_deps(
    hass: HomeAssistant, controller: Controller, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger=COORDINATOR_LOGGER)
    rig = await setup_rig(hass, controller)
    await rig.set_options("hidden", True)
    await rig.set_disabled((("button", "reset_all_alarms"),))

    async def assert_timeout_disconnects(
        method: str, action: Callable[[], Awaitable[None]], error_key: str | None = None
    ) -> None:
        with (
            patch.object(
                rig.coord.unit, method, side_effect=ModbusTimeoutError("timed out")
            ),
            patch.object(
                rig.coord.unit, "disconnect", wraps=rig.coord.unit.disconnect
            ) as disc,
        ):
            if error_key is None:
                await action()
            else:
                with raises_key(HomeAssistantError, error_key):
                    await action()
        await hass.async_block_till_done(wait_background_tasks=True)
        disc.assert_awaited_once()

    # Timeouts recycle the TCP link on polls, pre-reads, writes, and button commands.
    await assert_timeout_disconnects("read_input_registers", rig.refresh)
    assert not rig.coord.last_update_success
    await rig.refresh()

    await assert_timeout_disconnects(
        "read_holding_registers",
        lambda: rig.write("comfort_wheel_setting", 21.0),
        "cannot_connect",
    )
    await assert_timeout_disconnects(
        "write_register",
        lambda: rig.write("comfort_wheel_setting", 21.0),
        "write_failed",
    )
    await assert_timeout_disconnects(
        "write_coil",
        lambda: rig.call("button", "press", "reset_all_alarms"),
        "write_failed",
    )

    # Corrupt persisted COP storage is logged and ignored on setup rather than failing.
    assert await hass.config_entries.async_unload(rig.entry.entry_id)
    malformed: Any = {"days": None, "totals": {}}
    await cop_store(hass, rig.entry.entry_id).async_save(malformed)
    caplog.clear()
    assert await hass.config_entries.async_setup(rig.entry.entry_id)
    await hass.async_block_till_done()
    assert rig.entry_state() is ConfigEntryState.LOADED
    assert "Ignoring malformed persisted energy data" in caplog.text
    assert rig.coord.cop.totals["combined"].delivered == 0.0

    # If all alarm summary/safety deps are unsupported, alarm stays unavailable and skips
    # detail polls, and rejected addresses are never re-bridged on the very next poll.
    await rig.set_disabled((("binary_sensor", "high_pressure_switch_alarm"),))
    controller.rejected = {(2, a) for a in (0, 1, 2, 66)}
    controller.discretes = {9: True}
    for _ in range(2):
        await rig.refresh(clear=True)
    assert rig.state("sensor", "alarm").state == STATE_UNAVAILABLE
    assert [r for r in controller.requests if r[0] == 2] == [(2, 9, 1), (2, 199, 22)]
    assert not rig.coord._split_before


async def test_remove_or_unload_during_inflight_recovery_or_teardown_has_no_side_effects(
    hass: HomeAssistant, controller: Controller, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=COORDINATOR_LOGGER)

    # 1. Removing an offline entry while recovery read_firmware finishes neither crashes nor logs a false recovery.
    async def run_fw_remove(returned_fw: tuple[int, int, int]) -> None:
        controller.firmware = (17, 1, 11)
        controller.fail_code = None
        rig = await setup_rig(hass, controller)
        coord = rig.coord
        entry_id = rig.entry.entry_id
        controller.fail_code = UNREACHABLE
        await rig.refresh()
        assert not coord.last_update_success
        before_data = coord.data

        controller.fail_code = None
        controller.firmware = returned_fw
        entered, release = asyncio.Event(), asyncio.Event()
        orig_read = coord.unit.read_input_registers

        async def gated_fw_read(address: int, count: int) -> list[int]:
            result = await orig_read(address, count)
            entered.set()
            await release.wait()
            return result

        caplog.clear()
        with (
            patch.object(coord.unit, "read_input_registers", side_effect=gated_fw_read),
            patch.object(hass.config_entries, "async_schedule_reload") as sched_reload,
        ):
            poll_task = asyncio.create_task(coord.async_refresh())
            await entered.wait()
            assert await hass.config_entries.async_remove(entry_id) == {
                "require_restart": False
            }
            release.set()
            await poll_task
        await hass.async_block_till_done()
        assert not coord.last_update_success
        assert coord.data is before_data
        assert "recovered" not in caplog.text
        sched_reload.assert_not_called()
        assert (
            ir.async_get(hass).async_get_issue(
                DOMAIN, f"unsupported_firmware_{entry_id}"
            )
            is None
        )

    await run_fw_remove((18, 0, 0))
    await run_fw_remove((17, 0, 0))

    # 2. Teardown ClientClosedError during unload returns stale data without failing poll or logging.
    controller.firmware = (17, 1, 11)
    rig = await setup_rig(hass, controller)
    coord = rig.coord
    before_data = coord.data
    entered, release = asyncio.Event(), asyncio.Event()
    orig_read = coord.unit.read_input_registers

    async def closing_read(address: int, count: int) -> list[int]:
        entered.set()
        await release.wait()
        return await orig_read(address, count)

    caplog.clear()
    with patch.object(coord.unit, "read_input_registers", side_effect=closing_read):
        poll_task = asyncio.create_task(coord.async_refresh())
        await entered.wait()
        assert await hass.config_entries.async_unload(rig.entry.entry_id)
        release.set()
        await poll_task
    await hass.async_block_till_done()
    assert coord.last_update_success
    assert coord.data is before_data
    assert not caplog.text

    # 3. An inactive coordinator with no prior data (data_or_none is None) raises UpdateFailed.
    fresh = GenesisCoordinator(hass, rig.entry, coord.unit)
    assert fresh.data_or_none is None
    with pytest.raises(UpdateFailed):
        await fresh._async_update_data()

    # 4. Home Assistant shutdown closing the shared Modbus link mid-poll keeps entities
    #    at their last good state (rather than flipping them unavailable before final write).
    assert await hass.config_entries.async_setup(rig.entry.entry_id)
    await hass.async_block_till_done()
    await rig.set_options("hidden", True)
    coord = rig.coord
    before_data = coord.data
    entered_stop, release_stop = asyncio.Event(), asyncio.Event()
    orig_stop_read = coord.unit.read_input_registers

    async def stop_closing_read(address: int, count: int) -> list[int]:
        entered_stop.set()
        await release_stop.wait()
        return await orig_stop_read(address, count)

    caplog.clear()
    with patch.object(
        coord.unit, "read_input_registers", side_effect=stop_closing_read
    ):
        poll_task = asyncio.create_task(coord.async_refresh())
        await entered_stop.wait()
        stop_task = asyncio.create_task(hass.async_stop(force=True))
        await asyncio.sleep(0)
        assert hass.is_stopping
        controller.requests.clear()
        write_task = asyncio.create_task(rig.write("comfort_wheel_setting", 21.0))
        release_stop.set()
        await poll_task
        with raises_key(HomeAssistantError, "write_not_allowed"):
            await write_task
        await stop_task
    assert not controller.requests
    assert coord.last_update_success
    assert coord.data is before_data
    assert rig.state("sensor", "outdoor_temperature").state == "-5.0"
    assert not caplog.text


async def test_cop_delayed_save_coalesces_and_rearms(
    hass: HomeAssistant, controller: Controller
) -> None:
    with frozen_clock() as clock:
        controller.inputs = {1: 4, 157: 600, 158: 150}  # heat, 6000 W / 1500 W
        rig = await setup_rig(hass, controller)
        coord = rig.coord

        with patch.object(
            coord._cop_store,
            "async_delay_save",
            wraps=coord._cop_store.async_delay_save,
        ) as delay_save:
            # Two consecutive 15s polls arm the delayed save only once (no timer starvation).
            clock.return_value += timedelta(seconds=15)
            await rig.refresh()
            assert delay_save.call_count == 1
            assert coord._cop_unsaved and coord._cop_dirty

            clock.return_value += timedelta(seconds=15)
            await rig.refresh()
            assert delay_save.call_count == 1
            assert coord.cop.totals["heat"].delivered == pytest.approx(0.05)

        # Reload with COP_SAVE_DELAY=0 so the real delayed-save timer runs and re-arms.
        assert await rig.reload()
        coord = rig.coord
        wrote = asyncio.Event()
        loop = asyncio.get_running_loop()

        def tracked_write(
            filename: str,
            utf8_data: str | bytes,
            private: bool = False,
            *,
            mode: str = "w",
        ) -> None:
            write_utf8_file_atomic(filename, utf8_data, private, mode=mode)
            if filename == coord._cop_store.path:
                loop.call_soon_threadsafe(wrote.set)

        with (
            patch("custom_components.thermia_genesis.coordinator.COP_SAVE_DELAY", 0),
            patch(
                "homeassistant.helpers.storage.write_utf8_file_atomic",
                side_effect=tracked_write,
            ),
            patch.object(
                coord._cop_store,
                "async_delay_save",
                wraps=coord._cop_store.async_delay_save,
            ) as delay_save,
        ):
            clock.return_value += timedelta(seconds=15)
            await rig.refresh()
            await wrote.wait()
            assert delay_save.call_count == 1
            assert not coord._cop_unsaved

            wrote.clear()
            clock.return_value += timedelta(seconds=15)
            await rig.refresh()
            await wrote.wait()
            assert delay_save.call_count == 2
            assert not coord._cop_unsaved

        stored = await cop_store(hass, rig.entry.entry_id).async_load()
        assert stored is not None
        assert stored["totals"]["heat"][0] == pytest.approx(0.1)


async def test_real_tcp_drop_recovers_and_rechecks_firmware(
    hass: HomeAssistant, controller: Controller
) -> None:
    rig = await setup_rig(hass, controller)
    assert rig.state("binary_sensor", "compressor_control_signal").state == "off"

    # Server closes the active TCP socket mid-request without replying.
    controller.drop_next = True
    await rig.refresh(clear=True)
    assert not rig.coord.last_update_success
    assert (
        rig.state("binary_sensor", "compressor_control_signal").state
        == STATE_UNAVAILABLE
    )

    # Next poll reconnects over a new TCP socket, re-checks firmware, and recovers.
    controller.firmware = (18, 0, 0)
    await rig.refresh(clear=True)
    assert rig.coord.last_update_success
    assert controller.requests[0] == (4, 311, 3)
    assert rig.coord.firmware == "18.0.0"
    assert rig.device().sw_version == "18.0.0"
    assert rig.state("binary_sensor", "compressor_control_signal").state == "off"


async def test_pref_disable_new_entities_and_alarm_only_skips_cop(
    hass: HomeAssistant, controller: Controller
) -> None:
    rig = await setup_rig(hass, controller)
    # Disabling new entities prevents polling newly added feature registers during setup.
    hass.config_entries.async_update_entry(rig.entry, pref_disable_new_entities=True)
    controller.requests.clear()
    await rig.set_options("hidden", False, (Feature.POOL,))
    assert rig.reg("sensor", "pool_supply_line_temperature").disabled
    assert not controller.polled(4, 119)
    assert "pool_supply_line_temperature" not in rig.coord.data.values

    # With all COP/energy/power derived sensors disabled (only sensor.alarm enabled),
    # CopTracker short-circuits even when base demand and power registers are enabled.
    await rig.set_disabled(
        (
            ("sensor", k)
            for k in (
                "cop_real_time",
                "cop_daily_heat",
                "cop_daily_hot_water",
                "cop_daily_combined",
                "delivered_energy_combined",
                "consumed_electricity_combined",
                "natural_source_energy_combined",
                "natural_source_power_combined",
                "power_output_heat",
                "power_output_hot_water",
                "power_consumption_heat",
                "power_consumption_hot_water",
            )
        ),
        er.RegistryEntryDisabler.USER,
    )
    assert not rig.coord._get_poll_plan().derived_keys
    assert "alarm" in rig.coord.data.values
    assert "first_prioritised_demand" in rig.coord.data.values
    assert "power_output_combined" in rig.coord.data.values

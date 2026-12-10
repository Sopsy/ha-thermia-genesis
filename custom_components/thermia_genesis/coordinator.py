"""Coordinate reads and validated writes for one Genesis controller."""

import asyncio
import logging
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import timedelta
from fractions import Fraction
from typing import Any, override

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryError,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)
from homeassistant.util import dt as dt_util
from modbus_connection import (
    IllegalDataAddressError,
    IllegalDataValueError,
    ModbusError,
    ModbusTimeoutError,
    ModbusUnit,
)

from .const import (
    CONF_ALLOW_WRITES,
    CONF_FEATURES,
    CONF_INSTALLER_ACCESS,
    CONF_PROFILE,
    DOMAIN,
    Feature,
    InstallerAccess,
    Profile,
    matches_features,
)
from .derived import (
    ALARM_KEY,
    COP_DERIVED_KEYS,
    DERIVED_SENSORS,
    NO_ALARMS,
    SECONDARY_COMBINED_ALARM_BITFIELD_KEYS,
    SUMMARY_ALARM_KEYS,
    AlarmSnapshot,
    CopStorageData,
    CopTracker,
    DerivedSpec,
    build_alarm_snapshot,
    is_alarm,
)
from .registers import (
    AVAILABLE_GEARS_KEY,
    OPERATIONAL_MODE_KEY,
    STANDBY_MODE,
    Failure,
    GenesisError,
    InvalidResponse,
    RawValue,
    ReadBlock,
    Register,
    Table,
    UnsupportedFirmware,
    Value,
    classify,
    gear_count,
    is_number,
    load_map,
    plan_reads,
    read_firmware,
    read_wire,
)

_LOGGER = logging.getLogger(__name__)
UPDATE_INTERVAL = timedelta(seconds=15)
BUSY_RETRY_AFTER = 30
COP_SAVE_DELAY = 900

type GenesisConfigEntry = ConfigEntry[GenesisCoordinator]


def cop_store(hass: HomeAssistant, entry_id: str) -> Store[CopStorageData]:
    """Return the entry's persisted energy store."""
    return Store(hass, 1, f"{DOMAIN}.energy.{entry_id}", atomic_writes=True)


def _error(
    key: str, cls: type[HomeAssistantError] = HomeAssistantError
) -> HomeAssistantError:
    return cls(translation_domain=DOMAIN, translation_key=key)


def _verify_readback(
    register: Register,
    pre_raw: RawValue | None,
    raw_value: RawValue,
    confirmed_raw: RawValue,
) -> Value:
    """Confirm a write, allowing controller rounding or clamping on scalar numbers."""
    confirmed = register.decode([confirmed_raw])
    if confirmed_raw == raw_value:
        return confirmed
    if (
        pre_raw is not None
        and confirmed_raw != pre_raw
        and register.table is Table.HOLDING
        and not register.options
        and is_number(confirmed)
        and is_number(target := register.decode([raw_value]))
        and is_number(pre_val := register.decode([pre_raw]))
        and (
            min(pre_val, target) <= confirmed <= max(pre_val, target)
            or (
                register.scale > 1
                and abs(Fraction(str(confirmed)) - Fraction(str(target))) * 2 <= 1
                and (confirmed - pre_val) * (target - pre_val) > 0
            )
        )
    ):
        return confirmed
    raise InvalidResponse(f"Unconfirmed write to {register.key}")


@dataclass(frozen=True, slots=True)
class GenesisData:
    """Decoded readings of one poll and the alarms active at that time."""

    values: Mapping[str, Value] = field(default_factory=dict)
    alarms: AlarmSnapshot = NO_ALARMS


@dataclass(frozen=True, slots=True)
class _PollPlan:
    """Cached read blocks and derived metadata for one active entity set."""

    blocks: tuple[ReadBlock, ...]
    derived_keys: frozenset[str]
    alarm_keys: tuple[str, ...]
    poll_alarm: bool


class GenesisCoordinator(DataUpdateCoordinator[GenesisData]):
    """Share only the active entity reads over the Home Assistant Modbus unit."""

    config_entry: GenesisConfigEntry
    firmware: str
    device_info: DeviceInfo
    registers: tuple[Register, ...]
    derived_sensors: tuple[DerivedSpec, ...]
    alarm_keys: tuple[str, ...]
    _registers_by_key: dict[str, Register]
    _poll_deps: dict[str, frozenset[str]]

    def __init__(
        self, hass: HomeAssistant, entry: GenesisConfigEntry, unit: ModbusUnit
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=1.0, immediate=True
            ),
            always_update=False,
        )
        self.unit = unit
        self._firmware_issue_id = f"unsupported_firmware_{entry.entry_id}"
        self.profile = Profile(entry.data[CONF_PROFILE])
        self.installed_features = frozenset(
            map(Feature, entry.options.get(CONF_FEATURES, ()))
        )
        self.installer_access = InstallerAccess(
            entry.options.get(CONF_INSTALLER_ACCESS, InstallerAccess.HIDDEN)
        )
        self.allow_writes = entry.options.get(CONF_ALLOW_WRITES) is True
        self._io_lock = asyncio.Lock()
        self._unsupported: set[str] = set()
        self._unsupported_addresses: set[tuple[Table, int]] = set()
        self._split_before: set[tuple[Table, int]] = set()
        self._max_read: dict[Table, int] = {}
        self._poll_plan: _PollPlan | None = None
        self.cop = CopTracker()
        self._cop_store = cop_store(hass, entry.entry_id)
        self._cop_unsaved = False
        self._cop_dirty = False

    @override
    async def _async_setup(self) -> None:
        try:
            self.firmware = await read_firmware(self.unit)
        except UnsupportedFirmware as err:
            raise self._unsupported_firmware(err) from err
        except (ModbusError, GenesisError) as err:
            await self._async_disconnect_on_timeout(err)
            raise self._update_failed(err) from err

        self.device_info = DeviceInfo(
            identifiers={(DOMAIN, self.config_entry.entry_id)},
            manufacturer="Thermia",
            name=self.config_entry.title,
            model="Mega / Mega E"
            if self.profile is Profile.MEGA
            else "Genesis (Domestic)",
            sw_version=self.firmware,
        )
        catalog = await self.hass.async_add_executor_job(load_map, self.profile)
        self.registers = tuple(
            r
            for r in catalog
            if matches_features(r.features, self.installed_features)
            and (not r.installer or self.installer_access is not InstallerAccess.HIDDEN)
        )
        self._registers_by_key = {r.key: r for r in self.registers}
        self.derived_sensors = tuple(
            s
            for s in DERIVED_SENSORS
            if matches_features(s.features, self.installed_features)
        )
        # Discrete alarms first, then specific secondary bitfields, then combined.
        self.alarm_keys = tuple(
            r.key
            for r in sorted(
                filter(is_alarm, self.registers),
                key=lambda r: (
                    r.table is not Table.DISCRETE,
                    r.key in SECONDARY_COMBINED_ALARM_BITFIELD_KEYS,
                    r.address,
                ),
            )
        )
        deps: dict[str, frozenset[str]] = {
            ALARM_KEY: frozenset(
                r.key
                for r in self.registers
                if r.key in SUMMARY_ALARM_KEYS or r.device_class == "safety"
            ),
            **{s.key: s.deps for s in self.derived_sensors if s.deps},
        }
        for r in self.registers:
            if dep := (AVAILABLE_GEARS_KEY if r.gear_limit else r.curve_x_key):
                deps[r.key] = frozenset((dep,))
        self._poll_deps = deps
        if stored := await self._cop_store.async_load():
            try:
                self.cop.restore(dt_util.now().date(), stored)
            except KeyError, TypeError, ValueError:
                _LOGGER.warning("Ignoring malformed persisted energy data")
        ir.async_delete_issue(self.hass, DOMAIN, self._firmware_issue_id)

    @property
    def unsupported_registers(self) -> frozenset[str]:
        """Return register keys whose addresses the controller rejected."""
        return frozenset(self._unsupported)

    @property
    def available_gears(self) -> int | None:
        """Return the live integer gear count when reported by the controller."""
        return gear_count(self.data.values.get(AVAILABLE_GEARS_KEY))

    def unique_id(self, key: str) -> str:
        """Return the stable unique ID for an entity key on this config entry."""
        return f"{self.config_entry.entry_id}:{key}"

    def _entity_defaults(self) -> Iterator[tuple[Platform, str, bool]]:
        for r in self.registers:
            yield r.platform, r.key, r.enabled
        for s in self.derived_sensors:
            yield Platform.SENSOR, s.key, s.enabled

    def active_entity_keys(self) -> set[tuple[Platform, str]]:
        """Return all valid (platform, unique_id) pairs for this config entry."""
        return {(p, self.unique_id(k)) for p, k, _ in self._entity_defaults()}

    @callback
    @override
    def async_add_listener(
        self, update_callback: CALLBACK_TYPE, context: Any = None
    ) -> Callable[[], None]:
        """Invalidate the cached poll plan whenever active entities change."""
        self._poll_plan = None
        remove = super().async_add_listener(update_callback, context)

        @callback
        def _remove() -> None:
            self._poll_plan = None
            remove()

        return _remove

    def _get_poll_plan(self) -> _PollPlan:
        loaded = self.config_entry.state is ConfigEntryState.LOADED
        if loaded:
            if self._poll_plan is not None:
                return self._poll_plan
            contexts = frozenset(self.async_contexts())
        else:
            registry_enabled = {
                (e.domain, e.unique_id): not e.disabled
                for e in er.async_entries_for_config_entry(
                    er.async_get(self.hass), self.config_entry.entry_id
                )
            }
            allow_new = not self.config_entry.pref_disable_new_entities
            contexts = frozenset(
                key
                for platform, key, enabled in self._entity_defaults()
                if registry_enabled.get(
                    (platform, self.unique_id(key)), enabled and allow_new
                )
            )
        keys = set(contexts)
        for key in contexts:
            if deps := self._poll_deps.get(key):
                keys.update(deps)
        plan = _PollPlan(
            blocks=tuple(self._read_plan(keys)),
            derived_keys=contexts & COP_DERIVED_KEYS,
            alarm_keys=tuple(k for k in self.alarm_keys if k in keys),
            poll_alarm=ALARM_KEY in contexts,
        )
        if loaded:
            self._poll_plan = plan
        return plan

    def _read_plan(self, keys: Iterable[str]) -> Iterator[ReadBlock]:
        return plan_reads(
            (
                reg
                for key in keys
                if key not in self._unsupported
                and (reg := self._registers_by_key.get(key)) is not None
            ),
            self._split_before,
            self._max_read,
            self._unsupported_addresses,
        )

    @property
    def _active(self) -> bool:
        return not self.hass.is_stopping and self.config_entry.state in (
            ConfigEntryState.SETUP_IN_PROGRESS,
            ConfigEntryState.LOADED,
        )

    async def _async_disconnect_on_timeout(self, err: BaseException) -> None:
        if isinstance(err, ModbusTimeoutError):
            with suppress(ModbusError):
                await self.unit.disconnect()

    def _inactive_result(self) -> GenesisData:
        if not self.last_update_success or (data := self.data_or_none) is None:
            raise UpdateFailed
        return data

    @override
    async def _async_update_data(self) -> GenesisData:
        values: dict[str, Value] = {}
        async with self._io_lock:
            if not self._active:
                return self._inactive_result()
            try:
                if not self.last_update_success:
                    firmware = await read_firmware(self.unit)
                    if not self._active:
                        return self._inactive_result()
                    self._update_firmware(firmware)
                plan = self._get_poll_plan()
                for block in plan.blocks:
                    await self._async_read_block(block, values)
                sample_time = dt_util.now()
                poll_alarm = plan.poll_alarm and not self._poll_deps[
                    ALARM_KEY
                ].isdisjoint(values)
                alarms = build_alarm_snapshot(plan.alarm_keys, values)
                if poll_alarm and alarms.raised:
                    detail = dict(values)
                    for block in self._read_plan(
                        key for key in self.alarm_keys if key not in detail
                    ):
                        await self._async_read_block(block, detail)
                    alarms = build_alarm_snapshot(self.alarm_keys, detail)
            except UnsupportedFirmware as err:
                if not self._active:
                    return self._inactive_result()
                self.hass.config_entries.async_schedule_reload(
                    self.config_entry.entry_id
                )
                raise self._unsupported_firmware(err) from err
            except (ModbusError, GenesisError) as err:
                if not self._active:
                    return self._inactive_result()
                await self._async_disconnect_on_timeout(err)
                self.cop.reset_sample()
                raise self._update_failed(err) from err
            if not self._active:
                return self._inactive_result()
            if poll_alarm:
                values[ALARM_KEY] = alarms.state
            if self.cop.update(sample_time, values, plan.derived_keys):
                self._cop_dirty = True
                if not self._cop_unsaved:
                    self._cop_unsaved = True
                    self._cop_store.async_delay_save(self._cop_snapshot, COP_SAVE_DELAY)
        return GenesisData(values, alarms)

    def _update_firmware(self, firmware: str) -> None:
        if firmware == self.firmware:
            return
        _LOGGER.info(
            "The controller firmware changed from %s to %s", self.firmware, firmware
        )
        self.firmware = firmware
        self._unsupported.clear()
        self._unsupported_addresses.clear()
        self._split_before.clear()
        self._max_read.clear()
        self._poll_plan = None
        self.device_info.sw_version = firmware
        dr.async_get(self.hass).async_get_or_create_from_info(
            config_entry_id=self.config_entry.entry_id, device_info=self.device_info
        )

    def _unsupported_firmware(self, err: UnsupportedFirmware) -> ConfigEntryError:
        placeholders = {"version": str(err)}
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._firmware_issue_id,
            config_entry_id=self.config_entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="unsupported_firmware",
            translation_placeholders=placeholders,
        )
        return ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="unsupported_firmware",
            translation_placeholders=placeholders,
        )

    def _update_failed(self, err: ModbusError | GenesisError) -> UpdateFailed:
        failure = classify(err)
        if failure is Failure.CANNOT_CONNECT:
            return UpdateFailedUnreachable(
                translation_domain=DOMAIN, translation_key=failure
            )
        return UpdateFailed(
            translation_domain=DOMAIN,
            translation_key=failure,
            retry_after=BUSY_RETRY_AFTER if failure is Failure.BUSY else None,
        )

    async def _async_read_block(self, block: ReadBlock, data: dict[str, Value]) -> bool:
        if not self._active:
            return False
        if len(block.registers) > 1 and block.count > self._max_read.get(
            block.table, block.table.max_read
        ):
            for sub in plan_reads(
                block.registers,
                self._split_before,
                self._max_read,
                self._unsupported_addresses,
            ):
                await self._async_read_block(sub, data)
            return False
        try:
            raw = await read_wire(self.unit, block.table, block.address, block.count)
        except (IllegalDataAddressError, IllegalDataValueError) as err:
            if len(block.registers) == 1:
                if isinstance(err, IllegalDataValueError):
                    raise
                reg = block.registers[0]
                self._unsupported.add(reg.key)
                self._unsupported_addresses.update(
                    (reg.table, addr) for addr in reg.addresses
                )
                self._poll_plan = None
                _LOGGER.debug("The controller rejected the address for %s", reg.key)
                return False
            mid = len(block.registers) // 2
            left, right = block.registers[:mid], block.registers[mid:]
            ok = True
            max_ok = 0
            for subset in (left, right):
                for sub in plan_reads(
                    subset,
                    self._split_before,
                    self._max_read,
                    self._unsupported_addresses,
                ):
                    if await self._async_read_block(sub, data):
                        max_ok = max(max_ok, sub.count)
                    else:
                        ok = False
            if isinstance(err, IllegalDataValueError):
                limit = min(block.count - 1, max((block.count + 1) // 2, max_ok))
                self._max_read[block.table] = min(
                    self._max_read.get(block.table, block.table.max_read),
                    limit,
                )
                self._poll_plan = None
            elif ok:
                self._split_before.add((block.table, right[0].address))
                self._poll_plan = None
            return False
        for reg in block.registers:
            data[reg.key] = reg.decode(raw, reg.address - block.address)
        return True

    def _cop_snapshot(self) -> CopStorageData:
        self._cop_unsaved = False
        return self.cop.snapshot()

    async def async_flush_cop(self) -> None:
        """Persist pending energy totals before another coordinator can load them."""
        await self.async_shutdown()
        if self._cop_dirty:
            await self._cop_store.async_save(self._cop_snapshot())
            self._cop_dirty = False

    def _schedule_post_write_refresh(self) -> None:
        if self._active:
            self.config_entry.async_create_background_task(
                self.hass,
                self.async_request_refresh(),
                name=f"{DOMAIN} - {self.config_entry.title} - post-write refresh",
            )

    async def _async_read_one(self, register: Register) -> RawValue:
        try:
            raw = (await read_wire(self.unit, register.table, register.address, 1))[0]
        except (ModbusError, GenesisError) as err:
            if not self._active:
                raise _error("write_not_allowed", ServiceValidationError) from err
            await self._async_disconnect_on_timeout(err)
            raise _error(classify(err)) from err
        if not self._active:
            raise _error("write_not_allowed", ServiceValidationError)
        return raw

    async def async_press_button(self, register: Register) -> None:
        """Send an acknowledged ON command without reading or clearing the coil."""
        async with self._io_lock:
            self._check_write_allowed(register, command=True)
            try:
                await self.unit.write_coil(register.address, True)
            except ModbusError as err:
                await self._async_disconnect_on_timeout(err)
                self._schedule_post_write_refresh()
                raise _error("write_failed") from err
        if self._active:
            await self.async_request_refresh()

    async def async_write_value(self, register: Register, value: Value) -> None:
        """Validate the value, write once, and confirm the controller's response."""
        attempted = False
        async with self._io_lock:
            self._check_write_allowed(register)
            try:
                raw_value = register.encode_write(value)
            except ValueError as err:
                raise _error("invalid_value", ServiceValidationError) from err
            pre_raw: RawValue | None = None
            if (
                register.always_write
                or (pre_raw := await self._async_read_one(register)) != raw_value
            ):
                if register.requires_standby and raw_value:
                    mode_reg = self._registers_by_key[OPERATIONAL_MODE_KEY]
                    if (
                        mode_reg.decode([await self._async_read_one(mode_reg)])
                        != STANDBY_MODE
                    ):
                        raise _error("standby_required", ServiceValidationError)
                if register.gear_limit:
                    gears_reg = self._registers_by_key[AVAILABLE_GEARS_KEY]
                    gears = gear_count(
                        gears_reg.decode([await self._async_read_one(gears_reg)])
                    )
                    if gears is None or not 1 <= raw_value <= gears:
                        raise _error("invalid_gear", ServiceValidationError)
                attempted = True
                failure = "write_failed"
                try:
                    if isinstance(raw_value, bool):
                        await self.unit.write_coil(register.address, raw_value)
                    else:
                        await self.unit.write_register(register.address, raw_value)
                    failure = "readback_failed"
                    confirmed_raw = (
                        await read_wire(self.unit, register.table, register.address, 1)
                    )[0]
                    confirmed = _verify_readback(
                        register, pre_raw, raw_value, confirmed_raw
                    )
                except (ModbusError, GenesisError) as err:
                    await self._async_disconnect_on_timeout(err)
                    self._publish_value(register.key, None)
                    self._schedule_post_write_refresh()
                    raise _error(failure) from err
            else:
                confirmed = register.decode([raw_value])
            if self.data.values.get(register.key) != confirmed:
                self._publish_value(register.key, confirmed)
        if attempted and self._active:
            await self.async_request_refresh()

    def _check_write_allowed(
        self, register: Register, *, command: bool = False
    ) -> None:
        if not self.allow_writes:
            raise _error("writes_disabled", ServiceValidationError)
        if not register.writable or register.command is not command:
            raise _error("write_not_allowed", ServiceValidationError)
        if (
            register.installer
            and self.installer_access is not InstallerAccess.READ_WRITE
        ):
            raise _error("installer_access_required", ServiceValidationError)
        if (
            register.key in self._unsupported
            or self.config_entry.state is not ConfigEntryState.LOADED
            or self.hass.is_stopping
        ):
            raise _error("write_not_allowed", ServiceValidationError)
        if not self.last_update_success:
            exc_key = (
                self.last_exception.translation_key
                if isinstance(self.last_exception, UpdateFailed)
                else None
            )
            raise _error(
                exc_key
                if exc_key is not None and exc_key in Failure
                else Failure.CANNOT_CONNECT
            )

    @callback
    @override
    def async_update_listeners(self) -> None:
        self.always_update = False
        super().async_update_listeners()

    def _publish_value(self, key: str, value: Value) -> None:
        self.data = replace(self.data, values={**self.data.values, key: value})
        self.async_update_listeners()
        # Force the next refresh to notify even if it captured pre-write data.
        self.always_update = True

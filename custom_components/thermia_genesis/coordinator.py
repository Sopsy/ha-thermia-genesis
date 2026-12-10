"""Coordinate reads and validated writes for one Genesis controller."""

import asyncio
import logging
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import override

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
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
from modbus_connection import IllegalDataAddressError, ModbusError, ModbusUnit

from .const import (
    CONF_ALLOW_WRITES,
    CONF_FEATURES,
    CONF_INSTALLER_ACCESS,
    CONF_PROFILE,
    DOMAIN,
    Feature,
    InstallerAccess,
    Profile,
)
from .derived import (
    ALARM_KEY,
    DERIVED_SENSOR_KEYS,
    DERIVED_SENSORS,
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
    load_map,
    plan_reads,
    read_firmware,
    read_wire,
)

_LOGGER = logging.getLogger(__name__)
UPDATE_INTERVAL = timedelta(seconds=15)
BUSY_RETRY_AFTER = 30
COP_SAVE_DELAY = 60

type GenesisConfigEntry = ConfigEntry[GenesisCoordinator]


def cop_store(hass: HomeAssistant, entry_id: str) -> Store[CopStorageData]:
    """Return the entry's persisted energy store."""
    return Store(hass, 1, f"{DOMAIN}.energy.{entry_id}", atomic_writes=True)


def _error(
    key: str, cls: type[HomeAssistantError] = HomeAssistantError
) -> HomeAssistantError:
    return cls(translation_domain=DOMAIN, translation_key=key)


def _matches_features(
    required: tuple[Feature, ...], installed: frozenset[Feature]
) -> bool:
    return not required or any(feature in installed for feature in required)


@dataclass(frozen=True, slots=True)
class GenesisData:
    """Decoded readings of one poll and the alarms active at that time."""

    values: Mapping[str, Value] = field(default_factory=dict)
    alarms: AlarmSnapshot = field(default_factory=AlarmSnapshot)


class GenesisCoordinator(DataUpdateCoordinator[GenesisData]):
    """Share only the active entity reads over the Home Assistant Modbus unit."""

    config_entry: GenesisConfigEntry
    firmware: str
    device_info: DeviceInfo
    registers: tuple[Register, ...]
    derived_sensors: tuple[DerivedSpec, ...]
    alarm_registers: tuple[Register, ...]
    _poll_deps: dict[str, frozenset[str]]
    _bridgeable: set[tuple[Table, int]]
    _mode_register: Register
    _gears_register: Register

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
        self.installed_features = frozenset(map(Feature, entry.options[CONF_FEATURES]))
        self.installer_access = InstallerAccess(
            entry.options.get(CONF_INSTALLER_ACCESS, InstallerAccess.HIDDEN)
        )
        self.allow_writes = entry.options.get(CONF_ALLOW_WRITES) is True
        self._io_lock = asyncio.Lock()
        self._unsupported: set[str] = set()
        self.cop = CopTracker()
        self._cop_store = cop_store(hass, entry.entry_id)
        self._cop_unsaved = False
        self._unloading = False

    @override
    async def _async_setup(self) -> None:
        try:
            self.firmware = await read_firmware(self.unit)
        except UnsupportedFirmware as err:
            raise self._unsupported_firmware(err) from err
        except (ModbusError, GenesisError) as err:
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
        by_key = {r.key: r for r in catalog}
        self._mode_register = by_key[OPERATIONAL_MODE_KEY]
        self._gears_register = by_key[AVAILABLE_GEARS_KEY]
        self.registers = tuple(
            r
            for r in catalog
            if _matches_features(r.features, self.installed_features)
            and (not r.installer or self.installer_access is not InstallerAccess.HIDDEN)
        )
        self.derived_sensors = tuple(
            s
            for s in DERIVED_SENSORS
            if _matches_features(s.features, self.installed_features)
        )
        self._bridgeable = self._all_bridgeable()
        # Discrete alarms first, then specific secondary bitfields, then combined summaries.
        self.alarm_registers = tuple(
            sorted(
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
            self.cop.restore(dt_util.now().date(), stored)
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

    def _polled_keys(self) -> set[str]:
        if self.config_entry.state is ConfigEntryState.LOADED:
            keys = set(self.async_contexts())
        else:
            registry_enabled = {
                (e.domain, e.unique_id): not e.disabled
                for e in er.async_entries_for_config_entry(
                    er.async_get(self.hass), self.config_entry.entry_id
                )
            }
            keys = {
                key
                for platform, key, enabled in self._entity_defaults()
                if registry_enabled.get((platform, self.unique_id(key)), enabled)
            }
        for key in tuple(keys):
            if deps := self._poll_deps.get(key):
                keys.update(deps)
        return keys

    def _all_bridgeable(self) -> set[tuple[Table, int]]:
        return {
            (r.table, a) for r in self.registers if not r.command for a in r.addresses
        }

    def _read_plan(self, keys: Iterable[str]) -> Iterator[ReadBlock]:
        wanted = frozenset(keys)
        return plan_reads(
            (
                r
                for r in self.registers
                if r.key in wanted and r.key not in self._unsupported
            ),
            self._bridgeable,
        )

    @override
    async def _async_update_data(self) -> GenesisData:
        keys = self._polled_keys()
        values: dict[str, Value] = {}
        async with self._io_lock:
            try:
                if not self.last_update_success:
                    self._update_firmware(await read_firmware(self.unit))
                for block in self._read_plan(keys):
                    await self._async_read_block(block, values)
                sample_time = dt_util.now()
                alarms = build_alarm_snapshot(self.alarm_registers, values)
                if ALARM_KEY in keys and alarms.raised:
                    detail = dict(values)
                    for block in self._read_plan(
                        r.key for r in self.alarm_registers if r.key not in detail
                    ):
                        await self._async_read_block(block, detail)
                    alarms = build_alarm_snapshot(self.alarm_registers, detail)
            except UnsupportedFirmware as err:
                self.hass.config_entries.async_schedule_reload(
                    self.config_entry.entry_id
                )
                raise self._unsupported_firmware(err) from err
            except (ModbusError, GenesisError) as err:
                self.cop.reset_sample()
                raise self._update_failed(err) from err
            if ALARM_KEY in keys and not self._poll_deps[ALARM_KEY].isdisjoint(values):
                values[ALARM_KEY] = alarms.state
            if (
                self.cop.update(sample_time, values, keys & DERIVED_SENSOR_KEYS)
                and not self._cop_unsaved
            ):
                self._cop_unsaved = True
                if not self._unloading:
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
        self._bridgeable = self._all_bridgeable()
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
        try:
            raw = await read_wire(self.unit, block.table, block.address, block.count)
        except IllegalDataAddressError:
            if len(block.registers) == 1:
                reg = block.registers[0]
                self._unsupported.add(reg.key)
                self._bridgeable.difference_update(
                    (reg.table, a) for a in reg.addresses
                )
                _LOGGER.debug("The controller rejected the address for %s", reg.key)
                return False
            mid = len(block.registers) // 2
            left, right = block.registers[:mid], block.registers[mid:]
            ok = True
            for subset in (left, right):
                for sub in plan_reads(subset, self._bridgeable):
                    ok &= await self._async_read_block(sub, data)
            if ok:
                self._bridgeable.difference_update(
                    (block.table, a)
                    for a in range(left[-1].addresses.stop, right[0].address)
                )
            return False
        for reg in block.registers:
            start = reg.address - block.address
            data[reg.key] = reg.decode(raw[start : start + reg.format.width])
        return True

    def _cop_snapshot(self) -> CopStorageData:
        self._cop_unsaved = False
        return self.cop.snapshot()

    async def async_flush_cop(self) -> None:
        """Persist pending energy totals before another coordinator can load them."""
        self._unloading = True
        await self.async_shutdown()
        async with self._io_lock:
            if self._cop_unsaved:
                await self._cop_store.async_save(self._cop_snapshot())

    async def _async_read_one(self, register: Register) -> RawValue:
        try:
            return (await read_wire(self.unit, register.table, register.address, 1))[0]
        except (ModbusError, GenesisError) as err:
            raise _error(classify(err)) from err

    async def async_press_button(self, register: Register) -> None:
        """Send an acknowledged ON command without reading or clearing the coil."""
        attempted = False
        try:
            async with self._io_lock:
                self._check_write_allowed(register)
                attempted = True
                try:
                    await self.unit.write_coil(register.address, True)
                except ModbusError as err:
                    raise _error("write_failed") from err
        finally:
            if attempted:
                await self.async_request_refresh()

    async def async_write_value(self, register: Register, value: Value) -> None:
        """Validate the value, write once, and confirm the controller's response."""
        attempted = False
        try:
            async with self._io_lock:
                self._check_write_allowed(register)
                try:
                    raw_value = register.encode_write(value)
                except ValueError as err:
                    raise _error("invalid_value", ServiceValidationError) from err
                if (
                    register.always_write
                    or await self._async_read_one(register) != raw_value
                ):
                    if (
                        register.requires_standby
                        and raw_value
                        and self._mode_register.decode(
                            [await self._async_read_one(self._mode_register)]
                        )
                        != STANDBY_MODE
                    ):
                        raise _error("standby_required", ServiceValidationError)
                    if register.gear_limit:
                        gears = gear_count(
                            self._gears_register.decode(
                                [await self._async_read_one(self._gears_register)]
                            )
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
                        confirmed_raw = await read_wire(
                            self.unit, register.table, register.address, 1
                        )
                        if confirmed_raw[0] != raw_value:
                            raise InvalidResponse(
                                f"Unconfirmed write to {register.key}"
                            )
                    except (ModbusError, GenesisError) as err:
                        self._publish_value(register.key, None)
                        raise _error(failure) from err
                confirmed = register.decode([raw_value])
                if self.data.values.get(register.key) != confirmed:
                    self._publish_value(register.key, confirmed)
        finally:
            if attempted:
                await self.async_request_refresh()

    def _check_write_allowed(self, register: Register) -> None:
        if not self.allow_writes:
            raise _error("writes_disabled", ServiceValidationError)
        if not register.writable:
            raise _error("write_not_allowed", ServiceValidationError)
        if (
            register.installer
            and self.installer_access is not InstallerAccess.READ_WRITE
        ):
            raise _error("installer_access_required", ServiceValidationError)
        if (
            register.key in self._unsupported
            or self.config_entry.state is not ConfigEntryState.LOADED
        ):
            raise _error("write_not_allowed", ServiceValidationError)
        if not self.last_update_success:
            raise _error(Failure.CANNOT_CONNECT)

    def _publish_value(self, key: str, value: Value) -> None:
        self.data = replace(self.data, values={**self.data.values, key: value})
        self.async_update_listeners()

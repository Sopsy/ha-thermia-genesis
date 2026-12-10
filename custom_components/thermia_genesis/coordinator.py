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
from .controller import (
    Failure,
    Firmware,
    GenesisError,
    InvalidResponse,
    UnsupportedFirmware,
    classify,
    read_firmware,
    read_wire,
)
from .derived import (
    ALARM_KEY,
    COP_POWER_KEYS,
    COP_REGISTER_KEYS,
    DEFAULT_DISABLED_DERIVED_KEYS,
    DEMAND_POWER_DERIVED_KEYS,
    REALTIME_COP_KEY,
    SUMMARY_ALARM_KEYS,
    AlarmSnapshot,
    CopStorageData,
    CopTracker,
    active_derived_keys,
    build_alarm_snapshot,
    is_alarm,
)
from .registers import (
    AVAILABLE_GEARS_KEY,
    OPERATIONAL_MODE_KEY,
    STANDBY_MODE,
    RawValue,
    ReadBlock,
    Register,
    Table,
    Value,
    gear_count,
    load_map,
    plan_reads,
)

_LOGGER = logging.getLogger(__name__)
UPDATE_INTERVAL = timedelta(seconds=15)
BUSY_RETRY_AFTER = 30
COP_SAVE_DELAY = 60

type GenesisConfigEntry = ConfigEntry[GenesisCoordinator]


def cop_store(hass: HomeAssistant, entry_id: str) -> Store[CopStorageData]:
    """Return the entry's persisted energy store."""
    return Store(hass, 1, f"{DOMAIN}.energy.{entry_id}", atomic_writes=True)


@dataclass(frozen=True, slots=True)
class GenesisData:
    """Decoded readings of one poll and the alarms active at that time."""

    values: Mapping[str, Value] = field(default_factory=dict)
    alarms: AlarmSnapshot = field(default_factory=AlarmSnapshot)


class GenesisCoordinator(DataUpdateCoordinator[GenesisData]):
    """Share only the active entity reads over the Home Assistant Modbus unit."""

    config_entry: GenesisConfigEntry
    firmware: Firmware
    device_info: DeviceInfo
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
        self.derived_keys = active_derived_keys(self.installed_features)
        self._derived_key_set = frozenset(self.derived_keys)
        self.installer_access = InstallerAccess(
            entry.options.get(CONF_INSTALLER_ACCESS, InstallerAccess.HIDDEN)
        )
        self.allow_writes = entry.options.get(CONF_ALLOW_WRITES) is True
        self.registers: tuple[Register, ...] = ()
        self._io_lock = asyncio.Lock()
        self._unsupported: set[str] = set()
        self.cop = CopTracker()
        self._cop_store = cop_store(hass, entry.entry_id)
        self._cop_unsaved = False
        self._gear_limit_keys: frozenset[str] = frozenset()
        self._curve_x_keys: dict[str, str] = {}
        self.alarm_registers: tuple[Register, ...] = ()
        self._alarm_indicator_keys: frozenset[str] = frozenset()

    @override
    async def _async_setup(self) -> None:
        try:
            self.firmware = await read_firmware(self.unit)
        except UnsupportedFirmware as err:
            raise self._unsupported_firmware(err) from err
        except (ModbusError, GenesisError) as err:
            # Retry an implausible version too, as from a controller still starting.
            raise self._update_failed(err) from err

        self.device_info = DeviceInfo(
            identifiers={(DOMAIN, self.config_entry.entry_id)},
            manufacturer="Thermia",
            name=self.config_entry.title,
            model="Mega / Mega E"
            if self.profile is Profile.MEGA
            else "Genesis (Domestic)",
            sw_version=str(self.firmware),
        )
        catalog = await self.hass.async_add_executor_job(load_map, self.profile)
        by_key = {register.key: register for register in catalog}
        self._mode_register = by_key[OPERATIONAL_MODE_KEY]
        self._gears_register = by_key[AVAILABLE_GEARS_KEY]
        self.registers = tuple(
            register
            for register in catalog
            if (
                not register.features
                or any(
                    feature in self.installed_features for feature in register.features
                )
            )
            and (
                not register.installer
                or self.installer_access is not InstallerAccess.HIDDEN
            )
        )
        self._gear_limit_keys = frozenset(
            register.key for register in self.registers if register.gear_limit
        )
        # Heat curve Y setpoints name their outdoor temperature point.
        self._curve_x_keys = {
            register.key: x_key
            for register in self.registers
            if (x_key := register.curve_x_key) is not None
        }
        # The first active alarm in Thermia's address order names the Alarm sensor.
        self.alarm_registers = tuple(
            sorted(
                filter(is_alarm, self.registers),
                key=lambda register: (
                    register.table is not Table.DISCRETE,
                    register.address,
                ),
            )
        )
        # Polled for the Alarm sensor: the summary alarms raised with any alarm,
        # and safety alarms such as a refrigerant leak, which must never be missed.
        self._alarm_indicator_keys = frozenset(
            register.key
            for register in self.registers
            if register.key in SUMMARY_ALARM_KEYS or register.device_class == "safety"
        )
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

    def active_entity_keys(self) -> set[tuple[Platform, str]]:
        """Return all valid (platform, unique_id) pairs for this config entry."""
        return {
            (register.platform, self.unique_id(register.key))
            for register in self.registers
        } | {(Platform.SENSOR, self.unique_id(key)) for key in self.derived_keys}

    def is_writable(self, register: Register) -> bool:
        """Return whether the entry options allow writing this register."""
        return (
            register.writable
            and self.allow_writes
            and (
                not register.installer
                or self.installer_access is InstallerAccess.READ_WRITE
            )
        )

    def _polled_keys(self) -> set[str]:
        if self.config_entry.state is ConfigEntryState.LOADED:
            keys = set(self.async_contexts())
        else:
            # The first refresh runs before entities subscribe; honor existing
            # entity registry choices and fall back to map defaults for new ones.
            registry_enabled = {
                entity.unique_id: not entity.disabled
                for entity in er.async_entries_for_config_entry(
                    er.async_get(self.hass), self.config_entry.entry_id
                )
            }
            keys = {
                register.key
                for register in self.registers
                if registry_enabled.get(self.unique_id(register.key), register.enabled)
            }
            keys.update(
                key
                for key in self.derived_keys
                if registry_enabled.get(
                    self.unique_id(key), key not in DEFAULT_DISABLED_DERIVED_KEYS
                )
            )
        if keys & DEMAND_POWER_DERIVED_KEYS:
            keys.update(COP_REGISTER_KEYS)
        elif REALTIME_COP_KEY in keys:
            keys.update(COP_POWER_KEYS)
        if keys & self._gear_limit_keys:
            keys.add(AVAILABLE_GEARS_KEY)
        keys.update(
            [self._curve_x_keys[key] for key in keys & self._curve_x_keys.keys()]
        )
        if ALARM_KEY in keys:
            keys.update(self._alarm_indicator_keys)
        return keys

    def _read_plan(self, keys: Iterable[str]) -> Iterator[ReadBlock]:
        wanted = frozenset(keys)
        return plan_reads(
            register
            for register in self.registers
            if register.key in wanted and register.key not in self._unsupported
        )

    @override
    async def _async_update_data(self) -> GenesisData:
        keys = self._polled_keys()
        values: dict[str, Value] = {}
        async with self._io_lock:
            try:
                if not self.last_update_success:
                    # The controller restarts for a firmware update, so check the
                    # version once whenever it answers again after a failed poll.
                    self._update_firmware(await read_firmware(self.unit))
                for block in self._read_plan(keys):
                    await self._async_read_block(block, values)
                sample_time = dt_util.now()
                alarms = build_alarm_snapshot(self.alarm_registers, values)
                if ALARM_KEY in keys and alarms.raised:
                    alarms = await self._async_read_alarms(values)
            except UnsupportedFirmware as err:
                # Setting up again stops polling until the firmware is updated.
                self.hass.config_entries.async_schedule_reload(
                    self.config_entry.entry_id
                )
                raise self._unsupported_firmware(err) from err
            except (ModbusError, GenesisError) as err:
                self.cop.reset_sample()
                raise self._update_failed(err) from err
        if ALARM_KEY in keys and not self._alarm_indicator_keys.isdisjoint(values):
            values[ALARM_KEY] = alarms.state
        if self.cop.update(sample_time, values, keys & self._derived_key_set):
            self._schedule_cop_save()
        return GenesisData(values, alarms)

    def _update_firmware(self, firmware: Firmware) -> None:
        if firmware == self.firmware:
            return
        _LOGGER.info(
            "The controller firmware changed from %s to %s", self.firmware, firmware
        )
        self.firmware = firmware
        # The new release may answer addresses that the previous one rejected.
        self._unsupported.clear()
        self.device_info.sw_version = str(firmware)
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

    async def _async_read_alarms(self, values: Mapping[str, Value]) -> AlarmSnapshot:
        """Read the alarms of the selected features to name the raised ones."""
        detail = dict(values)
        missing = (
            register.key
            for register in self.alarm_registers
            if register.key not in detail
        )
        for block in self._read_plan(missing):
            await self._async_read_block(block, detail)
        return build_alarm_snapshot(self.alarm_registers, detail)

    async def _async_read_block(self, block: ReadBlock, data: dict[str, Value]) -> None:
        try:
            raw = await read_wire(self.unit, block.table, block.address, block.count)
        except IllegalDataAddressError:
            if len(block.registers) > 1:
                # Isolate unexpected address holes without dropping the whole controller.
                midpoint = len(block.registers) // 2
                for subset in (block.registers[:midpoint], block.registers[midpoint:]):
                    for subblock in plan_reads(subset):
                        await self._async_read_block(subblock, data)
            else:
                key = block.registers[0].key
                self._unsupported.add(key)
                _LOGGER.debug("The controller rejected the address for %s", key)
            return
        for register in block.registers:
            start = register.address - block.address
            data[register.key] = register.decode(
                raw[start : start + register.format.width]
            )

    def _schedule_cop_save(self) -> None:
        if not self._cop_unsaved:
            self._cop_unsaved = True
            self._cop_store.async_delay_save(self._cop_snapshot, COP_SAVE_DELAY)

    def _cop_snapshot(self) -> CopStorageData:
        self._cop_unsaved = False
        return self.cop.snapshot()

    async def async_flush_cop(self) -> None:
        """Persist pending energy totals before another coordinator can load them."""
        if self._cop_unsaved:
            await self._cop_store.async_save(self._cop_snapshot())

    async def async_press_button(self, register: Register) -> None:
        """Send an acknowledged ON command without reading or clearing the coil."""
        async with self._io_lock:
            self._check_write_allowed(register)
            try:
                await self.unit.write_coil(register.address, True)
            except ModbusError as err:
                error: ModbusError | None = err
            else:
                error = None
        # Re-read after every attempt, since a failed command may still have run.
        await self.async_request_refresh()
        if error is not None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="write_failed"
            ) from error

    async def async_write_value(self, register: Register, value: Value) -> None:
        """Validate the value, write once, and confirm the controller's response."""
        attempted = False
        try:
            async with self._io_lock:
                self._check_write_allowed(register)
                try:
                    raw_value = register.encode_write(value)
                except ValueError as err:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN, translation_key="invalid_value"
                    ) from err
                if (
                    register.always_write
                    or await self._async_read_prewrite(register) != raw_value
                ):
                    await self._async_check_write_prerequisites(register, raw_value)
                    attempted = True
                    await self._async_write_confirmed(register, raw_value)
                confirmed_value = register.decode([raw_value])
                if self.data.values.get(register.key) != confirmed_value:
                    self._publish_value(register.key, confirmed_value)
        finally:
            # Re-read after every write attempt, also one that was not confirmed.
            if attempted:
                await self.async_request_refresh()

    async def _async_write_confirmed(
        self, register: Register, raw_value: RawValue
    ) -> None:
        failure = "write_failed"
        try:
            if isinstance(raw_value, bool):
                await self.unit.write_coil(register.address, raw_value)
            else:
                await self.unit.write_register(register.address, raw_value)
            failure = "readback_failed"
            confirmed = await read_wire(self.unit, register.table, register.address, 1)
            if confirmed[0] != raw_value:
                raise InvalidResponse(f"Unconfirmed write to {register.key}")
        except (ModbusError, GenesisError) as err:
            self._publish_value(register.key, None)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key=failure
            ) from err

    async def _async_read_prewrite(self, register: Register) -> RawValue:
        try:
            return (await read_wire(self.unit, register.table, register.address, 1))[0]
        except (ModbusError, GenesisError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key=classify(err)
            ) from err

    async def _async_read_current(self, register: Register) -> Value:
        return register.decode([await self._async_read_prewrite(register)])

    async def _async_check_write_prerequisites(
        self, register: Register, raw_value: RawValue
    ) -> None:
        if (
            register.requires_standby
            and raw_value
            and await self._async_read_current(self._mode_register) != STANDBY_MODE
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="standby_required"
            )
        if register.gear_limit:
            gears = gear_count(await self._async_read_current(self._gears_register))
            if gears is None or not 1 <= raw_value <= gears:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="invalid_gear"
                )

    def _check_write_allowed(self, register: Register) -> None:
        if not self.allow_writes:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="writes_disabled"
            )
        if not self.is_writable(register):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="installer_access_required"
                if register.installer and register.writable
                else "write_not_allowed",
            )
        if (
            register.key in self._unsupported
            or self.config_entry.state is not ConfigEntryState.LOADED
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="write_not_allowed"
            )
        if not self.last_update_success:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key=Failure.CANNOT_CONNECT
            )

    def _publish_value(self, key: str, value: Value) -> None:
        # Publish the readback without resetting the poll or refresh debounce.
        self.data = replace(self.data, values={**self.data.values, key: value})
        self.async_update_listeners()

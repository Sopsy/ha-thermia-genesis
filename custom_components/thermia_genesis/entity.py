"""Shared device and entity metadata for Thermia Genesis entities."""

from collections.abc import Awaitable, Callable
from typing import override

from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import GenesisConfigEntry, GenesisCoordinator
from .registers import Register, Value

type PlatformSetup = Callable[
    [HomeAssistant, GenesisConfigEntry, AddConfigEntryEntitiesCallback],
    Awaitable[None],
]


def register_platform_setup(
    platform: Platform, entity_type: type[GenesisEntity]
) -> PlatformSetup:
    """Build an async_setup_entry that adds one entity per register on a platform."""

    async def async_setup_entry(
        hass: HomeAssistant,
        entry: GenesisConfigEntry,
        async_add_entities: AddConfigEntryEntitiesCallback,
    ) -> None:
        async_add_entities(
            entity_type(entry, register)
            for register in entry.runtime_data.registers
            if register.platform is platform
        )

    return async_setup_entry


class GenesisBaseEntity(CoordinatorEntity[GenesisCoordinator]):
    """Shared key-backed coordinator entity for registers and derived readings."""

    _attr_has_entity_name = True

    def __init__(
        self, entry: GenesisConfigEntry, key: str, *, enabled_default: bool
    ) -> None:
        coordinator = entry.runtime_data
        super().__init__(coordinator, context=key)
        self._key = key
        self._attr_unique_id = coordinator.unique_id(key)
        self._attr_translation_key = key
        self._attr_entity_registry_enabled_default = enabled_default
        self._attr_device_info = coordinator.device_info

    @property
    @override
    def available(self) -> bool:
        """Keep unsupported, missing-input, or disconnected entities unavailable."""
        return super().available and self._key in self.coordinator.data.values

    @property
    def reading(self) -> Value:
        """Return the latest decoded or derived value for this entity."""
        return self.coordinator.data.values.get(self._key)


class GenesisEntity(GenesisBaseEntity):
    """Represent one register in the selected controller map."""

    def __init__(self, entry: GenesisConfigEntry, register: Register) -> None:
        super().__init__(entry, register.key, enabled_default=register.enabled)
        self.register = register
        if register.category:
            self._attr_entity_category = EntityCategory(register.category)

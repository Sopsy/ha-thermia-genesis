"""Enumerated Thermia Genesis settings."""

from typing import override

from homeassistant.components.select import SelectEntity
from homeassistant.const import Platform

from .coordinator import GenesisConfigEntry
from .entity import GenesisEntity, register_platform_setup
from .registers import Register

PARALLEL_UPDATES = 1


class GenesisSelect(GenesisEntity, SelectEntity):
    """A setting with documented options."""

    def __init__(self, entry: GenesisConfigEntry, register: Register) -> None:
        super().__init__(entry, register)
        self._attr_options = register.option_names

    @property
    @override
    def current_option(self) -> str | None:
        """Return the last read or confirmed option."""
        return value if isinstance(value := self.reading, str) else None

    @override
    async def async_select_option(self, option: str) -> None:
        """Apply the chosen option through the guarded write path."""
        await self.coordinator.async_write_value(self.register, option)


async_setup_entry = register_platform_setup(Platform.SELECT, GenesisSelect)

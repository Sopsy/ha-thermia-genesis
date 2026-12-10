"""Boolean Thermia Genesis settings."""

from typing import Any, override

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import Platform

from .entity import GenesisEntity, register_platform_setup

PARALLEL_UPDATES = 1


class GenesisSwitch(GenesisEntity, SwitchEntity):
    """Expose a coil as a confirmed on/off setting."""

    @property
    @override
    def is_on(self) -> bool | None:
        """Return the latest read or verified coil state."""
        return value if isinstance(value := self.reading, bool) else None

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Set the coil through the guarded write path."""
        await self.coordinator.async_write_value(self.register, True)

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Clear the coil through the guarded write path."""
        await self.coordinator.async_write_value(self.register, False)


async_setup_entry = register_platform_setup(Platform.SWITCH, GenesisSwitch)

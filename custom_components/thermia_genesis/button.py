"""One-shot Thermia Genesis commands."""

from typing import override

from homeassistant.components.button import ButtonEntity
from homeassistant.const import Platform

from .entity import GenesisEntity, register_platform_setup

PARALLEL_UPDATES = 1


class GenesisButton(GenesisEntity, ButtonEntity):
    """Expose a command without treating the coil as a state."""

    @override
    def _state_snapshot(self) -> object:
        return self.coordinator.last_update_success

    @property
    @override
    def available(self) -> bool:
        """Follow connection availability without requiring a coil reading."""
        return self.coordinator.last_update_success

    @override
    async def async_press(self) -> None:
        """Send the command once."""
        await self.coordinator.async_press_button(self.register)


async_setup_entry = register_platform_setup(Platform.BUTTON, GenesisButton)

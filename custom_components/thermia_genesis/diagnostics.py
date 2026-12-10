"""Non-identifying diagnostics for Thermia Genesis."""

from dataclasses import asdict

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant

from .coordinator import GenesisConfigEntry
from .derived import DERIVED_SENSOR_KEYS

TO_REDACT = {CONF_HOST, CONF_PORT}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: GenesisConfigEntry
) -> dict[str, object]:
    """Report the loaded map, status, and readings with endpoint details redacted."""
    coordinator = entry.runtime_data
    readings = coordinator.data.values
    return {
        "entry": async_redact_data(
            {"data": dict(entry.data), "options": dict(entry.options)},
            TO_REDACT,
        ),
        "profile": coordinator.profile,
        "firmware": str(coordinator.firmware),
        "installer_access": coordinator.installer_access,
        "writes_enabled": coordinator.allow_writes,
        "poll_succeeded": coordinator.last_update_success,
        "registers": sorted(register.key for register in coordinator.registers),
        "polled_registers": sorted(readings.keys() - DERIVED_SENSOR_KEYS),
        "unsupported_registers": sorted(coordinator.unsupported_registers),
        "readings": dict(sorted(readings.items())),
        "alarms": asdict(coordinator.data.alarms),
    }

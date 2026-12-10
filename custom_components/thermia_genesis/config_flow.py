"""Configure a Thermia Genesis Modbus TCP controller."""

import re
from ipaddress import ip_address
from typing import Any, override

import probatio
from homeassistant.components.modbus import async_get_temporary_unit
from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector
from modbus_connection import ModbusError

from .const import (
    CONF_ALLOW_WRITES,
    CONF_FEATURES,
    CONF_INSTALLER_ACCESS,
    CONF_PROFILE,
    DEFAULT_PORT,
    DOMAIN,
    PROFILE_FEATURES,
    UNIT_ID,
    InstallerAccess,
    Profile,
)
from .controller import (
    GenesisError,
    UnsupportedFirmware,
    classify,
    connection_params,
    read_firmware,
)
from .coordinator import GenesisConfigEntry

DEFAULT_TITLE = "Thermia Genesis"
# RFC 1123 labels, plus underscores that local DNS and mDNS names often use.
_HOST_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?", re.ASCII)


def normalize_host(value: str) -> str:
    """Accept IP addresses and DNS hostnames, never URLs or embedded ports."""
    raw = value.strip()
    bracketed = raw.startswith("[") and raw.endswith("]")
    try:
        address = ip_address(raw[1:-1] if bracketed else raw)
    except ValueError:
        pass
    else:
        if bracketed and address.version != 6:
            raise ValueError("Square brackets are only valid for IPv6 addresses")
        return str(address)

    host = raw.lower().removesuffix(".")
    labels = host.split(".")
    if (
        not host
        or len(host) > 253
        or labels[-1].isdigit()
        or not all(_HOST_LABEL.fullmatch(label) for label in labels)
    ):
        raise ValueError("Expected an IP address or DNS hostname")
    return host


def endpoint_title(host: str, port: int) -> str:
    """Return an entry title that tells several controllers apart."""
    if port == DEFAULT_PORT:
        endpoint = host
    elif ":" in host:
        endpoint = f"[{host}]:{port}"
    else:
        endpoint = f"{host}:{port}"
    return f"{DEFAULT_TITLE} ({endpoint})"


CONNECTION_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_HOST): selector.TextSelector(),
        probatio.Required(CONF_PORT, default=DEFAULT_PORT): probatio.All(
            selector.NumberSelector(
                selector.NumberSelectorConfig(
                    mode=selector.NumberSelectorMode.BOX,
                    min=1,
                    max=65535,
                    step=1,
                )
            ),
            probatio.Port(),
        ),
        probatio.Required(CONF_PROFILE): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=list(Profile), translation_key=CONF_PROFILE
            )
        ),
    }
)


def features_selector(profile: Profile) -> selector.SelectSelector:
    """Build a profile-specific checkbox list of optional equipment."""
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=list(PROFILE_FEATURES[profile]),
            multiple=True,
            mode=selector.SelectSelectorMode.LIST,
            translation_key=CONF_FEATURES,
        )
    )


class GenesisConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up one controller and validate its connection without writing."""

    _pending_data: dict[str, Any]

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_connection_step("user", user_input, None)

    async def async_step_features(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select optional hardware and subsystems installed on the heat pump."""
        data = self._pending_data
        profile = Profile(data[CONF_PROFILE])
        if user_input is not None:
            self._async_abort_entries_match(
                {CONF_HOST: data[CONF_HOST], CONF_PORT: data[CONF_PORT]}
            )
            return self.async_create_entry(
                title=endpoint_title(data[CONF_HOST], data[CONF_PORT])
                if self._async_current_entries(include_ignore=False)
                else DEFAULT_TITLE,
                data=data,
                options={CONF_FEATURES: user_input[CONF_FEATURES]},
            )
        return self.async_show_form(
            step_id="features",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_FEATURES, default=[]): features_selector(
                        profile
                    ),
                }
            ),
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate new connection details for an existing entry."""
        return await self._async_connection_step(
            "reconfigure", user_input, self._get_reconfigure_entry()
        )

    async def _async_connection_step(
        self,
        step: str,
        user_input: dict[str, Any] | None,
        entry: GenesisConfigEntry | None,
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                host = normalize_host(user_input[CONF_HOST])
            except ValueError:
                errors[CONF_HOST] = "invalid_host"
            else:
                data = {**user_input, CONF_HOST: host}
                # The register maps don't expose a stable hardware identifier.
                endpoint = {CONF_HOST: host, CONF_PORT: data[CONF_PORT]}
                self._async_abort_entries_match(endpoint)

                try:
                    async with async_get_temporary_unit(
                        self.hass, connection_params(data), UNIT_ID
                    ) as unit:
                        await read_firmware(unit)
                except UnsupportedFirmware:
                    errors["base"] = "unsupported_firmware"
                except (ModbusError, GenesisError) as err:
                    errors["base"] = classify(err)
                except HomeAssistantError:
                    return self.async_abort(reason="endpoint_conflict")
                else:
                    # Another flow might have saved the endpoint during the probe.
                    self._async_abort_entries_match(endpoint)
                    if entry is None:
                        self._pending_data = data
                        return await self.async_step_features()
                    # A change of endpoint or register map requires a fresh opt-in.
                    valid_features = PROFILE_FEATURES[Profile(data[CONF_PROFILE])]
                    kept_features = [
                        feature
                        for feature in entry.options[CONF_FEATURES]
                        if feature in valid_features
                    ]
                    options = (
                        {
                            **entry.options,
                            CONF_ALLOW_WRITES: False,
                            CONF_FEATURES: kept_features,
                        }
                        if data != entry.data
                        else entry.options
                    )
                    title = (
                        endpoint_title(host, data[CONF_PORT])
                        if entry.title
                        == endpoint_title(entry.data[CONF_HOST], entry.data[CONF_PORT])
                        else entry.title
                    )
                    return self.async_update_reload_and_abort(
                        entry,
                        title=title,
                        data=data,
                        options=options,
                    )

        values = (
            user_input if user_input is not None else dict(entry.data) if entry else {}
        )
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(CONNECTION_SCHEMA, values),
            errors=errors,
        )

    @staticmethod
    @callback
    @override
    def async_get_options_flow(
        config_entry: GenesisConfigEntry,
    ) -> GenesisOptionsFlow:
        """Allow write opt-in and installer visibility to be changed later."""
        return GenesisOptionsFlow()


class GenesisOptionsFlow(OptionsFlowWithReload):
    """Configure how Home Assistant exposes controller settings."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the existing access options."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        options = self.config_entry.options
        profile = Profile(self.config_entry.data[CONF_PROFILE])
        return self.async_show_form(
            step_id="init",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_FEATURES, default=options[CONF_FEATURES]
                    ): features_selector(profile),
                    probatio.Required(
                        CONF_INSTALLER_ACCESS,
                        default=options.get(
                            CONF_INSTALLER_ACCESS, InstallerAccess.HIDDEN
                        ),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=list(InstallerAccess),
                            translation_key=CONF_INSTALLER_ACCESS,
                        )
                    ),
                    probatio.Required(
                        CONF_ALLOW_WRITES, default=options.get(CONF_ALLOW_WRITES, False)
                    ): selector.BooleanSelector(),
                }
            ),
        )

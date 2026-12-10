"""Exercise config flow, options flow, reconfigure, and endpoint conflicts."""

import asyncio
from typing import Any
from unittest.mock import patch

import probatio
import pytest
from homeassistant.components.modbus import async_get_temporary_unit
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.translation import async_get_translations
from modbus_connection import ModbusTimeoutError, ModbusTlsParams

from custom_components.thermia_genesis.config_flow import (
    DEFAULT_TITLE,
    default_title,
    normalize_host,
)
from custom_components.thermia_genesis.const import (
    CONF_ALLOW_WRITES,
    CONF_FEATURES,
    CONF_INSTALLER_ACCESS,
    CONF_PROFILE,
    DOMAIN,
    PROFILE_FEATURES,
    Feature,
    InstallerAccess,
    Profile,
)
from custom_components.thermia_genesis.registers import Failure
from tests.conftest import (
    BUSY,
    DEVICE_FAILURE,
    UNREACHABLE,
    Controller,
    configure,
    result_entry,
    serve,
    setup_rig,
)


def _schema_fields(result: ConfigFlowResult) -> list[dict[str, Any]]:
    schema = result["data_schema"]
    assert isinstance(schema, probatio.Schema)
    fields = probatio.to_field_list(schema, custom_serializer=cv.custom_serializer)
    assert isinstance(fields, list)
    return fields


async def test_flow_validation(hass: HomeAssistant, controller: Controller) -> None:
    config_t = await async_get_translations(hass, "en", "config", [DOMAIN])
    exc_t = await async_get_translations(hass, "en", "exceptions", [DOMAIN])
    for failure in Failure:
        assert config_t[f"component.{DOMAIN}.config.error.{failure}"]
        assert exc_t[f"component.{DOMAIN}.exceptions.{failure}.message"]
    for key in (
        "unsupported_firmware",
        "writes_disabled",
        "installer_access_required",
        "write_not_allowed",
        "standby_required",
        "invalid_gear",
        "invalid_value",
        "write_failed",
        "readback_failed",
    ):
        assert exc_t[f"component.{DOMAIN}.exceptions.{key}.message"]
    assert config_t[f"component.{DOMAIN}.config.error.endpoint_conflict"]

    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert flow["last_step"] is False

    async def submit(host: str, port: int | None = None) -> ConfigFlowResult:
        return await hass.config_entries.flow.async_configure(
            flow["flow_id"],
            {
                CONF_HOST: host,
                CONF_PORT: controller.port if port is None else port,
                CONF_PROFILE: Profile.DOMESTIC,
            },
        )

    assert (await submit("http://controller.local"))["errors"] == {
        CONF_HOST: "invalid_host"
    }
    assert not controller.requests
    async with serve(Controller()) as closed:
        closed_port = closed.port
    assert (await submit("127.0.0.1", port=closed_port))["errors"] == {
        "base": "cannot_connect"
    }
    controller.firmware = (0, 0, 0)
    assert (await submit("127.0.0.1"))["errors"] == {
        "base": "invalid_controller_response"
    }
    controller.firmware = (17, 0, 0)
    unsupported = await submit("127.0.0.1")
    assert unsupported["errors"] == {"base": "unsupported_firmware"}
    assert unsupported["description_placeholders"] == {"version": "17.0.0"}
    controller.fail_code = BUSY
    assert (await submit("127.0.0.1"))["errors"] == {"base": "controller_busy"}
    controller.fail_code = DEVICE_FAILURE
    assert (await submit("127.0.0.1"))["errors"] == {"base": "controller_error"}
    controller.fail_code = UNREACHABLE
    assert (await submit("127.0.0.1"))["errors"] == {"base": "cannot_connect"}

    controller.firmware = (17, 1, 0)
    controller.fail_code = None
    features_form = await submit(" 127.0.0.1 ")
    assert features_form["step_id"] == "features"
    # Domestic offers only Domestic features and rejects Mega-only features.
    assert _schema_fields(features_form)[0]["selector"]["select"]["options"] == list(
        PROFILE_FEATURES[Profile.DOMESTIC]
    )
    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(
            flow["flow_id"], {CONF_FEATURES: [Feature.TAP_WATER_CONTROLLER]}
        )
    created = result_entry(
        await hass.config_entries.flow.async_configure(
            flow["flow_id"], {CONF_FEATURES: [Feature.ROOM_SENSOR]}
        )
    )
    await hass.async_block_till_done()
    assert created.title == DEFAULT_TITLE
    assert created.data[CONF_HOST] == "127.0.0.1"
    assert created.options == {
        CONF_FEATURES: [Feature.ROOM_SENSOR],
        CONF_INSTALLER_ACCESS: InstallerAccess.HIDDEN,
        CONF_ALLOW_WRITES: False,
    }
    # Opening Configure offers only Domestic features, rejects Mega-only, and
    # submitting schema defaults is a no-op (no unnecessary reload).
    with patch.object(hass.config_entries, "async_schedule_reload") as reload_mock:
        opt = await hass.config_entries.options.async_init(created.entry_id)
        assert _schema_fields(opt)[0]["selector"]["select"]["options"] == list(
            PROFILE_FEATURES[Profile.DOMESTIC]
        )
        with pytest.raises(InvalidData):
            await hass.config_entries.options.async_configure(
                opt["flow_id"], {CONF_FEATURES: [Feature.TAP_WATER_CONTROLLER]}
            )
        done = await hass.config_entries.options.async_configure(opt["flow_id"], {})
        assert done["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    reload_mock.assert_not_called()
    assert created.options == {
        CONF_FEATURES: [Feature.ROOM_SENSOR],
        CONF_INSTALLER_ACCESS: InstallerAccess.HIDDEN,
        CONF_ALLOW_WRITES: False,
    }


def test_normalize_host_and_default_title() -> None:
    assert normalize_host("  HEAT-PUMP.Example. ") == "heat-pump.example"
    assert normalize_host("thermia") == "thermia"
    assert normalize_host("Heat_Pump.local") == "heat_pump.local"
    assert normalize_host("thermia_genesis") == "thermia_genesis"
    assert normalize_host(" [2001:DB8::1] ") == "2001:db8::1"
    assert normalize_host("fe80::1%eth0") == "fe80::1%eth0"
    assert normalize_host("192.168.1.20") == "192.168.1.20"
    for invalid in (
        "",
        ".",
        "heat-pump.local..",
        "[127.0.0.1]",
        "[not-an-ip]",
        "fe80::1%eth0:502",
        "fe80::1%eth 0",
        "fe80::1%http://bad",
        "192.168.1.999",
        "12345",
        "-bad.local",
        "bad-.local",
        "heat pump.local",
        "controller.local:502",
        f"{'a' * 64}.local",
        f"{'a' * 60}.{'b' * 60}.{'c' * 60}.{'d' * 60}.{'e' * 20}",
    ):
        with pytest.raises(ValueError):
            normalize_host(invalid)

    assert default_title(set()) == "Thermia Genesis"
    assert default_title({"Thermia Genesis"}) == "Thermia Genesis 2"
    assert (
        default_title({"Thermia Genesis", "Thermia Genesis 2"}) == "Thermia Genesis 3"
    )
    assert default_title({"Thermia Genesis 2"}) == "Thermia Genesis"
    assert default_title({"Basement", "Thermia Genesis"}) == "Thermia Genesis 2"


async def test_native_endpoint_conflict(
    hass: HomeAssistant, controller: Controller
) -> None:
    conflict_params = ModbusTlsParams(host="127.0.0.1", port=controller.port)
    async with async_get_temporary_unit(hass, conflict_params, 1):
        result = await configure(hass, controller)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "endpoint_conflict"}
    assert not hass.config_entries.async_entries(DOMAIN)

    rig = await setup_rig(hass, controller)
    assert rig.entry.unique_id is None
    assert await hass.config_entries.async_unload(rig.entry.entry_id)
    async with async_get_temporary_unit(hass, conflict_params, 1):
        assert not await hass.config_entries.async_setup(rig.entry.entry_id)
    assert rig.entry_state() is ConfigEntryState.SETUP_ERROR
    assert rig.entry.error_reason_translation_domain == "modbus"
    assert rig.entry.error_reason_translation_key == "device_in_use"
    assert await rig.reload()
    assert rig.entry_state() is ConfigEntryState.LOADED


async def test_reconfigure_keeps_options_and_titles(
    hass: HomeAssistant, controller: Controller
) -> None:
    first = await setup_rig(hass, controller)
    await first.set_options("read_write", True)
    assert (await first.reconfigure(controller.port))["reason"] == (
        "reconfigure_successful"
    )
    assert first.entry.options[CONF_ALLOW_WRITES] is True
    async with serve(Controller()) as second, serve(Controller()) as third:
        second_rig = await setup_rig(hass, second)
        await second_rig.set_options("hidden", True)
        assert second_rig.entry.options[CONF_ALLOW_WRITES] is True
        assert second_rig.entry.title == f"{DEFAULT_TITLE} 2"
        assert second_rig.device().name == f"{DEFAULT_TITLE} 2"

        # Changing only host/port (keeping the same profile) resets allow_writes to False.
        assert (await second_rig.reconfigure(third.port))["reason"] == (
            "reconfigure_successful"
        )
        assert second_rig.entry.options[CONF_ALLOW_WRITES] is False
        assert second_rig.entry.title == f"{DEFAULT_TITLE} 2"
        assert first.entry.title == DEFAULT_TITLE
        for rig in (first, second_rig):
            assert await hass.config_entries.async_unload(rig.entry.entry_id)


async def test_reconfigure_errors_and_repair_recovery(
    hass: HomeAssistant, controller: Controller
) -> None:
    rig = await setup_rig(hass, controller)

    flow = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": rig.entry.entry_id},
    )
    assert flow["type"] is FlowResultType.FORM
    assert flow["last_step"] is True
    assert {
        f["name"]: f["description"]["suggested_value"] for f in _schema_fields(flow)
    } == dict(rig.entry.data)

    bad_host = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {
            CONF_HOST: "bad host",
            CONF_PORT: controller.port,
            CONF_PROFILE: Profile.DOMESTIC,
        },
    )
    assert bad_host["errors"] == {CONF_HOST: "invalid_host"}
    assert {
        f["name"]: f["description"]["suggested_value"] for f in _schema_fields(bad_host)
    }[CONF_HOST] == "bad host"

    controller.firmware = (17, 0, 0)
    bad_fw = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {
            CONF_HOST: "127.0.0.1",
            CONF_PORT: controller.port,
            CONF_PROFILE: Profile.DOMESTIC,
        },
    )
    assert bad_fw["errors"] == {"base": "unsupported_firmware"}
    assert bad_fw["description_placeholders"] == {"version": "17.0.0"}

    controller.fail_code = UNREACHABLE
    offline = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {
            CONF_HOST: "127.0.0.1",
            CONF_PORT: controller.port,
            CONF_PROFILE: Profile.DOMESTIC,
        },
    )
    assert offline["errors"] == {"base": "cannot_connect"}
    controller.fail_code = None

    # A timeout while probing a shared connection recycles the half-open TCP socket.
    with (
        patch(
            "custom_components.thermia_genesis.config_flow.read_firmware",
            side_effect=ModbusTimeoutError("timed out"),
        ),
        patch(
            "modbus_connection.tmodbus.TmodbusUnit.disconnect",
            autospec=True,
        ) as disc,
    ):
        timed_out = await hass.config_entries.flow.async_configure(
            flow["flow_id"],
            {
                CONF_HOST: "127.0.0.1",
                CONF_PORT: controller.port,
                CONF_PROFILE: Profile.DOMESTIC,
            },
        )
    assert timed_out["errors"] == {"base": "cannot_connect"}
    disc.assert_awaited_once()

    # Colliding with a second configured entry aborts before probing, even if offline.
    async with serve(Controller()) as other:
        other_rig = await setup_rig(hass, other)
        other.fail_code = UNREACHABLE
        other.requests.clear()
        dup = await rig.reconfigure(other.port)
        assert dup["type"] is FlowResultType.ABORT
        assert dup["reason"] == "already_configured"
        assert not other.requests
        other.fail_code = None

        # Recovering an entry stuck in SETUP_ERROR clears its unsupported_firmware issue.
        controller.firmware = (17, 0, 0)
        await rig.reload()
        assert rig.entry_state() is ConfigEntryState.SETUP_ERROR
        issue_id = f"unsupported_firmware_{rig.entry.entry_id}"
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

        assert await hass.config_entries.async_remove(other_rig.entry.entry_id) == {
            "require_restart": False
        }
        assert (await rig.reconfigure(other.port))["reason"] == "reconfigure_successful"
        assert rig.entry_state() is ConfigEntryState.LOADED
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
        assert await hass.config_entries.async_unload(rig.entry.entry_id)


async def test_profile_switch_does_not_inherit_old_platform_enabled_state(
    hass: HomeAssistant, controller: Controller
) -> None:
    rig = await setup_rig(
        hass, controller, Profile.MEGA, (Feature.INTERNAL_IMMERSION_HEATER,)
    )
    await rig.set_options("view_only", False)
    # Simulate a legacy/stale enabled entry on another platform with the same unique_id.
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        rig.coord.unique_id("enabled_immersion_heater"),
        config_entry=rig.entry,
    )

    controller.requests.clear()
    assert (await rig.reconfigure(controller.port, Profile.DOMESTIC))["reason"] == (
        "reconfigure_successful"
    )
    assert rig.eid("sensor", "enabled_immersion_heater") is None
    assert rig.reg("select", "enabled_immersion_heater").disabled
    assert not controller.polled(3, 321)


async def test_concurrent_user_flows_abort_duplicate(
    hass: HomeAssistant, controller: Controller
) -> None:
    payload = {
        CONF_HOST: "127.0.0.1",
        CONF_PORT: controller.port,
        CONF_PROFILE: Profile.DOMESTIC,
    }
    # 1. Duplicate check on the features step aborts the second concurrent flow.
    flow1 = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    flow2 = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    step1 = await hass.config_entries.flow.async_configure(flow1["flow_id"], payload)
    step2 = await hass.config_entries.flow.async_configure(flow2["flow_id"], payload)
    assert step1["step_id"] == step2["step_id"] == "features"

    created = await hass.config_entries.flow.async_configure(
        flow1["flow_id"], {CONF_FEATURES: []}
    )
    assert created["type"] is FlowResultType.CREATE_ENTRY
    dup_features = await hass.config_entries.flow.async_configure(
        flow2["flow_id"], {CONF_FEATURES: []}
    )
    assert dup_features["type"] is FlowResultType.ABORT
    assert dup_features["reason"] == "already_configured"

    # 2. Duplicate check immediately after read_firmware aborts a racing connection step.
    async with serve(Controller()) as second:
        second_payload = {
            CONF_HOST: "127.0.0.1",
            CONF_PORT: second.port,
            CONF_PROFILE: Profile.DOMESTIC,
        }
        entered, release = asyncio.Event(), asyncio.Event()

        async def gated_read_firmware(_unit: object) -> str:
            if not entered.is_set():
                entered.set()
                await release.wait()
            return "17.1.11"

        racing = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        with patch(
            "custom_components.thermia_genesis.config_flow.read_firmware",
            side_effect=gated_read_firmware,
        ):
            racing_task = asyncio.create_task(
                hass.config_entries.flow.async_configure(
                    racing["flow_id"], second_payload
                )
            )
            await entered.wait()
            winner = await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_USER}
            )
            winner_step = await hass.config_entries.flow.async_configure(
                winner["flow_id"], second_payload
            )
            # Release after the winner creates the entry.
            winner_done = await hass.config_entries.flow.async_configure(
                winner_step["flow_id"], {CONF_FEATURES: []}
            )
            assert winner_done["type"] is FlowResultType.CREATE_ENTRY
            release.set()
            racing_res = await racing_task
        assert racing_res["type"] is FlowResultType.ABORT
        assert racing_res["reason"] == "already_configured"
        assert await hass.config_entries.async_unload(
            result_entry(winner_done).entry_id
        )

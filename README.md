# Thermia Genesis for Home Assistant

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Sopsy&repository=ha-thermia-genesis&category=integration)

Monitor and optionally control your Thermia Genesis heat pump locally over Modbus TCP/IP using Home Assistant's built-in Modbus connection. No cloud account or YAML setup is required.

This is an unofficial integration and is not affiliated with or endorsed by Thermia.

## Supported heat pumps and requirements

| Profile | Supported models |
| --- | --- |
| **Domestic** | Atlas, Calibra, Calibra E, Calibra Cool, Calibra RXT, Diplomat Inverter |
| **Mega** | Mega, Mega E |

- **Home Assistant:** `2026.12.0` or newer
- **Heat pump software:** Genesis `17.1` or newer (including Genesis `18`; older controller firmware is rejected)

## Installation

### Via Home Assistant Marketplace (recommended)

1. Select the **Open Marketplace repository** button above, or go to **Settings → Marketplace → Add from link**, enter `https://github.com/Sopsy/ha-thermia-genesis`, and install **Thermia Genesis**.
2. On a first install, you can proceed straight to setup without restarting. After updating an existing installation, restart Home Assistant when prompted.

### Manual installation

1. Copy `custom_components/thermia_genesis` into the `custom_components/` folder of your Home Assistant configuration directory.
2. Restart Home Assistant.

## Heat pump preparation and setup

1. On the heat pump touch display, open **Settings → BMS** and enable **Modbus TCP/IP**.
2. Connect the display's RJ45 network port to your local network.
   - Assign a DHCP reservation or static IP address so the heat pump's address does not change.
   - In multi-unit installations where a primary heat pump communicates with secondary units over the shared network port, follow Thermia's BMS guidance and configure a separate TCP port for Home Assistant.
   - Modbus TCP has no authentication or encryption. Keep the heat pump on a trusted local network and never expose its Modbus port to the internet.
3. In Home Assistant, go to **Settings → Devices & services → Add integration → Thermia Genesis**.
4. Enter the heat pump's hostname or IP address and TCP port (default `502`), choose **Domestic** or **Mega** to match your model family, and select any optional **Installed features** present on your system (such as distribution circuits, passive/active cooling, pool heating, room sensor, buffer tank, HGW, electric meter, or Smart Grid).

If the heat pump's IP address, port, or profile changes later, select **Reconfigure** on the integration entry rather than adding a second entry. Use either a hostname or an IP address for a given heat pump, not both.

The first heat pump is named **Thermia Genesis**. Additional heat pumps are numbered, such as **Thermia Genesis 2**, so existing entity IDs never change when you add another one. The name never includes the heat pump's address and is kept when you reconfigure the connection; rename the device in Home Assistant to give it a more descriptive name.

## Entities and controls

### Everyday monitoring and optional equipment

Out of the box, new setups enable only useful daily operational readings, controls, and long-term statistics:

- **Operating mode** and **Comfort wheel**
- **Outdoor**, **condenser outlet / inlet** (**HP supply / return**), **target supply** (plus **system supply** on **Mega**), and **weighted hot water** temperatures, along with **brine inlet / outlet** diagnostic temperatures (unconnected sensors reporting Genesis's `200.0 °C` sentinel appear as `unknown`)
- **Power output** and **Power consumption** in `W` (**heat**, **hot water**, and **combined**, plus **cooling** and **pool** when selected; **combined** is the heat pump's own reading), **Natural source power (combined)** in `W`, **COP real-time**, **COP daily** (same modes), and **combined energy** counters (**Delivered energy**, **Consumed electricity**, and **Natural source energy** in `kWh`). Per-mode energy counters, per-mode **Natural source power** (**heat**, **hot water**, and **pool**), **COP 30-day**, and **COP 365-day** are available but disabled by default.
- **Top active demand**, **internal immersion heater active step** (on **Domestic**), **heating season** status, **system supply temperature (heat curve)**, **minimum / maximum supply temperature** (for radiators and floor heating alike) and **heating season stop** settings, **Enable hot water**, **compressor run signal**, **compressor speed (%)**, **compressor and hot water run times**, and **Alarm**

**Alarm** shows **No alarms** during normal operation and the name of the active alarm, such as **High pressure switch alarm**, when one is raised. Active alarms are rare, so the alarm details are only read from the heat pump while one is raised. If several are active at once, it shows the first in Thermia's list and its `active_alarms` attribute lists them all. An alarm that Thermia does not list over Modbus shows as **Other alarm (see the heat pump display)**. The alarm summary, alarm class, and individual alarm binary sensors are disabled by default; enable them only if you want the raw **Problem**/**OK** states reported by the heat pump.

The **Active demands** diagnostic shows the name of the running demand, such as **Heat** or **Defrost**. If several run at once, it shows the first in Thermia's demand order (manual operation, defrost, hot water, heat, …) and its `active_demands` attribute lists them all. The secondary heat pump bitfields report how many units are set, with the unit numbers as an attribute. All states and attribute values are language-independent keys that the frontend translates, so automations keep working when you change the language.

Optional equipment is grouped into profile-aware **Installed features** checkboxes during setup and under **Configure** so uninstalled subsystems do not clutter the device page. Within any selected feature, core daily entities are enabled automatically while deep tuning parameters, 7-point curve coordinates, and individual fault bits remain disabled by default on the device page until enabled.

Your enabled and disabled entity choices are preserved across integration updates. Readings refresh every 15 seconds.

### Changing settings and installer access

All writes are turned off by default so the integration starts in safe, read-only monitoring mode.

Open **Configure** on the integration entry to adjust installed features, write permissions, and installer visibility:

| Setting | Options & behavior |
| --- | --- |
| **Installed features** | Select optional equipment installed on your heat pump (such as **Distribution circuit 1–5**, **Passive cooling**, **Active cooling**, **Pool heating**, **Room temperature sensor**, **Buffer tank**, **Hot gas water heating (HGW)**, **External additional heater**, **Electric meter / current limiter**, **Smart Grid / power control**, **External brine / groundwater pump**, **Secondary heat pumps (cascade)**, and **Mega** commercial modules). |
| **Allow Modbus writes** | Off by default. Settings such as **Operating mode**, **Comfort wheel**, **Enable hot water**, heating limits, and enabled feature controls always appear as `select`, `number`, `switch`, and `button` entities, but Home Assistant refuses changes until this is turned on. |
| **Installer access** | **Hidden** (default): installer-level commissioning settings are hidden and not polled.<br>**View only**: installer settings are shown, but changes are refused.<br>**Read and write where supported**: installer settings can be changed when **Allow Modbus writes** is also enabled. |

Important notes when enabling controls:

- **Installer access** only controls what Home Assistant shows; it does not unlock the password-protected installer menu on the heat pump display. Changing **Allow Modbus writes** or switching between **View only** and **Read and write** never changes entity IDs or customizations.
- Disabled settings still need to be enabled individually on the device page before they are polled or controlled.
- After every write, including one that could not be confirmed, Home Assistant refreshes active readings right away. Changing the controller address or profile via **Reconfigure** resets **Allow Modbus writes** back to off.
- Home Assistant validates values against the heat pump's Modbus format, documented ranges, available compressor gear count, and required operating state (for example, **Additional heater only (no compressor)** requires **Standby**). Temperature settings follow your unit system; values entered in `°F` are rounded to the controller's resolution. Choosing temperatures and settings that are safe for your heating system—such as underfloor supply limits—remains your or your installer's responsibility.
- Related switches are never toggled automatically. For example, **Fixed system supply setpoint** only takes effect while **Enable fixed system supply setpoint** is turned on, and on Domestic models Thermia specifies Normal hot water mode for hot water start/stop temperatures and gear limits.
- **Desired power consumption control mode** options show both meanings where SG-Ready and PL/LU modes use the same code differently; check which mode your controller uses.
- If you set **Outdoor temperature source** to **BMS register**, send **BMS outdoor temperature** updates at least once every 12 hours so the heat pump does not fall back to its wired sensor.
- **Reset all alarms** is a button that is disabled by default on the device page and requires **Allow Modbus writes**. Pressing it sends a single reset command; check the heat pump display or the **Alarm** sensor afterward to verify that the fault cleared.

## Automations and dashboards

- **Track daily performance:** Graph **Outdoor temperature**, **Condenser outlet temperature**, and **Hot water temperature (weighted)** on a history card—no write access needed.
- **Adjust modes and setpoints:** When writes are enabled, use standard Home Assistant actions: `select.select_option`, `number.set_value`, `switch.turn_on`, `switch.turn_off`, and `button.press`.
- **Get notified on faults:** Alert when **Alarm** leaves **No alarms** rather than resetting alarms automatically.

### Energy and COP

**COP real-time** uses the current delivered and consumed power readings. Each period COP (**COP daily**, **COP 30-day**, and **COP 365-day**) divides the total delivered energy by the total electricity consumed over its window, while cumulative `kWh` energy sensors (**Delivered energy**, **Consumed electricity**, and **Natural source energy**) record long-term statistics (`0.1 kWh` default display precision) and can be used directly in Home Assistant's Energy Dashboard. Natural-source energy is estimated from the positive difference between output and input during heating, hot water, and pool operation; cooling output is not heat extracted from the ground. Daily COP uses Home Assistant's local calendar day, and the 30-day and 365-day COPs use rolling windows including today.

The combined counters and the combined COP include every interval, also defrost, manual operation, standby, and idle time, so **Consumed electricity (combined)** is everything the heat pump unit draws and suits the Energy Dashboard's individual device consumption. The heat, cooling, hot water, and pool counters only include time spent in that demand, so their sum is lower than the combined total.

The per-demand **Power output**, **Power consumption**, and **Natural source power** sensors show the live value while the top active demand is theirs (anti-legionella counts as hot water, passive and active cooling as cooling) and `0 W` otherwise, so they do not become `unknown` while another demand runs. During defrost, manual operation, standby, or idle they all read `0 W`, and together they never exceed their **(combined)** sensor. **Power output (combined)** and **Power consumption (combined)** are the heat pump's own readings. All power sensors, including the electric meter, report in `W` so they can share a graph.

Modbus provides live power, not the historical energy counters on the Thermia display. Home Assistant estimates energy between successful polls, skips gaps longer than 30 seconds, and saves the totals across restarts. It cannot backfill energy from before tracking began or while disconnected.

### Example: Notify when an alarm starts

Create an automation, choose **Edit in YAML**, and paste the example below (adjusting `entity_id` if your device name differs). The `from: "none"` filter prevents repeat alerts if Home Assistant reconnects while an alarm is already active; remove it if you also want alerts on startup or reconnect.

```yaml
alias: Thermia Genesis alarm
triggers:
  - trigger: state
    entity_id: sensor.thermia_genesis_alarm
    from: "none"
actions:
  - action: persistent_notification.create
    data:
      title: Thermia Genesis alarm
      message: "{{ state_translated('sensor.thermia_genesis_alarm') }}"
      notification_id: thermia_genesis_alarm
```

## Troubleshooting and limitations

### Troubleshooting

- **Cannot connect:** Verify that **Modbus TCP/IP** is enabled under **Settings → BMS** on the display, and check the network cable, IP/hostname, TCP port, and local firewall rules. Make sure you are connecting to the primary heat pump rather than a secondary unit or another Modbus device.
- **Busy or rejected requests:** If the heat pump answers with a Modbus error instead of data, Home Assistant logs it as an error rather than a lost connection. A busy controller is retried after 30 seconds; repeated rejections usually mean the address points to a different Modbus device or the wrong profile is selected.
- **Unavailable or unexpected readings:** Confirm that you selected the matching **Domestic** or **Mega** profile and only enabled optional entities for hardware installed on your system.
- **Repairs notifications:** Check **Settings → System → Repairs**. If the heat pump firmware is older than `17.1`, update the heat pump and reload the integration. Later firmware updates need no action, since Genesis releases keep their Modbus registers backward compatible; the software version on the device page updates as soon as the heat pump answers again after restarting.
- **Write not confirmed:** Check the current setting on the heat pump display before retrying—a communication error during readback does not guarantee that the controller ignored the write.
- **Reporting an issue:** Open an issue on [GitHub](https://github.com/Sopsy/ha-thermia-genesis/issues) with your Home Assistant version, selected profile, and Genesis firmware version, and attach **Download diagnostics** from the integration entry menu. Diagnostics automatically redact your controller's host and port.

### Known limitations

- Supports Modbus TCP on primary Genesis `17.1+` controllers listed above. Modbus RTU, serial gateways, and separate entries for secondary units are not supported.
- The controller protocol does not expose an automatic model-family or accessory identifier, so the **Domestic** or **Mega** profile and optional equipment entities must be selected manually.
- Registers introduced in firmware versions after Genesis `17.1` are not yet included in the catalog.

## Removing the integration

1. Go to **Settings → Devices & services → Thermia Genesis**, open the menu next to your heat pump entry, and select **Delete**. Home Assistant stops polling and removes the device and its entities. Update or delete any automations that used them.
2. To uninstall the integration files after removing all entries, uninstall **Thermia Genesis** in **Settings → Marketplace** (or delete `custom_components/thermia_genesis` for a manual install), then restart Home Assistant.

Deleting the integration in Home Assistant does not revert settings previously written to the heat pump. If nothing else on your network uses Modbus TCP, you can optionally turn it off again under **Settings → BMS** on the heat pump display.

## Development

### Architecture and protocol notes

- **Sources:** Register catalogs are built from Thermia's Genesis 17.1 Modbus protocol guides (`ACMBDH01UG0402` for Domestic and `ACME01UG01202` for Mega/Mega E) and default visibility follows Thermia's Atlas/Calibra user guide (`BWCA01UG0202`). They cover 266 zero-based Modbus addresses on Domestic (93 writable settings + `reset_all_alarms`) and 484 on Mega (207 writable settings + `reset_all_alarms`), combining 32-bit MSW/LSW pairs into single sensors.
- **Connection & polling:** Uses Home Assistant 2026.12's native `modbus` unit APIs (`async_get_unit` / `async_get_temporary_unit`) with a single `DataUpdateCoordinator` (`UPDATE_INTERVAL = 15s`, `always_update=False`) and a 1-second immediate `Debouncer` for post-write refreshes. `plan_reads()` batches same-table addresses up to read limits (125 registers or 2000 bits by default). `IllegalDataAddressError` isolates unsupported addresses or split boundaries, and `IllegalDataValueError` lowers the per-table read limit, until reload or a firmware change. Timeouts recycle the TCP socket via `unit.disconnect()` so a half-open connection recovers on the next poll. The firmware version is read at setup and on the first successful poll after a failed one, since a firmware update restarts the controller, but never during regular polling. Genesis releases keep their registers backward compatible, so a new version only updates the device's `sw_version` in place, while one older than `17.1` reloads the entry so setup reports it. Only connection errors and timeouts mark the controller unreachable; Modbus exception replies and malformed responses are regular update failures.
- **Alarm sensor:** While enabled, every poll reads the summary and class alarm bits and any `safety` alarm. Only when one of them is set does the same poll read every alarm register of the selected features (discrete `problem`/`safety` bits and the secondary unit bitfields), enabled or not. The state is the first active alarm in Thermia's address order (discrete inputs, then specific secondary bitfields, then combined secondary summaries), `other` when only a summary or class bit is set, or `none`. Its `ENUM` options come from the same registers, and each alarm's state translation must match that alarm's entity name.
- **Write safety:** Every write acquires the coordinator I/O lock, checks the entry options and the last poll result, reads the current value (except for `always_write` registers), checks register-specific prerequisites, encodes exact wire values without rounding, verifies readback (accepting controller-rounded or clamped scalar number values while rejecting unchanged/ignored writes), and then refreshes—scheduling a background refresh on failure (`reset_all_alarms` sends a single acknowledged `ON` pulse to coil `3` without polling or clearing). Writable temperature and temperature-delta numbers use `NumberDeviceClass.TEMPERATURE` and `NumberDeviceClass.TEMPERATURE_DELTA`; values Home Assistant converts from another unit are rounded to the register resolution before encoding.
- **Catalogs, translations, and icons:** Shared definitions live in `custom_components/thermia_genesis/register_maps/common.yaml`, grouped by Modbus table (`input`, `discrete`, `holding`, `coil`), with profile overrides and additions in `domestic.yaml` and `mega.yaml`. Always use Thermia's zero-based **Address** column, never **De Facto Address**. Where the address lists and subsystem tables disagree on a unit (for example `%` for the cooling mix valve, pool charge, WCS return, and surplus heat chiller setpoints), follow the physical quantity and cite the source in a comment. `registers.py` infers `table` and `writable` from the enclosing section, `format` (`bit`/`u16`), `scale` (`1`), `device_class` from unambiguous units, `state_class` on input registers with a unit, `precision`, `category: diagnostic` on discrete inputs and commands, `category: config` on writable settings, `enabled: false` on `features`/`installer`/discrete alarms, and `min: 1` on `gear_limit` registers; only non-default formats and scales are written explicitly. The test suite validates catalog schemas, wire formats, address uniqueness, and that every entity, state, and icon has a translation. Device rules are declared per register: `scale`/`multiplier`/`offset` (the raw value is shifted, divided, or multiplied into the native unit, for example `W` from Thermia's `0.01 kW` power steps or Mega's `-20 K` comfort wheel offset), `min`/`max` (documented range), `precision` (display precision override), `command` (one-shot button), `gear_limit` (bounded by the live available gear count), `requires_standby` (only switched on in **Standby**), and `always_write` (written even when unchanged). Registers with `features` (OR list, with nested lists for AND combinations) start disabled unless they set `enabled: true`; `installer` registers always start disabled; `state_class` and `precision` only apply to read-only sensors, and `category: config` only to writable settings. Ship finished strings in `custom_components/thermia_genesis/translations/en.json` (custom integrations do not use `strings.json`) and entity/state icons in `custom_components/thermia_genesis/icons.json`.

### Local checks

With Python 3.14, install `requirements-test.txt` and run:

```shell
python -m pytest --cov=custom_components.thermia_genesis --cov-branch --cov-report=term-missing
python tests/check_coverage.py
python -m mypy custom_components tests
python -m ruff check custom_components tests
python -m ruff format --check custom_components tests
```

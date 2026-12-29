# Serin integration for Home Assistant

The Serin integration connects Home Assistant to a Serin heat pump
controller on your local network. You can see and control each zone of
your heat pump system, see the readings of each indoor and outdoor unit,
and get a notification when a unit has a problem.

The integration uses the Serin Common API on your local network.
The controller sends changes to unit and zone readings as they happen.
Home Assistant reads [controller health](#the-controllers-health) separately.

## Supported devices

- Serin controllers whose firmware serves the Common API, version 1. The
  controller's web page shows the firmware version. If the firmware is too
  old, Home Assistant shows a repair that tells you to update it.
- All Serin firmware variants that serve the Common API: controllers with
  many zones and controllers with one unit.

## Installation

1. In HACS, search for **Serin** and download the integration. If it
   does not appear, open the HACS menu, choose **Custom repositories**,
   enter `https://github.com/Serin-Labs/serin-homeassistant` and select
   **Integration**. Add the repository, then search again.
   See the [HACS instructions](https://www.hacs.xyz/docs/faq/custom_repositories/).
   For a manual install, copy `custom_components/serin` from the
   [latest release](https://github.com/Serin-Labs/serin-homeassistant/releases/latest)
   into the `custom_components` folder of your Home Assistant configuration.
2. Restart Home Assistant. Home Assistant can discover controllers only
   after this restart.
3. Home Assistant finds Serin controllers on your network by itself. Go to
   **Settings** > **Devices & services**. If the controller shows as
   **Discovered**, select **Add**. If it does not show, select
   **Add integration** and search for **Serin**. Home Assistant shows the
   controllers it finds on your network that are not set up. Select your
   controller, or select **Enter an address** and enter the address of the
   controller.
4. If the controller has a password, enter it. Home Assistant uses the
   password one time to get a token of its own from the controller. Home
   Assistant does not keep the password.

### Installation parameters

| Parameter | Description |
|---|---|
| Host | The IP address of the controller, or its host name, for example `serin-3f2a.local`. |
| Password | Only when the controller has a password. The password of the controller's web page. |

After setup, you can choose whether diagnostic entities
[follow detailed polling](#follow-detailed-polling). This option is off by default.

## Removal

1. Go to **Settings** > **Devices & services** and select **Serin**.
2. Open the menu of the controller's entry and select **Delete**.

Home Assistant then deletes its token from the controller. If the
controller is off or not on the network at that time, the token stays on
the controller: delete it on the controller's web page.

To remove the integration completely, remove it in HACS too, then restart
Home Assistant.

## Devices and entities

| Device | Entities |
|---|---|
| The controller | **Firmware version**, **Firmware update**, **Bus down** and any additional controller diagnostics listed below; **Wi-Fi signal**, **Last restart** and **Restart reason** when the controller reports them (disabled by default) |
| Each zone | Climate entity |
| Each indoor unit | Room temperature, **Filter**, **Fault**, **Power (status report)** or **Running** (disabled by default), **Reset filter sign** button when supported, **Unit unreachable** and **Recorded fault** problems |
| Each outdoor unit | Outdoor air temperature, compressor frequency, **Compressor running**, **Compressor operating hours** when supported, **Fault**, **Unit unreachable** and **Recorded fault** problems |

Every controller reports **Bus down**. Depending on the controller and
firmware, the Diagnostics section can also show **Bus errors**, **Device
storage error** and **Controller address in use** as problems. **Group
map changed** is informational. These extra diagnostics appear only when
the controller declares support. After reconnecting, Home Assistant waits
for the new list of supported issues before showing an all-clear.

A zone with one indoor unit is one device that holds the climate entity
and the unit's entities. A zone with more than one unit is a device for the
climate entity, and each of its units is a device of its own. A controller
with one unit is one device.

A unit shows only the readings it sends. Power and energy sensors show for
units that send them.

On M-NET, changing a unit's address keeps its identity and history. When
you declare a replacement, the zone keeps its climate entity. New readings
on the replacement use entity IDs that include the controller and equipment
numbers to keep their history separate. Check automations that reference
the old unit's readings.

On M-NET, update both the controller and the integration to see **Power
(status report)**. The controller identifies this as a second power report.
The climate entity uses the newer power reading. Older firmware leaves this
reading labeled **Running**, and the climate entity uses the primary power
reading alone. **Thermostat demand** tells you whether the indoor unit
is calling for conditioning. **Outdoor unit mode** shows the mode.

On M-NET, **Compressor running** appears on the outdoor unit once
the controller reports a current, valid activity reading. A positive
compressor frequency means On and zero means Off. Missing, stale or
invalid readings then show as unknown.
With older firmware, check **Compressor frequency** directly. The indoor
power setting cannot tell you whether the compressor is running. The
older **Outdoor unit running** flag can read Off during heating. It
remains a separate service reading with its own history.

**Compressor operating hours** shows the counter the outdoor unit reports.
Home Assistant enables it by default once the controller is set to read
it and receives a current, valid value. Zero is a valid count. If the
reading later expires, the sensor shows unknown.

**Recorded fault** shows an issue the controller has recorded. Current
M-NET firmware has no live fault source for opening a new issue. An old
malfunction log is historical and cannot open one. An off state or an
empty list of issues does not establish that the unit is healthy.

When equipment moves or is replaced, use firmware that identifies the
subject of each issue. Older firmware can send an address or an equipment
number without saying which. If those numbers identify different units,
the integration leaves the issue unassigned. An old equipment number
that now names only a reused address can still be mistaken for that address.

### The controller's health

A controller that reports its own health has three more diagnostic
sensors on its device. They are disabled by default. To use one, open the
controller's device page, select the entity, and enable it.

| Sensor | What it shows |
|---|---|
| **Wi-Fi signal** | The strength of the controller's Wi-Fi connection in dBm. A value nearer to zero is stronger. As a guide, a value below −75 dBm is weak. |
| **Last restart** | The time the controller last started. The value changes only when the controller starts again. |
| **Restart reason** | Why the controller last started. |

**Restart reason** has these states. An automation uses the word in the
first column.

| State | Shown as | Meaning |
|---|---|---|
| `poweron` | Power on | Power was applied. |
| `sw` | Software restart | The firmware restarted the controller: an update, a setting that needs a restart, or a restart that you asked for. |
| `ext` | Reset button | The reset pin or button. |
| `brownout` | Low supply voltage | The supply voltage fell too low. |
| `pwr_glitch` | Power supply fault | A fault of the supply was detected. |
| `panic` | Software fault | A fault in the firmware. |
| `task_wdt`, `int_wdt`, `wdt` | Task watchdog, Interrupt watchdog, Watchdog | The firmware stopped responding, and the controller restarted itself. |
| `cpu_lockup` | Processor stopped responding | The processor stopped. |
| `deepsleep`, `sdio`, `usb`, `jtag`, `efuse` | Wake from sleep, SDIO reset, USB reset, JTAG reset, Chip configuration fault | Causes that do not occur in normal use. |

The state is unknown when the controller cannot tell the reason.

The integration makes a sensor only for a value that the controller
reports. A controller with older firmware, or a controller that does not
report its health, has none of these sensors. After a firmware update that
adds them, reload the integration.

If **Last restart** changes when you did not restart the controller, look
at **Restart reason**. A watchdog, a software fault or a low supply voltage
is a reason to report the problem.

Home Assistant calculates **Last restart** from its own clock and the
controller's running time, once for each start of the controller. It keeps
the value while the controller runs and when Home Assistant restarts. A
correction that moves Home Assistant's clock back does not change the
value. A correction that moves the clock forward by more than one minute
can change the value once, because Home Assistant cannot tell that
correction from a restart of the controller.

### Service readings

A controller can also describe the other readings that it decodes from each
unit, for example pipe temperatures, pressures, valve positions and
compressor current. The list comes from the controller's firmware, so it
grows when the firmware learns more about a unit. A controller with older
firmware sends no list, and then only the entities above show.

- Each described reading of a unit is a diagnostic sensor. A reading that
  is on or off is a diagnostic binary sensor.
- The controller supplies English names. Identifying the equipment can
  refine a name. Your custom name and entity ID stay the same.
- For ordinary readings, Home Assistant enables an entity once the
  controller is set to read it. To see more readings, turn on the
  corresponding group in **Detailed polling** on the controller.
- Some fields depend on the equipment. For these fields, the controller
  must also report a usable value before Home Assistant creates an entity
  or enables one the integration disabled. A one-off read with the group
  off does not create an entity.
- Service-only readings stay disabled until you enable them yourself.
- When Home Assistant enables an existing entity, it reloads the integration
  about 30 seconds later.
- Home Assistant preserves your manual choices. By default, stopping a
  polling group leaves its existing entities enabled.
- If you turned off **Enable newly added entities** in the system options
  of the controller's entry, all new service readings are disabled, and
  Home Assistant does not enable them. Enable the entities that you want.
- Missing, stale or unreliable readings show as unknown.
- Pressures show in kPa or in the pressure unit of your Home Assistant,
  without decimals. Temperatures show with one decimal, also in °F.
- Home Assistant applies the display precision where it shows a value. The
  state itself keeps all the decimals of a converted value, for example
  33.08 °F for 0.6 °C. The REST API, **Developer tools** > **States** and
  the template `states('sensor.x')` show that value; the template
  `states('sensor.x', rounded=True)` shows the rounded value.
- When a reading leaves the controller's list, for example after a firmware
  update, Home Assistant removes its entity.

### Follow detailed polling

To stop recording a group's readings when you turn the group off, go to
**Settings** > **Devices & services** > **Serin** and open the controller's
options. Turn on **Follow detailed polling** and select the existing
readings you want to include. The setting is off by default.

A disabled entity stops recording new history and cannot be used in
automations. Its entity ID and existing history stay in place. When the
group starts again, Home Assistant enables the reading once it qualifies.
Changing the interval or temporarily losing contact with a unit leaves
the entity enabled.

New supported readings supplied only by detailed polling follow the
setting automatically. This requires controller firmware that identifies
these readings. Standing readings, service-only fields, and entities you
disabled yourself are excluded. You can stop following one reading by
changing its enabled status manually or clearing it in the options. Turn
the setting off to keep all entities at their current status and return to
the default behavior.

### Supported functions

The climate entity of a zone can:

- Turn the zone on and off.
- Set the mode: cool, heat, dry, fan only and heat/cool (the controller
  changes between heating and cooling by itself).
- Set the target temperature, with the range and step of the current mode.
  In heat/cool mode, a unit with two setpoints shows a target range.
- Set the fan speed, the vane position or swing, and the horizontal vane
  position or swing, when the zone's units have them.

The options in each list are the options that the zone's units accept. The
controller's web page sets which modes and positions a zone shows.

When the controller reports the number of fan speeds, the English labels
match the web interface. Three speeds use **Low**, **Med** and **High**.
Four speeds add **Max**. In automations, `mid_high` selects the middle
speed on a three-speed unit and the third speed on a four-speed unit.
`high` always selects the highest fixed speed.

Automatic changeover appears as **Heat/cool** in the Serin integration.
Use `heat_cool` for this mode in native Home Assistant automations. Existing
MQTT automations use `auto` for the same setting.

For a combined mode and temperature request, Serin checks the target
against the new mode before sending a change. It waits for the unit to
report that mode before sending the temperature. If only the mode takes
effect, check the reported mode and setpoint before trying again.
Fahrenheit controls use 1 °F steps on half-degree Celsius equipment and
2 °F steps on whole-degree equipment. The integration rounds an in-range
target to the nearest supported Celsius value.

The **Reset filter sign** button appears when the unit first offers the
command. It becomes unavailable when the unit withdraws the command.
Select it after you clean the filter.

**Firmware version** in Diagnostic shows the version running on the
controller. You can also find it in Device info. **Firmware update**
shows whether the controller has verified an available update. It can
show **Unknown** until a check succeeds, even while the installed version
is known. Install updates from the controller's web page.

Home Assistant remembers existing entities and your choices. After an
upgrade, an old TH4 or malfunction-source entry can therefore remain
visible even if a fresh setup would omit it or keep it disabled.

### Optional Filter sign reset event

If any unit offers **Reset filter sign**, you can enable **Filter sign
reset** under **Events** on the controller. It starts disabled. Each
completed request from this integration reports one result.

- **Confirmed** means the unit replied and a fresh reading showed a clear
  sign. This can happen even if the sign was already clear.
- **Not sent** means the command never reached the bus.
- **Unconfirmed** means confirmation was missing. The reset may have worked.
  Check the **Filter** reading before deciding whether to press again.

A timeout alone produces no event. Cleaning, a reset at a wall remote and
a change to the sign cannot be inferred from this event. The button and
the **Filter** reading work while the event is disabled.

To get a notification, choose the **Event received** automation trigger,
select the controller's **Filter sign reset** entity, then choose **Not
sent** and **Unconfirmed**. The attribute
`trigger.to_state.attributes.unit_name` gives the affected unit's name
at the time of the request. `trigger.to_state.attributes.unit_key` gives
its stable key within that controller. Use queued mode to preserve repeated
results. A reconnection alone produces no event.

## Data updates

The controller sends changes to unit and zone readings through one
connection that stays open. If the connection drops, Home Assistant
reconnects automatically. The entities keep their last state for up to
10 seconds while it does so. If the connection is not back by then, the
entities become unavailable until it is. During setup,
Home Assistant waits for the current connection to finish sending readings
and for the matching controller configuration. A restart can also delay
individual readings until the controller hears from the equipment.

A unit that the controller cannot reach makes its entities unavailable.
Its **Unit unreachable** problem entity stays available and shows the
problem.

Home Assistant reads the controller's health at these times:

- Once each time it sets up the integration: when Home Assistant starts
  and each time the integration is reloaded. This read finds which of
  **Wi-Fi signal**, **Last restart** and **Restart reason** the controller
  reports. It occurs also when all three sensors are disabled. If it
  fails, Home Assistant reads again once a minute until the controller
  answers.
- While at least one of the three sensors is enabled: once a minute while
  connected, and once each time the connection returns.

With all three sensors disabled, Home Assistant reads the controller's
health at no other time.

## Examples and use cases

- Show all zones on a dashboard with the thermostat card.
- Turn all zones off when the last person leaves home.
- Set the bedrooms to a lower temperature at night with a schedule.
- Send a notification when a **Recorded fault** or **Filter** entity turns
  on. The **Recorded fault** entity has the fault code as the attribute
  `fault_code`.
- Send a notification when the controller restarts: enable **Last
  restart** and use a state trigger on it. **Restart reason** tells you
  why.
- Record **Wi-Fi signal** to find a controller that is too far from the
  access point.

```yaml
automation:
  - alias: "Heat pump fault"
    triggers:
      - trigger: state
        entity_id: binary_sensor.living_room_unit_1_recorded_fault
        to: "on"
    actions:
      - action: notify.notify
        data:
          message: >
            Living room unit 1 recorded fault
            {{ state_attr('binary_sensor.living_room_unit_1_recorded_fault', 'fault_code') }}
```

## Known limitations

- The integration does not install firmware updates. Use the controller's
  web page.
- The integration does not change the controller's settings, zones or
  names. Use the controller's web page.
- If you use both integrations, each zone can appear twice. To keep
  MQTT for other consumers, open **Settings → Integrations → MQTT broker**
  on a controller that offers **Home Assistant discovery** and clear that
  option. This removes its MQTT entities from Home Assistant and can lose
  custom names. To keep those entries, disable them in Home Assistant
  instead.
- Home Assistant sends one command at a time to a controller.
- A service reading has the name that the controller gives it, in English.
  The controller does not send the display precision or the words that a
  reading can show, so Home Assistant shows such a reading as plain text.

## Troubleshooting

### The controller is not discovered

- Make sure that Home Assistant and the controller are on the same network
  and that your network lets mDNS (multicast DNS) through.
- Add the controller by hand with its IP address. The controller's web page
  and your router show the IP address.

### "The password is not correct"

Enter the password of the controller's web page. After too many wrong
passwords, the controller stops all sign-ins for a short time. Wait for the
time that Home Assistant shows, then try again.

### "The controller has no room for another token"

Delete a token that you do not use on the controller's web page, then try
again.

### The entities are unavailable

- Make sure that the controller is on and on the network.
- If the controller has a new IP address, Home Assistant usually finds it
  by itself. If it does not, select **Reconfigure** on the controller's
  entry and enter the new address.
- Home Assistant changes the address of an entry by itself only when the
  device at the new address uses the same sign-in setting (password or no
  password) as the controller. Otherwise, use **Reconfigure**.
- If a repair says that another device answers at the controller's address,
  Home Assistant stops using that address until it finds the controller
  again. Select **Reconfigure** and enter the controller's current address.
- If Home Assistant asks you to sign in again, the controller does not
  accept Home Assistant's token any more. This occurs when the controller's
  password is changed or the token is deleted. Go to **Settings** >
  **Devices & services**, select **Reconfigure** on the Serin entry, and
  enter the password.

### Diagnostics

On the controller's entry, open the menu and select **Download
diagnostics**. The file does not include the token, the address or the
names of the controller and its zones. Attach the file when you report a
problem.

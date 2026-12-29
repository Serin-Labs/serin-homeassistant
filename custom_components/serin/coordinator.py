"""The coordinator: one controller's stream, kept attached by aioserin, turned
into Home Assistant updates.

The stream pushes every change, and nothing it carries is polled. Each stream
message wakes only the entities of the unit, zone or controller it is about.
The controller's health is not on the stream; ``health.py`` reads it.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, override

from aioserin import (
    BoundaryMessage,
    CommonDocument,
    CondMessage,
    Device,
    DeviceMessage,
    Event,
    EventType,
    IssueDef,
    LiveState,
    ObsMessage,
    Outcome,
    ReadingKey,
    SerinAuthError,
    SerinClient,
    SerinConnectionError,
    SerinController,
    SerinError,
    SerinIdentityMismatchError,
    SerinVersionError,
    UnitMessage,
    ZoneMessage,
    raise_for_outcome,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)

from .const import DOMAIN, LOGGER, MANUFACTURER, READY_TIMEOUT, STREAM_LOSS_GRACE
from .health import SerinHealthCoordinator
from .polling import DetailedPolling
from .readings import NAMED_KEYS, Described, current_reading, described_entities
from .topology import Topology

type SerinConfigEntry = ConfigEntry[SerinCoordinator]
type ResetListener = Callable[[str, str, Outcome], None]
RESET_OUTCOMES = (Outcome.CONFIRMED, Outcome.NOT_SENT, Outcome.UNCONFIRMED)

#: A listener's subject: the controller, one unit or one zone.
CONTROLLER = "controller"


def unit_subject(addr: int) -> str:
    return f"unit:{addr}"


def zone_subject(zone_id: str) -> str:
    return f"zone:{zone_id}"


def reach_subject(addr: int) -> str:
    """A unit's ``unit`` messages only: its reach, not its readings."""
    return f"reach:{addr}"


def reading_subject(addr: int, key: str) -> str:
    """One described reading of one unit (7.7)."""
    return f"reading:{addr}:{key}"


ISSUE_DEFS = frozenset(d.value for d in IssueDef)

#: The repair issues this integration raises (translations: "issues").
ISSUE_KEYS = ("unsupported_version", "wrong_device")


@dataclass(frozen=True, slots=True)
class SerinData:
    """What the entities read: the static read and the stream's live state."""

    common: CommonDocument
    state: LiveState
    topology: Topology
    power_reports: frozenset[int]

    @property
    def firmware(self) -> Device | DeviceMessage:
        """Common 7.2 supplies both versions until the stream reports them."""
        return self.state.device or self.common.device

    def unit_available(self, addr: int) -> bool:
        """Only present a replacement's observations under its own identity."""
        return self.state.unit_available(addr) and self.state.same_equipment(self.common, addr)


class SerinCoordinator(DataUpdateCoordinator[SerinData]):
    """One controller, pushed by its stream."""

    config_entry: SerinConfigEntry

    def __init__(self, hass: HomeAssistant, entry: SerinConfigEntry, client: SerinClient) -> None:
        super().__init__(hass, LOGGER, config_entry=entry, name=entry.title, update_interval=None)
        if TYPE_CHECKING:
            assert entry.unique_id is not None
        self.device_id: str = entry.unique_id
        self.polling = DetailedPolling(hass, entry)
        self.client = client
        self.controller = SerinController(client, expected_id=self.device_id)
        #: The controller's health (contract 6.1), read apart from the stream.
        self.health = SerinHealthCoordinator(hass, entry, self)
        #: The device registry id of the controller device; units link to it.
        self.controller_device: str | None = None
        self._subject_listeners: dict[str, list[CALLBACK_TYPE]] = {}
        self._entity_adders: list[CALLBACK_TYPE] = []
        self._reset_listener: ResetListener | None = None
        self._seen_readings: set[tuple[int, str]] = set()
        self.described: dict[tuple[int, str], Described] = {}
        self._awaiting_support: dict[tuple[int, str], Described] = {}
        #: Described readings (7.7) whose entity the platforms have made:
        #: ``(platform, addr, key)``.
        self._described_made: set[tuple[Platform, int, str]] = set()
        self._ready = False
        self.controller_issues_current = False
        self._remove_listener: CALLBACK_TYPE | None = None
        #: Cancels the timer of a lost stream's grace (9.10); ``None`` when
        #: no grace runs.
        self._cancel_grace: CALLBACK_TYPE | None = None
        #: The stream stopped because another device answers at the entry's
        #: address; set up again when discovery finds the controller.
        self.other_device = False

    # ----- setup and shutdown ------------------------------------------------

    @override
    async def _async_setup(self) -> None:
        """One static read first, so an unreachable controller, a refused
        token and an unsupported version each fail fast and clearly; then the
        stream, until its replay and static read are in."""
        try:
            await self.client.get_common(expected_id=self.device_id)
        except SerinAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from err
        except SerinVersionError as err:
            self._raise_issue("unsupported_version")
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="unsupported_version"
            ) from err
        except SerinIdentityMismatchError as err:
            # Another device answers at this address. Setup stops here, so the
            # token is not sent there again; discovery or Reconfigure brings
            # the controller's new address (4.4).
            self._raise_issue("wrong_device")
            raise ConfigEntryError(
                translation_domain=DOMAIN, translation_key="wrong_device"
            ) from err
        except SerinConnectionError as err:
            raise UpdateFailedUnreachable(
                translation_domain=DOMAIN, translation_key="cannot_connect"
            ) from err
        except SerinError as err:
            raise UpdateFailed(translation_domain=DOMAIN, translation_key="cannot_connect") from err
        for key in ISSUE_KEYS:
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(key))

        self._remove_listener = self.controller.add_listener(self._on_event)
        await self.controller.start()
        try:
            await self.controller.wait_ready(timeout=READY_TIMEOUT)
        except SerinAuthError as err:
            await self.async_stop()
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from err
        except SerinIdentityMismatchError as err:
            await self.async_stop()
            self._raise_issue("wrong_device")
            raise ConfigEntryError(
                translation_domain=DOMAIN, translation_key="wrong_device"
            ) from err
        except (TimeoutError, SerinError) as err:
            await self.async_stop()
            raise UpdateFailed(translation_domain=DOMAIN, translation_key="stream_failed") from err
        self.data = self._snapshot()
        self.controller_issues_current = True
        self._ready = True

    @override
    async def _async_update_data(self) -> SerinData:
        """The current data. The stream pushes every change, so this is only
        asked at setup and by a manual update request. Inside a lost
        stream's grace it is the data last held (9.10)."""
        if not (self.controller.available or self.stream_held) or self.controller.common is None:
            raise UpdateFailedUnreachable(translation_domain=DOMAIN, translation_key="stream_down")
        return self._snapshot()

    def _snapshot(self) -> SerinData:
        common = self.controller.common
        if TYPE_CHECKING:
            assert common is not None
        power_reports = frozenset(
            addr
            for addr, unit in common.units.items()
            if any(
                r.key == ReadingKey.OPERATION_ON and r.role == "power_report" for r in unit.readings
            )
        )
        return SerinData(
            common, self.controller.state, Topology.build(self.device_id, common), power_reports
        )

    async def async_stop(self) -> None:
        """Close the stream and stop attaching again."""
        self._ready = False
        # Nothing fires after the entry is unloaded.
        self._end_grace()
        if self._remove_listener is not None:
            self._remove_listener()
            self._remove_listener = None
        await self.controller.stop()

    @override
    async def async_shutdown(self) -> None:
        await super().async_shutdown()
        await self.async_stop()

    # ----- listeners -----------------------------------------------------------

    @callback
    def async_add_reset_listener(self, listener: ResetListener) -> CALLBACK_TYPE:
        """Connect the controller's single opt-in reset event while enabled."""
        self._reset_listener = listener

        @callback
        def remove() -> None:
            self._reset_listener = None

        return remove

    async def async_filter_reset(self, addr: int) -> None:
        """Publish one result of this button press, then preserve its error (10.8)."""
        listener = self._reset_listener
        topology = self.data.topology
        key = topology.unit_keys[addr]
        device = dr.async_get(self.hass).async_get_device_by_identifier(
            (DOMAIN, topology.units[addr]), self.config_entry.entry_id
        )
        name = (device.name_by_user or device.name) if device else None
        # The client resolves a single result across POST, stream and readback.
        # A second stream delivery or another client's outcome cannot trigger it.
        result = await self.controller.filter_reset(addr, check=False)
        if (
            listener is not None
            and listener is self._reset_listener
            and result.outcome in RESET_OUTCOMES
        ):
            listener(key, name or key, result.outcome)
        raise_for_outcome(result)

    @callback
    def async_add_subject_listener(self, subject: str, update: CALLBACK_TYPE) -> CALLBACK_TYPE:
        """Call ``update`` on each stream message about ``subject``."""
        listeners = self._subject_listeners.setdefault(subject, [])
        listeners.append(update)

        @callback
        def remove() -> None:
            listeners.remove(update)

        return remove

    @callback
    def async_add_entity_adder(self, adder: CALLBACK_TYPE) -> CALLBACK_TYPE:
        """Call ``adder`` whenever new entities may be due: a new static read,
        a new replay, or a reading a unit had not sent before."""
        self._entity_adders.append(adder)

        @callback
        def remove() -> None:
            self._entity_adders.remove(adder)

        return remove

    @callback
    def claim_described(self, wanted: Described) -> bool:
        """``True`` once for each described reading whose entity a platform
        is to make; again after its entity was removed, or enabled by
        :meth:`async_sync_described`."""
        tag = (wanted.platform, wanted.addr, wanted.key)
        if tag in self._described_made:
            return False
        self._described_made.add(tag)
        return True

    @callback
    def async_sync_described(self) -> None:
        """Bring the entity registry in line with the described readings of
        the static read (7.7, rule 5):

        - remove the entity of a key that left a unit's list (rule 4), or of
          a unit whose readings the controller no longer describes;
        - enable an entity that this integration disabled (``disabled_by``
          integration, because the key was not polled when first seen) once
          its key is polled and meets the controller's presentation policy.
          An entity the person enabled or disabled is not
          changed. Only the optional DetailedPolling policy can disable
          selected readings when ``polled`` becomes false. While
          the entry's system option disables new entities, Home Assistant
          also marks them disabled by the integration; then none is enabled,
          as the two cannot be told apart.

        Home Assistant reloads the entry about 30 s after an entity is
        enabled, as it does when a person enables one; the platforms make the
        enabled entity at once, so it does not wait for that reload.
        """
        registry = er.async_get(self.hass)
        wanted = described_entities(self.data)
        # Defer a new conditional field until scheduled and proven. Existing
        # entries must still load after polling stops or observations expire.
        deferred = {
            key
            for key, item in wanted.items()
            if item.reading.presentation == "conditional"
            and not (item.reading.polled and item.supported(self.data))
        }
        self._awaiting_support = {
            key: wanted[key] for key in deferred if wanted[key].reading.polled
        }
        promoted: set[str] = set()
        may_enable = not self.config_entry.pref_disable_new_entities
        prefixes = {
            f"{self.device_id}_{unit_key}_": addr
            for addr, unit_key in self.data.topology.unit_keys.items()
        }
        for entry in er.async_entries_for_config_entry(registry, self.config_entry.entry_id):
            if entry.domain not in (Platform.SENSOR, Platform.BINARY_SENSOR):
                continue
            found = _described_key(entry.unique_id, prefixes)
            if found is None:
                continue
            addr, key = found
            tag = (Platform(entry.domain), addr, key)
            item = wanted.get((addr, key))
            if item is None or item.platform != entry.domain:
                LOGGER.debug("Removing %s: the controller no longer lists it", entry.entity_id)
                registry.async_remove(entry.entity_id)
                self._described_made.discard(tag)
                continue
            # Active entities refresh their original name on their next state write.
            # Disabled entries have no entity to do that. Keep owner names untouched.
            if entry.disabled_by and entry.original_name != item.reading.description.name:
                registry.async_update_entity(
                    entry.entity_id, original_name=item.reading.description.name
                )
            qualified = found not in deferred
            deferred.discard(found)
            if not may_enable or entry.disabled_by is not er.RegistryEntryDisabler.INTEGRATION:
                self._awaiting_support.pop(found, None)
            if (
                may_enable
                and qualified
                and item.reading.polled
                and item.reading.presentation != "service_only"
                and entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
            ):
                LOGGER.debug("Enabling %s: the controller now reads it", entry.entity_id)
                self.polling.async_set_enabled(entry.entity_id, True)
                promoted.add(entry.unique_id)
                self._described_made.discard(tag)
        self.described = {key: item for key, item in wanted.items() if key not in deferred}
        self.polling.async_sync(self.data.topology, self.described, promoted)
        # Forget a key no longer listed, so it gets its entity again when it
        # comes back.
        self._described_made &= {(item.platform, addr, key) for (addr, key), item in wanted.items()}

    @callback
    def _notify(self, subject: str) -> None:
        for update in list(self._subject_listeners.get(subject, ())):
            update()

    @callback
    def _add_entities(self) -> None:
        for adder in list(self._entity_adders):
            adder()

    # ----- the stream ----------------------------------------------------------

    @callback
    def _on_event(self, event: Event) -> None:
        """Called by aioserin in the stream's reader; never blocks."""
        if not self._ready:
            return
        match event.type:
            case EventType.SYNCED:
                self._track_readings()
                self.data = self._snapshot()
                if self._end_grace():
                    # Attached again inside the grace: the entities never
                    # turned unavailable and nothing is logged. The health
                    # is still read now; a restart shows only there (6.1).
                    self.health.async_stream_changed(True)
                self._set_available(True, None)
                # The client reads Common after every replay. A restart can
                # reuse crev, so even an equal number cannot authorize new
                # diagnostics until that read rebuilds the waiting list (7.6).
                self._awaiting_support.clear()
                self.controller_issues_current = False
                self.async_update_listeners()
                self._add_entities()
            case EventType.COMMON:
                self._on_common()
            case EventType.MESSAGE:
                if event.message is not None:
                    self._on_message(event.message)
            case EventType.DISCONNECTED:
                self._start_grace(event.error)
            case EventType.STOPPED:
                self._on_stopped(event.error)
            case _:
                pass

    @callback
    def _on_common(self) -> None:
        new = self._snapshot()
        if (
            new.topology != self.data.topology
            or new.power_reports != self.data.power_reports
            or new.common.controller_issue_defs != self.data.common.controller_issue_defs
        ):
            # Entity setup binds each device and its translated descriptions.
            # Changing the role also changes the binary sensor's device class.
            # A new issue declaration needs a complete replay (11.1).
            LOGGER.debug("Devices of %s changed; reloading", self.name)
            self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
            return
        self.data = new
        self.controller_issues_current = True
        self._update_registry()
        self.async_sync_described()
        self.async_update_listeners()
        self._add_entities()

    @callback
    def _on_message(self, message: object) -> None:
        if (
            isinstance(message, (BoundaryMessage, UnitMessage, ZoneMessage))
            and message.crev != self.data.common.crev
        ):
            # A live observation can race the static read of a changed schedule.
            # Keep updating existing entities while admission waits for Common.
            self._awaiting_support.clear()
        match message:
            case ObsMessage(unit=addr, key=key) if message.known:
                self._notify(unit_subject(addr))
                for zone_id in self._zones_showing(addr):
                    self._notify(zone_subject(zone_id))
                if (addr, key) not in self._seen_readings:
                    self._seen_readings.add((addr, key))
                    self._add_entities()
            case ObsMessage(unit=addr, key=key) if key in self.data.common.readings:
                waiting = self._awaiting_support.get((addr, key))
                if waiting and waiting.supported(self.data):
                    self.async_sync_described()
                    self._add_entities()
                # A described reading wakes only its own entity (7.7).
                self._notify(reading_subject(addr, key))
            case UnitMessage(addr=addr):
                # A good observation can reach the client just before the unit recovers.
                if message.reachable and any(
                    item.addr == addr and item.supported(self.data)
                    for item in self._awaiting_support.values()
                ):
                    self.async_sync_described()
                    self._add_entities()
                self._notify(unit_subject(addr))
                self._notify(reach_subject(addr))
                for zone in self.data.common.zones.values():
                    if addr in zone.member_addrs:
                        self._notify(zone_subject(zone.id))
            case ZoneMessage(id=zone_id):
                self._notify(zone_subject(zone_id))
            case CondMessage(def_=definition, subject=subject) if definition in ISSUE_DEFS:
                if subject == 0:
                    self._notify(CONTROLLER)
                elif unit := self.data.common.unit_for_subject(subject, message.subject_kind):
                    self._notify(unit_subject(unit.addr))
            case DeviceMessage():
                self._update_registry()
                self._notify(CONTROLLER)
            case _:
                pass

    def _zones_showing(self, addr: int) -> list[str]:
        """The zones whose readings come from this unit now (8.2)."""
        state = self.data.state
        found = []
        for zone_id, zone in state.zones.items():
            if zone.shown == addr or (zone.shown == 0 and zone.lead == addr):
                found.append(zone_id)
        return found

    def _track_readings(self) -> None:
        self._seen_readings = {
            (addr, key)
            for addr, readings in self.controller.state.readings.items()
            for key in readings
        }

    @property
    def stream_held(self) -> bool:
        """The stream is lost and its grace runs: the entities show the state
        last held (9.10)."""
        return self._cancel_grace is not None

    @callback
    def _start_grace(self, error: BaseException | None) -> None:
        """The stream ended and the library attaches again. The entities keep
        their state for ``STREAM_LOSS_GRACE``; without a ``replay_end`` in
        that time they turn unavailable (9.10). The time counts from the
        first loss: an attach that fails inside it does not start it again."""
        if self._cancel_grace is not None or not self.last_update_success:
            return

        @callback
        def expired(_now: datetime) -> None:
            self._cancel_grace = None
            if self._set_available(False, error):
                self.async_update_listeners()

        self._cancel_grace = async_call_later(self.hass, STREAM_LOSS_GRACE, expired)

    @callback
    def _end_grace(self) -> bool:
        """Cancel the grace's timer. ``True`` when a grace ran."""
        if self._cancel_grace is None:
            return False
        self._cancel_grace()
        self._cancel_grace = None
        return True

    @callback
    def _set_available(self, available: bool, error: BaseException | None) -> bool:
        """Log once when the stream is lost for longer than its grace, or
        stopped, and once when it is back. ``True`` when the availability
        changed."""
        if available == self.last_update_success:
            return False
        self.last_update_success = available
        self.health.async_stream_changed(available)
        if available:
            LOGGER.info("The connection to %s is back", self.name)
        else:
            LOGGER.info("The connection to %s is lost: %s", self.name, error)
        return True

    @callback
    def _on_stopped(self, error: BaseException | None) -> None:
        """The library stops only when asked or when reconnecting cannot help."""
        if error is None or not self._ready:
            return
        # No grace: a stopped stream does not attach again by itself.
        self._end_grace()
        if self._set_available(False, error):
            self.async_update_listeners()
        if isinstance(error, SerinAuthError):
            self.config_entry.async_start_reauth(self.hass)
            return
        if isinstance(error, SerinIdentityMismatchError):
            # Another device answers at this address. The stream stays
            # stopped and the entities unavailable, so the token is not sent
            # there again; discovery or Reconfigure brings the controller's
            # new address and sets the entry up again.
            LOGGER.warning(
                "Another device answers at the address of %s; it stays unavailable "
                "until the controller's address is found",
                self.name,
            )
            self.other_device = True
            self._raise_issue("wrong_device")
            return
        # A version below the minimum: set up again, which raises the repair
        # issue.
        self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)

    # ----- the device registry -------------------------------------------------

    @callback
    def async_register_controller(self) -> None:
        """Register the controller device before the units that link to it."""
        common = self.data.common
        registry = dr.async_get(self.hass)
        device = registry.async_get_or_create(
            config_entry_id=self.config_entry.entry_id,
            identifiers={(DOMAIN, self.device_id)},
            manufacturer=MANUFACTURER,
            model=common.device.model,
            name=common.name,
            sw_version=common.device.fw_version,
            configuration_url=str(self.client.base_url.with_path("/")),
        )
        self.controller_device = device.id

    @callback
    def _update_registry(self) -> None:
        """Carry new names and a new firmware version into the device
        registry, which entities fill only when they are first added."""
        if TYPE_CHECKING:
            assert self.controller_device is not None
        common = self.data.common
        registry = dr.async_get(self.hass)
        registry.async_update_device(
            self.controller_device, name=common.name, sw_version=self.data.firmware.fw_version
        )
        for identifier in self.data.topology.identifiers:
            if identifier == self.data.topology.controller:
                continue
            # The owner's name, or the translated one while the zone or unit
            # has none (an unnamed zone's name is the empty string).
            registry.async_get_or_create_from_info(
                config_entry_id=self.config_entry.entry_id,
                device_info=self.device_info(identifier),
            )

    def device_info(self, identifier: str) -> DeviceInfo:
        """A device by its identifier (topology): the controller, a zone, or a
        unit."""
        topology = self.data.topology
        common = self.data.common
        if identifier == topology.controller:
            return DeviceInfo(identifiers={(DOMAIN, identifier)})
        info: dict[str, Any] = {
            "identifiers": {(DOMAIN, identifier)},
            "via_device_id": self.controller_device,
        }
        zone_id = next((z for z, i in topology.zones.items() if i == identifier), None)
        if zone_id is not None:
            zone = common.zones[zone_id]
            if len(zone.members) == 1 and (unit := common.unit(zone.lead)) is not None:
                info["model"] = unit.model
            info.update(_name(zone.name, "zone", {"zone": zone_number(zone.id)}))
            return DeviceInfo(**info)
        addr = next(a for a, i in topology.units.items() if i == identifier)
        unit = common.units[addr]
        info["model"] = unit.model
        home = common.zone(unit.zone_id) if unit.zone_id is not None else None
        if unit.is_outdoor:
            info.update(_name(unit.name or "", "outdoor_unit", {"addr": str(addr)}))
        elif home is not None and home.name:
            info.update(_name("", "zone_unit", {"zone": home.name, "addr": str(addr)}))
        elif home is not None:
            placeholders = {"zone": zone_number(home.id), "addr": str(addr)}
            info.update(_name("", "zone_unit_unnamed", placeholders))
        else:
            info.update(_name("", "indoor_unit", {"addr": str(addr)}))
        return DeviceInfo(**info)

    @callback
    def async_remove_stale_devices(self) -> None:
        """Remove devices the controller no longer has (stale devices)."""
        wanted = {(DOMAIN, identifier) for identifier in self.data.topology.identifiers}
        registry = dr.async_get(self.hass)
        for device in dr.async_entries_for_config_entry(registry, self.config_entry.entry_id):
            if not device.identifiers & wanted:
                LOGGER.debug("Removing stale device %s", device.name)
                registry.async_update_device(
                    device.id, remove_config_entry_id=self.config_entry.entry_id
                )

    # ----- repair issues -------------------------------------------------------

    def _issue_id(self, key: str) -> str:
        return f"{key}_{self.config_entry.entry_id}"

    def _raise_issue(self, key: str) -> None:
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._issue_id(key),
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=key,
            translation_placeholders={"name": self.config_entry.title},
        )

    # ----- waiting for the stream ----------------------------------------------

    async def async_wait_zone_mode(self, zone_id: str, mode: str, timeout: float) -> None:
        """Wait until the zone's mode reading shows ``mode``, at most ``timeout``."""
        changed = asyncio.Event()
        remove = self.async_add_subject_listener(zone_subject(zone_id), changed.set)
        try:
            async with asyncio.timeout(timeout):
                while True:
                    state = self.controller.state
                    reading = current_reading(state.zone_reading(zone_id, "mode"))
                    if (
                        self.controller.available
                        and reading is not None
                        and self.data.unit_available(reading.unit)
                        and (
                            reading.word == mode
                            or (mode == "auto" and reading.word in ("auto_heat", "auto_cool"))
                        )
                    ):
                        return
                    await changed.wait()
                    changed.clear()
        finally:
            remove()


def _described_key(unique_id: str, prefixes: dict[str, int]) -> tuple[int, str] | None:
    """The unit and key of a described reading's unique ID
    (``<device_id>_<unit key>_<key>``); ``None`` for any other entity."""
    for prefix, addr in prefixes.items():
        if unique_id.startswith(prefix):
            key = unique_id[len(prefix) :]
            return None if key in NAMED_KEYS else (addr, key)
    return None


def zone_number(zone_id: str) -> str:
    """``z4`` to ``4``, for a zone the owner has not named."""
    return zone_id[1:] if zone_id[:1] == "z" and zone_id[1:].isdigit() else zone_id


def _name(name: str, key: str, placeholders: dict[str, str]) -> dict[str, Any]:
    """A device's name: the owner's, or a translated one."""
    if name:
        return {"name": name}
    return {"translation_key": key, "translation_placeholders": placeholders}

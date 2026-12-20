"""Which devices a controller's static read makes, and which device each unit's
and zone's entities belong to.

The owner's rulings: the controller is a device; an outdoor unit is a device;
a zone with one unit is one device; a zone with several units is a device and
each of its units another; a one-unit controller is one device.
"""

from dataclasses import dataclass

from aioserin import CommonDocument, Unit


def unit_key(unit: Unit) -> str:
    """A unit's stable key: its equipment identity, or its bus address while it
    has none (contract 7.3)."""
    if unit.equipment_id:
        return f"u{unit.equipment_id}"
    return f"a{unit.addr}"


@dataclass(frozen=True, slots=True)
class Topology:
    """Device identifiers (without the domain) of one controller."""

    controller: str
    #: A one-unit controller: every entity is on the controller device.
    single: bool
    #: Zone id to the identifier of the device that holds its climate entity.
    zones: dict[str, str]
    #: Unit address to the identifier of the device that holds its entities.
    units: dict[int, str]
    #: Unit address to the unit's stable key, for unique IDs.
    unit_keys: dict[int, str]

    @property
    def identifiers(self) -> set[str]:
        """Every device identifier this controller makes."""
        return {self.controller, *self.zones.values(), *self.units.values()}

    @classmethod
    def build(cls, device_id: str, common: CommonDocument) -> Topology:
        """The devices of one static read. A unit whose class is not known yet
        makes no device and no entity (contract S8)."""
        units = {addr: unit for addr, unit in common.units.items() if unit.is_classified}
        keys = {addr: unit_key(unit) for addr, unit in units.items()}
        single = len(units) == 1 and len(common.zones) == 1
        if single:
            zone_id = next(iter(common.zones))
            return cls(
                controller=device_id,
                single=True,
                zones={zone_id: device_id},
                units=dict.fromkeys(units, device_id),
                unit_keys=keys,
            )
        zones = {zone_id: f"{device_id}_{zone_id}" for zone_id in common.zones}
        unit_devices: dict[int, str] = {}
        for addr, unit in units.items():
            zone = common.zone(unit.zone_id) if unit.zone_id is not None else None
            if unit.is_indoor and zone is not None and zone.member_addrs == (addr,):
                unit_devices[addr] = zones[zone.id]
            else:
                unit_devices[addr] = f"{device_id}_{keys[addr]}"
        return cls(
            controller=device_id,
            single=False,
            zones=zones,
            units=unit_devices,
            unit_keys=keys,
        )

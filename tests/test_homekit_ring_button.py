"""The ring as a programmable button for Home automations: optional, off by default.

Turning it on or off must not renumber the other services: the Home app keys
rooms, names and automations on the IIDs, and the gate would have to be set up
again in the Home app.
"""
import types
from importlib.metadata import version

import pytest

from custom_components.vimar_intercom import const
from custom_components.vimar_intercom import homekit_accessory as hk

loader = pytest.importorskip("pyhap.loader")


def build(**kwargs):
    driver = types.SimpleNamespace(loader=loader.get_loader(), safe_mode=False)
    return hk.VimarDoorbell(driver, "Citofono", hass=None, hub=types.SimpleNamespace(),
                            stream_address="127.0.0.1", serial="x", **kwargs)


def iids(acc):
    out = {}
    for s in acc.services:
        out[(s.display_name, None)] = acc.iid_manager.get_iid(s)
        for c in s.characteristics:
            out[(s.display_name, c.display_name)] = acc.iid_manager.get_iid(c)
    return out


def names(acc):
    return [s.display_name for s in acc.services]


def test_the_button_is_off_by_default():
    assert const.DEFAULT_HOMEKIT_RING_BUTTON is False
    assert "StatelessProgrammableSwitch" not in names(build())
    assert "Doorbell" in names(build())


def test_the_button_is_there_when_turned_on():
    assert "StatelessProgrammableSwitch" in names(build(ring_button=True))


def test_turning_it_on_or_off_keeps_every_other_iid():
    on, off = iids(build(ring_button=True)), iids(build(ring_button=False))
    assert off, "the accessory has services"
    assert all(on[key] == iid for key, iid in off.items())
    assert ("LockMechanism", "LockTargetState") in off


def test_a_ring_without_the_button_still_rings_the_doorbell():
    acc = build()
    acc._hub = types.SimpleNamespace(in_call=True)
    acc._smooth = False
    pressed = []
    acc._char_ring = types.SimpleNamespace(set_value=pressed.append)
    acc.ring()
    assert pressed == [0]


def test_a_ring_presses_the_button_when_it_is_on():
    acc = build(ring_button=True)
    acc._hub = types.SimpleNamespace(in_call=True)
    acc._smooth = False
    pressed = []
    acc._char_ring = types.SimpleNamespace(set_value=lambda v: None)
    acc._char_ring_switch = types.SimpleNamespace(set_value=pressed.append)
    acc.ring()
    assert pressed == [0]


# The IIDs the accessory had with HAP-python 5.0, before 5.2 put an Active
# characteristic in every stream management service. Paired Home apps keyed
# rooms, names and automations on them: they must not move, the gate least of
# all.
_STREAM = ("SupportedVideoStreamConfiguration", "SupportedAudioStreamConfiguration",
           "SupportedRTPConfiguration", "SelectedRTPStreamConfiguration",
           "StreamingStatus", "SetupEndpoints")
PAIRED_IIDS = [
    ("AccessoryInformation", None, 1), ("AccessoryInformation", "Identify", 2),
    ("AccessoryInformation", "Manufacturer", 3), ("AccessoryInformation", "Model", 4),
    ("AccessoryInformation", "Name", 5), ("AccessoryInformation", "SerialNumber", 6),
    ("AccessoryInformation", "FirmwareRevision", 7),
    ("Microphone", None, 8), ("Microphone", "Volume", 9), ("Microphone", "Mute", 10),
    *[item for first in (11, 18, 25) for item in (
        ("CameraRTPStreamManagement", None, first),
        *[("CameraRTPStreamManagement", c, first + 1 + i) for i, c in enumerate(_STREAM)])],
    ("Doorbell", None, 32), ("Doorbell", "ProgrammableSwitchEvent", 33),
    ("Speaker", None, 36), ("Speaker", "Mute", 37), ("Speaker", "Volume", 38),
    ("LockMechanism", None, 39), ("LockMechanism", "LockCurrentState", 40),
    ("LockMechanism", "LockTargetState", 41), ("LockMechanism", "Name", 42),
]


PYHAP_52 = tuple(int(x) for x in version("HAP-python").split(".")[:2]) >= (5, 2)


def iid_list(acc, *, new_in_52=False):
    """(service, characteristic, IID) in order; the characteristics pyhap 5.2
    added to the stream services are left out, or are the only ones listed."""
    out = []
    for s in acc.services:
        if not new_in_52:
            out.append((s.display_name, None, acc.iid_manager.get_iid(s)))
        for c in s.characteristics:
            added = s.display_name == "CameraRTPStreamManagement" and c.display_name == "Active"
            if added == new_in_52:
                out.append((s.display_name, c.display_name, acc.iid_manager.get_iid(c)))
    return out


def test_the_iids_of_paired_home_apps_stay_with_any_pyhap():
    """On HAP-python 5.2 every IID from the doorbell on moved by three, the
    gate's included."""
    assert iid_list(build()) == PAIRED_IIDS
    with_button = iid_list(build(ring_button=True))
    assert [x for x in with_button if x[0] != "StatelessProgrammableSwitch"] == PAIRED_IIDS
    assert ("StatelessProgrammableSwitch", None, 34) in with_button


def test_pyhap_52s_stream_characteristics_take_iids_of_their_own():
    """Whatever pyhap adds to the stream services goes after all of ours and
    stays put: one IID each, never one already in use."""
    acc = build(ring_button=True)
    added = [iid for _s, _c, iid in iid_list(acc, new_in_52=True)]
    # With 5.0 there is nothing to check; with 5.2 there must be one per stream.
    assert len(added) == (3 if PYHAP_52 else 0)
    ours = [iid for _s, _c, iid in iid_list(acc)]
    assert len(set(added)) == len(added)
    assert not set(added) & set(ours)
    assert all(iid > max(ours) for iid in added)
    assert added == [iid for _s, _c, iid in iid_list(build(), new_in_52=True)]

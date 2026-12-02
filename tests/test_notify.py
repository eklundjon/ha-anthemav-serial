"""Tests for the front-panel message (notify) entities."""
from __future__ import annotations

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.anthemav_serial.notify import message_lines
from tests.conftest import MOCK_ID


def _eid(hass, zone: int) -> str:
    reg = er.async_get(hass)
    return next(
        e.entity_id for e in reg.entities.values() if e.unique_id == f"{MOCK_ID}_zone{zone}_message"
    )


async def _send(hass, entity_id, message, title=None):
    data = {"entity_id": entity_id, "message": message}
    if title is not None:
        data["title"] = title
    await hass.services.async_call("notify", "send_message", data, blocking=True)


async def test_message_entities_for_main_and_zone2_only(hass, setup_integration):
    reg = er.async_get(hass)
    uids = {e.unique_id for e in reg.entities.values() if e.domain == "notify"}
    assert uids == {f"{MOCK_ID}_zone1_message", f"{MOCK_ID}_zone2_message"}


async def test_message_follows_zone_power(hass, setup_integration):
    """The unit answers "Main Off" instead of showing a message."""
    _, mock_client = setup_integration
    eid = _eid(hass, 1)
    assert hass.states.get(eid).state == "unavailable"
    mock_client._on_message("P1P1")
    await hass.async_block_till_done()
    assert hass.states.get(eid).state != "unavailable"
    mock_client._on_message("Main Off")
    await hass.async_block_till_done()
    assert hass.states.get(eid).state == "unavailable"


@pytest.mark.parametrize(
    ("message", "title", "sent"),
    [
        ("Hello from HA", None, "P1z1Hello from HA"),
        ("Front door", "Doorbell", "P1z1Doorbell;P1z2Front door"),
        ("Line one\nLine two\nLine three", None, "P1z1Line one;P1z2Line two"),
        ("0123456789ABCDEFGHIJKLMN", None, "P1z10123456789ABCDEFGHIJ"),
    ],
)
async def test_send_message(hass, setup_integration, message, title, sent):
    _, mock_client = setup_integration
    mock_client._on_message("P1P1")
    await hass.async_block_till_done()
    mock_client.send.reset_mock()

    await _send(hass, _eid(hass, 1), message, title)

    mock_client.send.assert_called_once_with(sent)


async def test_zone2_message(hass, setup_integration):
    _, mock_client = setup_integration
    mock_client._on_message("P2P1")
    await hass.async_block_till_done()
    mock_client.send.reset_mock()
    await _send(hass, _eid(hass, 2), "Dinner")
    mock_client.send.assert_called_once_with("P2z1Dinner")


async def test_empty_message_is_refused(hass, setup_integration):
    _, mock_client = setup_integration
    mock_client._on_message("P1P1")
    await hass.async_block_till_done()
    mock_client.send.reset_mock()
    with pytest.raises(ServiceValidationError) as err:
        await _send(hass, _eid(hass, 1), "   ")
    assert str(err.value) == "The message is empty: give it some printable text"
    mock_client.send.assert_not_called()


def test_message_lines_keep_the_wire_safe():
    # ";" would end the command early; non-ASCII isn't on the LCD.
    assert message_lines("a;b", None) == ["a,b"]
    assert message_lines("Café", None) == ["Caf?"]
    assert message_lines("x" * 30, "  ") == ["x" * 20]

"""Entity behaviour fixed in 0.5.1 (review_report.md, 2026-11-30)."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import async_get_platforms
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.anthemav_serial.const import DOMAIN, VOLUME_MAX, ZONE23_VOLUME_MIN
from tests.conftest import ENTRY_DATA, MOCK_ID, MOCK_MODEL


def _eid(hass, unique_id: str) -> str:
    reg = er.async_get(hass)
    return next(e.entity_id for e in reg.entities.values() if e.unique_id == unique_id)


def _sent(mock_client) -> list[str]:
    return [c.args[0] for c in mock_client.send.call_args_list if c.args]


async def test_no_entity_polls(hass, setup_integration):
    """local_push: Home Assistant must not rewrite these on a 30 s timer."""
    entities = [
        e for p in async_get_platforms(hass, DOMAIN) for e in p.entities.values()
    ]
    assert entities
    assert [e.entity_id for e in entities if e.should_poll] == []


async def test_every_translation_key_has_a_name(hass, config_entry, mock_client):
    """A key missing from en.json leaves the entity with no name at all."""
    import json
    from pathlib import Path

    import custom_components.anthemav_serial as integration

    entry = MockConfigEntry(
        domain=DOMAIN, title=MOCK_MODEL, data={**ENTRY_DATA, "id": "t"},
        options={"trigger_control": True}, unique_id="t", version=2,
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client),
        patch("custom_components.anthemav_serial.media_player.asyncio.sleep", AsyncMock()),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    names = json.loads(
        (Path(integration.__file__).parent / "translations" / "en.json").read_text()
    )["entity"]
    entities = [e for p in async_get_platforms(hass, DOMAIN) for e in p.entities.values()]
    keyed = [(e.platform.domain, e.translation_key) for e in entities if e.translation_key]
    assert keyed
    assert [k for k in keyed if k[1] not in names.get(k[0], {})] == []


@pytest.mark.parametrize(
    ("unique_id", "friendly_name"),
    [
        (f"{MOCK_ID}_hp_mute", f"{MOCK_MODEL} Headphone Mute"),
        (f"{MOCK_ID}_zone1_level_front", f"{MOCK_MODEL} Main Front level"),
        (f"{MOCK_ID}_zone2_bass", f"{MOCK_MODEL} Zone 2 Bass"),
        (f"{MOCK_ID}_tuner_mode", f"{MOCK_MODEL} Tuner Mode"),
        (f"{MOCK_ID}_fp_brightness", f"{MOCK_MODEL} Front panel brightness"),
    ],
)
async def test_entity_names_come_from_translations(
    hass, setup_integration, unique_id, friendly_name
):
    state = hass.states.get(_eid(hass, unique_id))
    assert state.attributes["friendly_name"] == friendly_name


@pytest.mark.parametrize(
    ("unique_id", "reply"),
    [
        (f"{MOCK_ID}_zone1_bass", "P1BM+2.0"),  # Main bass trim (number)
        (f"{MOCK_ID}_zone1_tone", "P1TE1"),  # tone defeat (switch)
        (f"{MOCK_ID}_rec_source", "P4S1"),  # record output (select)
        # Not zone-tracked, but queryable: these wait for the reply too.
        (f"{MOCK_ID}_hp_volume", "HV-35.0"),  # (number)
        (f"{MOCK_ID}_hp_mute", "HM0"),  # (switch)
        (f"{MOCK_ID}_tuner_mode", "TH0"),  # (select)
    ],
)
async def test_zone_tracked_entities_wait_for_the_reply_after_reconnect(
    hass, setup_integration, unique_id, reply
):
    """On reconnect these stay unavailable until the device answers, instead of
    showing the stale value and then flipping back on zone-off text."""
    _, mock_client = setup_integration
    eid = _eid(hass, unique_id)
    mock_client._on_message("P1P1")
    mock_client._on_message(reply)
    await hass.async_block_till_done()
    assert hass.states.get(eid).state != "unavailable"

    mock_client._on_connection_lost()
    await hass.async_block_till_done()
    assert hass.states.get(eid).state == "unavailable"

    mock_client._on_connection_restored()
    await hass.async_block_till_done()
    assert hass.states.get(eid).state == "unavailable"  # no flap to the old value

    mock_client._on_message(reply)
    await hass.async_block_till_done()
    assert hass.states.get(eid).state != "unavailable"


async def test_other_entities_come_back_on_reconnect(hass, setup_integration):
    """Entities the device can't be asked about are available as soon as the
    connection is."""
    _, mock_client = setup_integration
    eid = _eid(hass, f"{MOCK_ID}_fp_brightness")
    mock_client._on_connection_lost()
    await hass.async_block_till_done()
    mock_client._on_connection_restored()
    await hass.async_block_till_done()
    assert hass.states.get(eid).state != "unavailable"


async def test_zone2_can_follow_main(hass, setup_integration):
    _, mock_client = setup_integration
    zone2 = _eid(hass, f"{MOCK_ID}_zone2")
    main = _eid(hass, f"{MOCK_ID}_zone1")
    mock_client._on_message("P2P1")
    mock_client._on_message("P2SMV-20.0M1")  # combined status while following Main
    await hass.async_block_till_done()

    state = hass.states.get(zone2)
    assert state.attributes["source"] == "Main"
    assert state.attributes["is_volume_muted"] is True
    assert state.attributes["source_list"][0] == "Main"
    assert "Main" not in hass.states.get(main).attributes.get("source_list", [])

    mock_client.send.reset_mock()
    await hass.services.async_call(
        "media_player", "select_source", {"entity_id": zone2, "source": "Main"}, blocking=True
    )
    # The device doesn't echo P2SM (unlike other sources), so ask for the source.
    assert _sent(mock_client) == ["P2SM", "P2S?"]

    mock_client.send.reset_mock()
    await hass.services.async_call(
        "media_player", "select_source", {"entity_id": zone2, "source": "CD"}, blocking=True
    )
    assert _sent(mock_client) == ["P2S0"]


async def test_tuner_asks_for_the_current_station(hass, setup_integration):
    _, mock_client = setup_integration
    assert "TT?" in _sent(mock_client)


async def test_tuner_stops_counting_a_zone_that_follows_main(hass, setup_integration):
    _, mock_client = setup_integration
    tuner = _eid(hass, f"{MOCK_ID}_tuner")
    mock_client._on_message("P2S4")  # Zone 2 on the tuner
    await hass.async_block_till_done()
    assert hass.states.get(tuner).state == "on"
    mock_client._on_message("P2SM")
    await hass.async_block_till_done()
    assert hass.states.get(tuner).state != "on"


async def test_zone23_volume_floor_raises_a_saved_lower_limit(hass, mock_client):
    """0.5.0 offered -95.5 dB for every zone; Zones 2/3 stop at -62.5."""
    entry = MockConfigEntry(
        domain=DOMAIN, title=MOCK_MODEL, data=ENTRY_DATA,
        options={"zone2_vol_min": -95.5, "zone2_vol_max": VOLUME_MAX},
        unique_id=MOCK_ID, version=2,
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client),
        patch("custom_components.anthemav_serial.media_player.asyncio.sleep", AsyncMock()),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    mock_client._on_message("P2P1")
    mock_client._on_message(f"P2V{ZONE23_VOLUME_MIN:+.2f}")
    await hass.async_block_till_done()
    assert hass.states.get(_eid(hass, f"{MOCK_ID}_zone2")).attributes["volume_level"] == 0.0

    # The options form shows the raised floor, so it doesn't reject the saved value.
    result = await hass.config_entries.options.async_init(entry.entry_id)
    defaults = {str(k): k.default() for k in result["data_schema"].schema if hasattr(k, "default")}
    assert defaults["zone2_vol_min"] == ZONE23_VOLUME_MIN
    assert defaults["zone1_vol_min"] == -95.5


async def test_extra_attr_burst_stops_quietly_when_the_connection_drops(
    hass, setup_integration, caplog
):
    """A send failing mid-burst ends it without an unretrieved task exception."""
    caplog.set_level("DEBUG", logger="custom_components.anthemav_serial")
    _, mock_client = setup_integration

    async def send(command):
        if ";" in command and command.startswith("P1") and "?" in command and "P1P?" not in command:
            raise OSError("gone")

    mock_client.send = AsyncMock(side_effect=send)
    mock_client._on_message("P1P1")  # starts the extra-attr burst
    await hass.async_block_till_done()
    assert "Zone 1: extra-attr query stopped: gone" in caplog.text
    assert "Task exception was never retrieved" not in caplog.text


async def test_trigger_reapply_goes_through_the_paced_queue(hass, mock_client):
    entry = MockConfigEntry(
        domain=DOMAIN, title=MOCK_MODEL, data=ENTRY_DATA,
        options={"trigger_control": True}, unique_id=MOCK_ID, version=2,
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client),
        patch("custom_components.anthemav_serial.media_player.asyncio.sleep", AsyncMock()),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": _eid(hass, f"{MOCK_ID}_trigger1")}, blocking=True
    )
    mock_client.request_query.reset_mock()
    mock_client._on_message("P1P1")
    await hass.async_block_till_done()
    assert any(c.args[0].startswith("StE2;t1T1") for c in mock_client.request_query.call_args_list)

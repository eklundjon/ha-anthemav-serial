"""Tests for the Anthem select platform."""
from __future__ import annotations

from homeassistant.helpers import entity_registry as er

from tests.conftest import MOCK_ID


def _eid(hass, unique_id: str) -> str:
    reg = er.async_get(hass)
    e = next((x for x in reg.entities.values() if x.unique_id == unique_id), None)
    assert e is not None, f"no entity with unique_id {unique_id!r}"
    return e.entity_id


async def _select(hass, eid: str, option: str) -> None:
    await hass.services.async_call(
        "select", "select_option", {"entity_id": eid, "option": option}, blocking=True
    )


async def test_select_entities_created(hass, setup_integration):
    reg = er.async_get(hass)
    uids = {e.unique_id for e in reg.entities.values() if e.domain == "select"}
    assert f"{MOCK_ID}_tuner_mode" in uids
    assert f"{MOCK_ID}_rec_source" in uids
    assert f"{MOCK_ID}_fp_brightness" in uids
    # Sleep timer is a remote command now, not a select.
    assert f"{MOCK_ID}_zone1_sleep" not in uids


# ── Tuner mode ───────────────────────────────────────────────────────────────────

async def test_tuner_mode_queries_on_add(hass, setup_integration):
    _, mock_client = setup_integration
    sent = [c.args[0] for c in mock_client.send.call_args_list if c.args]
    # Once each from this select and the tuner media player: a count, because
    # "in sent" stays true if either one stops asking.
    assert sent.count("TH?") == 2


async def test_tuner_mode_reflects_push(hass, setup_integration):
    on_message = setup_integration[1]._on_message
    on_message("TH2")
    await hass.async_block_till_done()
    assert hass.states.get(_eid(hass, f"{MOCK_ID}_tuner_mode")).state == "Mono"


async def test_tuner_mode_select_sends_command(hass, setup_integration):
    _, mock_client = setup_integration
    eid = _eid(hass, f"{MOCK_ID}_tuner_mode")
    assert hass.states.get(eid).state == "unavailable"  # until TH? is answered
    mock_client._on_message("TH0")
    await hass.async_block_till_done()
    assert hass.states.get(eid).state == "Stereo"
    mock_client.send.reset_mock()
    await _select(hass, eid, "Hi-blend")
    mock_client.send.assert_called_once_with("TH1")
    assert hass.states.get(eid).state == "Hi-blend"


# ── Record output source ─────────────────────────────────────────────────────────

async def test_record_source_queries_on_add(hass, setup_integration):
    _, mock_client = setup_integration
    sent = [c.args[0] for c in mock_client.send.call_args_list if c.args]
    assert "P4S?" in sent


async def test_record_source_set_to_a_hidden_input_is_unknown(hass, mock_client):
    """The reply is real, the input just isn't a choice: available, no option."""
    from unittest.mock import patch

    from homeassistant.helpers import entity_registry as er

    from custom_components.anthemav_serial.const import DOMAIN
    from tests.conftest import ENTRY_DATA, MOCK_MODEL
    from tests.ha_compat import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN, title=MOCK_MODEL, data=ENTRY_DATA,
        options={"hidden_sources": ["3"]}, unique_id=MOCK_ID, version=2,
    )
    entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "select", DOMAIN, f"{MOCK_ID}_rec_source", config_entry=entry, disabled_by=None
    )
    with (
        patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    eid = _eid(hass, f"{MOCK_ID}_rec_source")
    mock_client._on_message("P4S3")  # Tape, hidden
    await hass.async_block_till_done()
    assert hass.states.get(eid).state == "unknown"
    mock_client._on_message("P4S0")
    await hass.async_block_till_done()
    assert hass.states.get(eid).state == "CD"


async def test_record_source_main_option(hass, setup_integration):
    _, mock_client = setup_integration
    mock_client._on_message("P4S1")  # device reports -> entity becomes available
    await hass.async_block_till_done()
    mock_client.send.reset_mock()
    await _select(hass, _eid(hass, f"{MOCK_ID}_rec_source"), "Main")
    mock_client.send.assert_called_once_with("P4SM")


async def test_record_source_input_option(hass, setup_integration):
    _, mock_client = setup_integration
    mock_client._on_message("P4S1")  # device reports -> entity becomes available
    await hass.async_block_till_done()
    mock_client.send.reset_mock()
    await _select(hass, _eid(hass, f"{MOCK_ID}_rec_source"), "CD")  # source 0
    mock_client.send.assert_called_once_with("P4S0")


async def test_record_source_reflects_push(hass, setup_integration):
    on_message = setup_integration[1]._on_message
    on_message("P4S5")  # DVD1
    await hass.async_block_till_done()
    assert hass.states.get(_eid(hass, f"{MOCK_ID}_rec_source")).state == "DVD1"


async def test_record_source_unavailable_when_main_off(hass, setup_integration):
    """P4S? answers "Main Off" while main is off, so the select is unavailable."""
    on_message = setup_integration[1]._on_message
    on_message("P4S0")  # CD -> available first
    await hass.async_block_till_done()
    assert hass.states.get(_eid(hass, f"{MOCK_ID}_rec_source")).state == "CD"

    on_message("Main Off")  # main powers off
    await hass.async_block_till_done()
    assert hass.states.get(_eid(hass, f"{MOCK_ID}_rec_source")).state == "unavailable"


async def test_record_source_options_follow_renames_and_hidden(
    hass, config_entry, mock_client, _enable_default_disabled
):
    """The record output lists Main plus the inputs as renamed, minus hidden ones."""
    from unittest.mock import patch

    hass.config_entries.async_update_entry(
        config_entry, options={"source_0": "PS2", "hidden_sources": ["3"]}
    )
    with (
        patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    options = hass.states.get(_eid(hass, f"{MOCK_ID}_rec_source")).attributes["options"]
    assert options[0] == "Main"
    assert "PS2" in options
    assert "CD" not in options
    assert "Tape" not in options  # source 3, hidden

    mock_client._on_message("P4S1")  # device reports -> entity becomes available
    await hass.async_block_till_done()
    mock_client.send.reset_mock()
    await _select(hass, _eid(hass, f"{MOCK_ID}_rec_source"), "PS2")
    mock_client.send.assert_called_once_with("P4S0")


async def test_record_source_requeries_on_power_on(hass, setup_integration):
    _, mock_client = setup_integration
    mock_client._on_message("Main Off")
    await hass.async_block_till_done()
    mock_client.send.reset_mock()

    mock_client._on_message("P1P1")  # main powers on -> re-query record source
    await hass.async_block_till_done()
    assert "P4S?" in [c.args[0] for c in mock_client.send.call_args_list if c.args]


# ── Front panel brightness (write-only, RestoreEntity) ───────────────────────────

async def test_brightness_select_sends_command(hass, setup_integration):
    _, mock_client = setup_integration
    mock_client.send.reset_mock()
    await _select(hass, _eid(hass, f"{MOCK_ID}_fp_brightness"), "High")
    mock_client.send.assert_called_once_with("FP3")


async def test_brightness_restores_last_state(hass, config_entry, mock_client):
    """The write-only brightness comes up at its last value, not unknown."""
    from unittest.mock import patch

    from homeassistant.core import State

    from tests.ha_compat import mock_restore_cache

    mock_restore_cache(hass, [State("select.avm_50v_front_panel_brightness", "Medium")])
    with (
        patch("custom_components.anthemav_serial.AnthemClient", return_value=mock_client),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    assert hass.states.get("select.avm_50v_front_panel_brightness").state == "Medium"


# ── Compression (Main) ───────────────────────────────────────────────────────────

def _compression_id(hass) -> str:
    return _eid(hass, f"{MOCK_ID}_zone1_compression")


async def test_compression_queries_on_add_and_waits_for_the_reply(hass, setup_integration):
    _, mock_client = setup_integration
    sent = [c.args[0] for c in mock_client.send.call_args_list if c.args]
    assert "P1C?" in sent
    assert hass.states.get(_compression_id(hass)).state == "unavailable"

    mock_client._on_message("P1C2")
    await hass.async_block_till_done()
    assert hass.states.get(_compression_id(hass)).state == "Night"


async def test_compression_follows_main_power(hass, setup_integration):
    """P1C? answers "Main Off" while Main is off, so the select is unavailable
    then, and asks again when Main comes on."""
    _, mock_client = setup_integration
    mock_client._on_message("P1C0")
    mock_client._on_message("Main Off")
    await hass.async_block_till_done()
    assert hass.states.get(_compression_id(hass)).state == "unavailable"

    mock_client.send.reset_mock()
    mock_client._on_message("P1P1")
    await hass.async_block_till_done()
    sent = [c.args[0] for c in mock_client.send.call_args_list if c.args]
    assert "P1C?" in sent


async def test_compression_set_waits_for_the_echo(hass, setup_integration):
    from unittest.mock import AsyncMock

    _, mock_client = setup_integration
    mock_client._on_message("P1C0")
    await hass.async_block_till_done()
    mock_client.query_one = AsyncMock(return_value="P1C1")

    await _select(hass, _compression_id(hass), "Reduced")

    assert mock_client.query_one.await_args.args[0] == "P1C1"
    match = mock_client.query_one.await_args.kwargs["match"]
    assert match("P1C1") and match("Parameter Out-of-range")
    assert not match("P1C0")  # a heartbeat of the old value isn't the answer


async def test_compression_refused_outside_dolby_digital(hass, setup_integration):
    """The device refuses P1C unless Main is decoding Dolby Digital."""
    from unittest.mock import AsyncMock

    import pytest
    from homeassistant.exceptions import ServiceValidationError

    _, mock_client = setup_integration
    mock_client._on_message("P1C0")
    await hass.async_block_till_done()
    mock_client.query_one = AsyncMock(return_value="Parameter Out-of-range")

    with pytest.raises(ServiceValidationError) as err:
        await _select(hass, _compression_id(hass), "Night")
    assert str(err.value) == (
        "Compression can only be changed while Main is playing Dolby Digital"
    )
    assert hass.states.get(_compression_id(hass)).state == "Normal"


async def test_compression_set_with_the_connection_down(hass, setup_integration):
    from unittest.mock import AsyncMock

    import pytest
    from homeassistant.exceptions import HomeAssistantError

    _, mock_client = setup_integration
    mock_client._on_message("P1C0")
    await hass.async_block_till_done()
    mock_client.query_one = AsyncMock(side_effect=OSError("gone"))

    with pytest.raises(HomeAssistantError, match="Couldn't reach the Anthem"):
        await _select(hass, _compression_id(hass), "Night")

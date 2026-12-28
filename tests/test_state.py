"""Abschnitts-Leuchten und Presets folgen dem, was der Strip wirklich zeigt."""

from __future__ import annotations

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switchbot_segments.groups import LightsConfig

from .conftest import LILA, ORANGE, FakeStrip

RED = (255, 0, 0)
BLUE = (0, 0, 255)
BLACK = (0, 0, 0)
PATTERN = [LILA] * 14 + [ORANGE] * 46
EFFECT = 7


@pytest.fixture
async def lights(
    hass: HomeAssistant, strip_entry: MockConfigEntry, fake_strip: FakeStrip
) -> list[str]:
    """Zwei Leuchten (0-13, 14-59) und das Preset "Abend" mit dem Ausgangsstand."""
    rt = strip_entry.runtime_data
    fake_strip.update()
    await rt.controller.async_read()
    await rt.async_save_preset("Abend")
    await rt.async_set_lights(
        LightsConfig.from_dict(
            {
                "mode": "manual",
                "groups": [
                    {"id": "l", "name": "Links", "start": 0, "end": 13},
                    {"id": "r", "name": "Rechts", "start": 14, "end": 59},
                ],
            }
        )
    )
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    ids = {
        e.original_name: e.entity_id
        for e in er.async_entries_for_config_entry(registry, strip_entry.entry_id)
        if e.domain == "light"
    }
    fake_strip.frames.clear()
    return [ids["Links"], ids["Rechts"]]


def _states(hass: HomeAssistant, ids: list[str]) -> list[str]:
    return [hass.states.get(i).state for i in ids]


def _preset(hass: HomeAssistant) -> tuple[str, str]:
    [state] = hass.states.async_all("select")
    return state.entity_id, state.state


async def _light(hass: HomeAssistant, action: str, entity_id: str, **data) -> None:
    await hass.services.async_call(
        "light", action, {"entity_id": entity_id, **data}, blocking=True
    )
    await hass.async_block_till_done()


async def _select(hass: HomeAssistant, option: str) -> None:
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": _preset(hass)[0], "option": option},
        blocking=True,
    )
    await hass.async_block_till_done()


async def test_core_off_and_on_again(
    hass: HomeAssistant, lights: list[str], fake_strip: FakeStrip
) -> None:
    assert _states(hass, lights) == ["on", "on"]
    assert _preset(hass)[1] == "Abend"
    fake_strip.core_set(is_on=False)
    await hass.async_block_till_done()
    assert _states(hass, lights) == ["off", "off"]
    assert _preset(hass)[1] == "unknown"
    fake_strip.core_set(is_on=True)
    await hass.async_block_till_done()
    assert _states(hass, lights) == ["on", "on"]
    assert _preset(hass)[1] == "Abend"
    assert fake_strip.frames == []


async def test_single_colour_shows_and_preset_comes_back(
    hass: HomeAssistant, lights: list[str], fake_strip: FakeStrip
) -> None:
    fake_strip.core_set(mode=2, rgb=RED)
    await hass.async_block_till_done()
    assert hass.states.get(lights[0]).attributes["rgb_color"] == RED
    assert _preset(hass)[1] == "unknown"

    await _select(hass, "Abend")
    assert len(fake_strip.writes) == 1
    assert fake_strip.mode == 1
    assert fake_strip.colors == PATTERN
    assert _preset(hass)[1] == "Abend"


async def test_preset_after_effect_sends_everything(
    hass: HomeAssistant, lights: list[str], fake_strip: FakeStrip
) -> None:
    fake_strip.core_set(mode=EFFECT)
    fake_strip.colors = [BLUE] * 60  # Effekt hat den Segmentspeicher ueberschrieben
    await hass.async_block_till_done()
    assert _states(hass, lights) == ["on", "on"]
    assert hass.states.get(lights[0]).attributes["rgb_color"] is None
    assert _preset(hass)[1] == "unknown"

    await _select(hass, "Abend")
    assert fake_strip.colors == PATTERN
    assert _preset(hass)[1] == "Abend"


async def test_preset_turns_strip_on(
    hass: HomeAssistant, lights: list[str], fake_strip: FakeStrip
) -> None:
    fake_strip.core_set(is_on=False)
    await _select(hass, "Abend")
    assert fake_strip.frames[0] == "on"
    assert fake_strip.is_on
    assert _preset(hass)[1] == "Abend"


async def test_section_on_from_off_lights_only_that_section(
    hass: HomeAssistant, lights: list[str], fake_strip: FakeStrip
) -> None:
    fake_strip.core_set(is_on=False)
    await _light(hass, "turn_on", lights[0])
    assert fake_strip.colors == [LILA] * 14 + [BLACK] * 46
    assert _states(hass, lights) == ["on", "off"]
    # Das Muster der anderen Leuchte ist nicht verloren.
    await _light(hass, "turn_on", lights[1])
    assert fake_strip.colors == PATTERN


async def test_section_off_keeps_strip_off(
    hass: HomeAssistant, lights: list[str], fake_strip: FakeStrip
) -> None:
    fake_strip.core_set(is_on=False)
    await _light(hass, "turn_off", lights[0])
    assert fake_strip.frames == []
    assert not fake_strip.is_on


async def test_section_change_in_single_colour_mode_keeps_the_rest(
    hass: HomeAssistant, lights: list[str], fake_strip: FakeStrip
) -> None:
    fake_strip.core_set(mode=2, rgb=RED)
    await _light(hass, "turn_on", lights[0], rgb_color=BLUE)
    assert fake_strip.colors == [BLUE] * 14 + [RED] * 46


async def test_stale_advert_does_not_undo_own_command(
    hass: HomeAssistant,
    lights: list[str],
    fake_strip: FakeStrip,
    strip_entry: MockConfigEntry,
) -> None:
    core = hass.config_entries.async_entries("switchbot")[0]
    advertised = core.runtime_data.async_add_listener.call_args.args[0]
    fake_strip.core_set(mode=2, rgb=RED)
    advertised()
    await _select(hass, "Abend")
    advertised()  # gleiches Advert noch einmal
    assert strip_entry.runtime_data.controller.shows_segments
    # Neues Advert: aus, ganz ohne Status-Abfrage
    fake_strip.parsed_data = {
        "isOn": False,
        "color_mode": 1,
        "sequence_number": fake_strip.sequence + 1,
    }
    advertised()
    await hass.async_block_till_done()
    assert _states(hass, lights) == ["off", "off"]


async def test_core_reload_resubscribes(
    hass: HomeAssistant, lights: list[str], fake_strip: FakeStrip
) -> None:
    core = hass.config_entries.async_entries("switchbot")[0]
    core.mock_state(hass, ConfigEntryState.NOT_LOADED)
    assert fake_strip.callbacks == []
    new = FakeStrip()
    core.runtime_data.device = new
    core.mock_state(hass, ConfigEntryState.LOADED)
    new.core_set(is_on=False)
    await hass.async_block_till_done()
    assert _states(hass, lights) == ["off", "off"]


async def test_turn_on_failure_is_reported(
    hass: HomeAssistant, lights: list[str], fake_strip: FakeStrip, monkeypatch
) -> None:
    async def fail() -> bool:
        raise RuntimeError("keine Verbindung")

    fake_strip.core_set(is_on=False)
    monkeypatch.setattr(fake_strip, "turn_on", fail)
    with pytest.raises(HomeAssistantError):
        await _select(hass, "Abend")
    assert fake_strip.writes == []

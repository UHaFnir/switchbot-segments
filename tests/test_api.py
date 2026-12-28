"""Tests fuer die oeffentliche API (docs/API.md)."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockUser
from pytest_homeassistant_custom_component.typing import WebSocketGenerator

from .conftest import FakeStrip

BLUE = ["0000ff"] * 60


@pytest.fixture
def core_light(hass: HomeAssistant, strip_entry: MockConfigEntry) -> str:
    core = hass.config_entries.async_entries("switchbot")[0]
    return (
        er.async_get(hass)
        .async_get_or_create("light", "switchbot", "aabb", config_entry=core)
        .entity_id
    )


async def _subscribe(client) -> dict:
    await client.send_json_auto_id({"type": "switchbot_segments/subscribe"})
    assert (await client.receive_json())["success"]
    return (await client.receive_json())["event"]


async def test_subscribe_without_admin_follows_changes(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    hass_read_only_access_token: str,
    strip_entry: MockConfigEntry,
    fake_strip: FakeStrip,
    core_light: str,
) -> None:
    client = await hass_ws_client(hass, hass_read_only_access_token)
    state = await _subscribe(client)
    assert state["api_version"] == 1
    [strip] = state["strips"]
    assert strip["entry_id"] == strip_entry.entry_id
    assert strip["entities"]["light"] == core_light
    assert strip["entities"]["preset"].startswith("select.")
    assert strip["colors"] is None

    await strip_entry.runtime_data.controller.async_read()
    [strip] = (await client.receive_json())["event"]["strips"]
    assert (strip["is_on"], strip["mode"]) == (True, "segments")
    assert strip["shown_colors"] == strip["colors"]

    fake_strip.core_set(mode=2, rgb=(255, 0, 0))
    [strip] = (await client.receive_json())["event"]["strips"]
    assert strip["mode"] == "color"
    assert strip["shown_colors"] == ["ff0000"] * 60
    assert strip["colors"][0] == "c857ff"

    # Neuladen der Integration beendet das Abo nicht.
    await hass.config_entries.async_reload(strip_entry.entry_id)
    await hass.async_block_till_done()
    seen = []
    while not seen or not seen[-1]:
        seen.append((await client.receive_json())["event"]["strips"])
    assert [] in seen


async def test_control_needs_permission_not_admin(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    hass_admin_user: MockUser,
    hass_read_only_access_token: str,
    hass_access_token: str,
    strip_entry: MockConfigEntry,
    fake_strip: FakeStrip,
    core_light: str,
) -> None:
    command = {
        "type": "switchbot_segments/apply_colors",
        "entry_id": strip_entry.entry_id,
        "colors": BLUE,
    }
    reader = await hass_ws_client(hass, hass_read_only_access_token)
    await reader.send_json_auto_id(command)
    assert (await reader.receive_json())["error"]["code"] == "unauthorized"
    assert fake_strip.writes == []

    # Normales Haushaltsmitglied: kein Admin, darf aber schalten.
    user_group = await hass.auth.async_get_group("system-users")
    hass_admin_user.groups = [user_group]
    member = await hass_ws_client(hass, hass_access_token)
    await member.send_json_auto_id(command)
    assert (await member.receive_json())["success"]
    assert fake_strip.colors == [(0, 0, 255)] * 60

    await member.send_json_auto_id(
        {
            "type": "switchbot_segments/delete_preset",
            "entry_id": strip_entry.entry_id,
            "name": "x",
        }
    )
    assert (await member.receive_json())["error"]["code"] == "unauthorized"

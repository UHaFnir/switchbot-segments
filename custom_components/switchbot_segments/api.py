"""Oeffentliche WebSocket-API fuer eigene Oberflaechen (docs/API.md).

Ein Abo liefert den ganzen Zustand aller Strips, sofort und bei jeder Aenderung.
Gesteuert wird mit den Befehlen aus websocket.py, die `require_control` tragen, sie
gehen auch ohne Admin-Rechte. Ein/Aus und Helligkeit bleiben bei der Core-Leuchte.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from typing import Any

import voluptuous as vol
from homeassistant.auth.models import User
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.components import websocket_api
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from . import protocol as p
from .const import (
    CONF_SWITCHBOT_ENTRY_ID,
    DOMAIN,
    signal_colors_updated,
    signal_groups_updated,
    signal_presets_updated,
)
from .runtime import SegmentsRuntime, loaded_runtimes

# Wird nur erhoeht, wenn sich etwas Bestehendes aendert -- neue Felder zaehlen nicht.
API_VERSION = 1

MODES = {p.MODE_SEGMENTED: "segments", p.MODE_RGB: "color"}


def _core_light(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    """Entity-ID der Leuchte aus der Core-Integration."""
    return next(
        (
            reg.entity_id
            for reg in er.async_entries_for_config_entry(
                er.async_get(hass), entry.data[CONF_SWITCHBOT_ENTRY_ID]
            )
            if reg.domain == "light"
        ),
        None,
    )


def _allowed(hass: HomeAssistant, user: User, entry: ConfigEntry, policy: str) -> bool:
    """Wer die Core-Leuchte lesen bzw. schalten darf, darf es auch mit den Segmenten."""
    if user.is_admin:
        return True
    light = _core_light(hass, entry)
    return light is not None and user.permissions.check_entity(light, policy)


def require_control(func: Callable[..., None]) -> Callable[..., None]:
    """WebSocket-Befehl mit `entry_id` nur, wenn der Nutzer den Strip schalten darf."""

    @wraps(func)
    def with_control(
        hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
    ) -> None:
        entry = hass.config_entries.async_get_entry(msg["entry_id"])
        if (
            entry is not None
            and entry.domain == DOMAIN
            and not _allowed(hass, connection.user, entry, POLICY_CONTROL)
        ):
            raise Unauthorized
        func(hass, connection, msg)

    return with_control


def _hex(colors: list[p.RGB] | None) -> list[str] | None:
    return None if colors is None else [p.rgb_to_hex(c) for c in colors]


def strip_state(
    hass: HomeAssistant, entry: ConfigEntry, rt: SegmentsRuntime
) -> dict[str, Any]:
    """Zustand eines Strips fuer eigene Oberflaechen."""
    ctrl = rt.controller
    registry = er.async_get(hass)
    layout = rt.layout()
    return {
        "entry_id": entry.entry_id,
        "title": entry.title,
        "is_on": ctrl.is_on,
        "mode": None if ctrl.mode is None else MODES.get(ctrl.mode, "effect"),
        "segment_count": rt.segment_count(),
        "colors": _hex(ctrl.colors),
        "shown_colors": _hex(ctrl.shown_colors),
        "layout": layout.as_dict(),
        "layout_saved": rt.store.layout is not None,
        "presets": rt.store.presets,
        "active_preset": rt.active_preset(),
        "busy": rt.preview_sessions > 0,
        "entities": {
            "light": _core_light(hass, entry),
            "preset": registry.async_get_entity_id(
                "select", DOMAIN, f"{entry.entry_id}_preset"
            ),
        },
        "sections": [
            {
                "entity_id": registry.async_get_entity_id(
                    "light", DOMAIN, f"{entry.entry_id}_light_{group.key}"
                ),
                "name": group.name or None,
                "start": group.start,
                "end": group.end,
            }
            for group in rt.light_groups()
        ],
    }


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/subscribe"})
@callback
def ws_subscribe(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Zustand aller Strips abonnieren; ueberlebt das Neuladen der Integration."""
    unsubs: list[CALLBACK_TYPE] = []
    last: dict[str, Any] | None = None

    @callback
    def _send() -> None:
        nonlocal last
        state = {
            "api_version": API_VERSION,
            "strips": [
                strip_state(hass, entry, rt)
                for entry, rt in loaded_runtimes(hass)
                if _allowed(hass, connection.user, entry, POLICY_READ)
            ],
        }
        if state == last:
            return
        # Presets werden im Speicher veraendert -- fuer den Vergleich kopieren.
        last = {
            **state,
            "strips": [{**s, "presets": dict(s["presets"])} for s in state["strips"]],
        }
        connection.send_message(websocket_api.event_message(msg["id"], last))

    @callback
    def _unbind() -> None:
        while unsubs:
            unsubs.pop()()

    @callback
    def _bind() -> None:
        _unbind()
        for entry in hass.config_entries.async_entries(DOMAIN):
            for signal in (
                signal_colors_updated(entry.entry_id),
                signal_presets_updated(entry.entry_id),
                signal_groups_updated(entry.entry_id),
            ):
                unsubs.append(async_dispatcher_connect(hass, signal, _send))

    @callback
    def _entry_changed(change: ConfigEntryChange, entry: ConfigEntry) -> None:
        if entry.domain == DOMAIN:
            _bind()
            _send()

    unsub_entries = async_dispatcher_connect(
        hass, SIGNAL_CONFIG_ENTRY_CHANGED, _entry_changed
    )

    @callback
    def _stop() -> None:
        unsub_entries()
        _unbind()

    _bind()
    connection.subscriptions[msg["id"]] = _stop
    connection.send_result(msg["id"])
    _send()

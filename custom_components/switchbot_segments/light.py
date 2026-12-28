"""Segment-Gruppen als eigene Leuchten (Modus Automatik oder Manuell im Panel).

Jede Leuchte faerbt nur ihre Segmente; An/Aus und Helligkeit des ganzen Strips bleiben
bei der Core-Entity. Ist der Strip aus, sind es auch die Leuchten; einfarbig zeigen sie
die Strip-Farbe. Aus = Segmente schwarz, das Muster wird gemerkt und beim
Einschalten zurueckgeholt. Welche Leuchten es gibt, haengt an Einstellung und Layout --
aendert sich eins davon, werden Leuchten ergaenzt, angepasst oder entfernt.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_RGB_COLOR,
    ColorMode,
    LightEntity,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import groups as g
from .const import (
    CONF_SWITCHBOT_ENTRY_ID,
    DOMAIN,
    signal_colors_updated,
    signal_groups_updated,
)
from .protocol import MODE_SEGMENTED
from .runtime import SegmentsConfigEntry, SegmentsRuntime

_LOGGER = logging.getLogger(__name__)


def _unique_id(entry_id: str, group: g.Group) -> str:
    return f"{entry_id}_light_{group.key}"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SegmentsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Leuchten zur aktuellen Einstellung anlegen und bei Aenderungen nachziehen."""
    rt = entry.runtime_data
    core = hass.config_entries.async_get_entry(entry.data[CONF_SWITCHBOT_ENTRY_ID])
    address = core.data.get("address") if core else None
    entities: dict[str, SegmentGroupLight] = {}
    registry = er.async_get(hass)

    @callback
    def _sync() -> None:
        wanted = {group.key: group for group in rt.light_groups()}
        wanted_ids = {_unique_id(entry.entry_id, gr) for gr in wanted.values()}
        # Weggefallene Leuchten aus der Registry nehmen -- das entfernt auch die Entity.
        for reg in er.async_entries_for_config_entry(registry, entry.entry_id):
            if reg.domain == "light" and reg.unique_id not in wanted_ids:
                registry.async_remove(reg.entity_id)
        for key in [k for k in entities if k not in wanted]:
            del entities[key]
        new: list[SegmentGroupLight] = []
        for key, group in wanted.items():
            if key in entities:
                entities[key].set_group(group)
            else:
                entities[key] = SegmentGroupLight(rt, entry.entry_id, group, address)
                new.append(entities[key])
        if not new:
            return
        async_add_entities(new)
        if rt.controller.colors is None:
            # Zustand braucht den Farbstand -- einmal im Hintergrund lesen.
            entry.async_create_background_task(
                hass, _async_initial_read(rt), f"{DOMAIN}_read_{entry.entry_id}"
            )

    _sync()
    entry.async_on_unload(
        async_dispatcher_connect(hass, signal_groups_updated(entry.entry_id), _sync)
    )


async def _async_initial_read(rt: SegmentsRuntime) -> None:
    if rt.controller.colors is not None:
        return
    try:
        await rt.controller.async_read()
    except Exception as err:  # noqa: BLE001 -- Strip evtl. gerade nicht erreichbar
        _LOGGER.debug("%s: Farbstand nicht gelesen: %s", rt.entry_id, err)


class SegmentGroupLight(LightEntity):
    """Eine Segment-Gruppe als RGB-Leuchte."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_color_mode = ColorMode.RGB
    _attr_supported_color_modes = frozenset({ColorMode.RGB})

    def __init__(
        self,
        rt: SegmentsRuntime,
        entry_id: str,
        group: g.Group,
        address: str | None,
    ) -> None:
        self._rt = rt
        self._group = group
        self._attr_unique_id = _unique_id(entry_id, group)
        if address:
            self._attr_device_info = DeviceInfo(
                connections={(dr.CONNECTION_BLUETOOTH, address)}
            )
        self._apply_name()

    def _apply_name(self) -> None:
        if self._group.name:
            self._attr_name = self._group.name
            self._attr_translation_key = None
            self._attr_translation_placeholders = {}
        else:
            # Standardname "Abschnitt n" aus den Uebersetzungen.
            self._attr_translation_key = "section"
            self._attr_translation_placeholders = {"number": str(self._group.number)}
            if hasattr(self, "_attr_name"):
                del self._attr_name

    @callback
    def set_group(self, group: g.Group) -> None:
        if group == self._group:
            return
        self._group = group
        self._apply_name()
        if self.hass is not None:
            self.async_write_ha_state()

    @property
    def _colors(self) -> list[tuple[int, int, int]] | None:
        colors = self._rt.controller.shown_colors
        if colors is None or self._group.end >= len(colors):
            return None
        return colors[self._group.start : self._group.end + 1]

    @property
    def is_on(self) -> bool | None:
        controller = self._rt.controller
        if controller.is_on is False:
            return False
        colors = self._colors
        if colors is not None:
            return g.peak(colors) > 0
        # Effekt oder noch unbekannte Farbe: der ganze Strip leuchtet.
        if controller.is_on and controller.mode != MODE_SEGMENTED:
            return True
        return None

    @property
    def brightness(self) -> int | None:
        colors = self._colors
        if colors is None:
            return None
        level = g.peak(colors)
        return level or None

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        colors = self._colors
        return None if colors is None else g.dominant_color(colors)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        # 1-basiert wie im Panel.
        return {"segments": f"{self._group.start + 1}-{self._group.end + 1}"}

    async def async_turn_on(self, **kwargs: Any) -> None:
        rgb = kwargs.get(ATTR_RGB_COLOR)
        await self._rt.async_light_turn_on(
            self._group,
            tuple(rgb) if rgb is not None else None,
            kwargs.get(ATTR_BRIGHTNESS),
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._rt.async_light_turn_off(self._group)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_colors_updated(self._rt.entry_id), self._updated
            )
        )

    @callback
    def _updated(self) -> None:
        self.async_write_ha_state()

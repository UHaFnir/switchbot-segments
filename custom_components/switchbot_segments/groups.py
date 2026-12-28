"""Segment-Gruppen als Leuchten: Gruppen bestimmen, Zustand ablesen, Zielfarben rechnen.

Reines Modul ohne Home-Assistant-Import. Eine Gruppe ist ein zusammenhaengender
Segmentbereich. Automatisch entsteht je Abschnitt zwischen den Ecken eine Gruppe --
das Ecksegment gehoert dabei zum *folgenden* Abschnitt, damit sich Gruppen nicht
ueberschneiden. Manuelle Gruppen legt der Nutzer im Panel an.

Helligkeit gibt es am Strip nur fuer den ganzen Strip (Core-Entity). Je Gruppe wird
sie ueber die Farbwerte nachgebildet: das Muster der Gruppe (`base`) wird so skaliert,
dass sein hellster Kanal der Helligkeit entspricht -- Verlaeufe bleiben erhalten.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

from .layout import Layout
from .protocol import RGB, hex_to_rgb

MODE_OFF = "off"
MODE_AUTO = "auto"
MODE_MANUAL = "manual"
MODES = (MODE_OFF, MODE_AUTO, MODE_MANUAL)

BLACK: RGB = (0, 0, 0)
WHITE: RGB = (255, 255, 255)
MAX_NAME = 50


class GroupError(ValueError):
    """Gruppen-Einstellung ist in sich nicht stimmig."""


@dataclass(frozen=True)
class Group:
    """Eine Leuchte: Schluessel (stabil, Teil der unique_id), Name, Segmentbereich."""

    key: str
    start: int
    end: int  # einschliesslich
    name: str | None = None  # None: Standardname "Abschnitt n"
    number: int = 0  # 1-basiert, fuer den Standardnamen automatischer Abschnitte

    @property
    def indices(self) -> range:
        return range(self.start, self.end + 1)


@dataclass(frozen=True)
class ManualGroup:
    id: str
    name: str
    start: int
    end: int


@dataclass(frozen=True)
class LightsConfig:
    mode: str = MODE_OFF
    names: dict[int, str] | None = None  # Namen automatischer Abschnitte (0-basiert)
    manual: tuple[ManualGroup, ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> LightsConfig:
        if not data:
            return cls()
        mode = str(data.get("mode", MODE_OFF))
        if mode not in MODES:
            raise GroupError(f"mode muss eins von {MODES} sein")
        names = {int(k): _clean_name(v) for k, v in (data.get("names") or {}).items()}
        manual = tuple(
            ManualGroup(
                id=str(g.get("id") or uuid.uuid4().hex[:8]),
                name=_clean_name(g.get("name")),
                start=int(g["start"]),
                end=int(g["end"]),
            )
            for g in data.get("groups") or []
        )
        ids = [g.id for g in manual]
        if len(ids) != len(set(ids)):
            raise GroupError("Gruppen-IDs muessen eindeutig sein")
        for group in manual:
            if not group.name:
                raise GroupError("Jede Gruppe braucht einen Namen")
            if not 0 <= group.start <= group.end:
                raise GroupError(f"Bereich von '{group.name}' ist ungueltig")
        return cls(mode, {k: v for k, v in names.items() if v} or None, manual)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "names": {str(k): v for k, v in (self.names or {}).items()},
            "groups": [
                {"id": g.id, "name": g.name, "start": g.start, "end": g.end}
                for g in self.manual
            ],
        }

    def validate_for(self, segment_count: int) -> None:
        for group in self.manual:
            if group.end >= segment_count:
                raise GroupError(
                    f"'{group.name}' reicht bis Segment {group.end + 1}, "
                    f"der Strip hat {segment_count}"
                )


def _clean_name(value: Any) -> str:
    return str(value or "").strip()[:MAX_NAME]


def auto_sections(layout: Layout) -> list[range]:
    """Abschnitte zwischen den Ecken; die Ecke gehoert zum folgenden Abschnitt."""
    bounds = [0, *(c.index for c in layout.corners), layout.segment_count]
    return [range(a, b) for a, b in pairwise(bounds)]


def build_groups(config: LightsConfig, layout: Layout) -> list[Group]:
    """Die Leuchten, die es mit dieser Einstellung geben soll."""
    if config.mode == MODE_AUTO:
        names = config.names or {}
        return [
            Group(f"section_{i}", r.start, r.stop - 1, names.get(i), i + 1)
            for i, r in enumerate(auto_sections(layout))
        ]
    if config.mode == MODE_MANUAL:
        return [
            Group(
                f"group_{g.id}", g.start, min(g.end, layout.segment_count - 1), g.name
            )
            for g in config.manual
            if g.start < layout.segment_count
        ]
    return []


# --- Zustand und Zielfarben -------------------------------------------------


def peak(colors: Sequence[RGB]) -> int:
    """Hellster Kanal eines Musters (0 = alles schwarz)."""
    return max((max(c) for c in colors), default=0)


def scale(pattern: Sequence[RGB], brightness: int) -> list[RGB]:
    """Muster so skalieren, dass sein hellster Kanal `brightness` ist."""
    top = peak(pattern)
    if top == 0:
        return [BLACK] * len(pattern)
    factor = max(0, min(255, brightness)) / top
    return [
        tuple(min(255, round(ch * factor)) for ch in c)  # type: ignore[misc]
        for c in pattern
    ]


def dominant_color(colors: Sequence[RGB]) -> RGB | None:
    """Haeufigste nicht-schwarze Farbe, auf volle Helligkeit gezogen."""
    lit = [c for c in colors if max(c) > 0]
    if not lit:
        return None
    color = Counter(lit).most_common(1)[0][0]
    return scale([color], 255)[0]


def resolve_base(current: Sequence[RGB], base: Sequence[RGB] | None) -> list[RGB]:
    """Muster, von dem aus skaliert wird.

    Passt das gemerkte Muster (auf die jetzige Helligkeit skaliert) zum Strip, wird es
    weiterverwendet -- so verliert ein Verlauf beim Ab- und Aufdimmen keine Genauigkeit.
    Sonst wurde am Strip anders gefaerbt (Panel, Preset): dann gilt der Strip.
    """
    if (
        base is not None
        and len(base) == len(current)
        and scale(base, peak(current)) == list(current)
    ):
        return list(base)
    return list(current)


@dataclass(frozen=True)
class LightTarget:
    """Ergebnis einer Schalt-Aktion: neue Gruppenfarben und das neue gemerkte Muster."""

    colors: list[RGB]
    base: list[RGB]
    brightness: int


def turn_on(
    current: Sequence[RGB],
    memory: dict[str, Any] | None,
    rgb: RGB | None = None,
    brightness: int | None = None,
) -> LightTarget:
    """Zielfarben fuer light.turn_on.

    - Farbe: ganze Gruppe in dieser Farbe (mit angegebener oder bisheriger Helligkeit).
    - Nur Helligkeit: bisheriges Muster skalieren.
    - Nichts: aus -> gemerktes Muster zurueck, an -> unveraendert.
    """
    n = len(current)
    stored_base = _memory_colors(memory, "base", n)
    lit = peak(current) > 0
    if lit:
        pattern = resolve_base(current, stored_base)
        level = peak(current)
    else:
        pattern = stored_base or [WHITE] * n
        level = int((memory or {}).get("brightness") or 255)
    if rgb is not None:
        pattern = [scale([rgb], 255)[0]] * n if max(rgb) else [WHITE] * n
    if brightness is not None:
        level = brightness
    level = max(1, min(255, level))
    if peak(pattern) == 0:
        pattern = [WHITE] * n
    return LightTarget(scale(pattern, level), pattern, level)


def turn_off(
    current: Sequence[RGB], memory: dict[str, Any] | None
) -> LightTarget | None:
    """Zielfarben fuer light.turn_off: schwarz, Muster und Helligkeit merken.

    Schon aus -> None (nichts zu senden, Gedaechtnis bleibt).
    """
    level = peak(current)
    if level == 0:
        return None
    base = resolve_base(current, _memory_colors(memory, "base", len(current)))
    return LightTarget([BLACK] * len(current), base, level)


def _memory_colors(
    memory: dict[str, Any] | None, key: str, length: int
) -> list[RGB] | None:
    values = (memory or {}).get(key)
    if not values or len(values) != length:
        return None
    return [hex_to_rgb(v) for v in values]

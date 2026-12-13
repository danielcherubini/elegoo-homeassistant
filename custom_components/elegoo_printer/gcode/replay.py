"""
Estimate how much of each filament a print used before it stopped.

The slicer writes only the whole print's usage per slot. A print that stops
early (cancelled, failed) used part of it, and how much depends on where it
stopped. The replay follows the G-code's extrusion moves, per tool, and notes
the running totals at each layer change, so the usage up to the layer the
printer reached can be read off afterwards.

What it counts, per tool:

- ``G0``-``G3`` moves with an ``E`` value, relative (``M83``) or absolute
  (``M82``, with ``G92 E`` resets);
- ``M6211 T<n> L<mm>``, Elegoo's filament change: the printer purges ``L`` mm
  of the new filament itself, so the file has no ``E`` moves for it. The
  ``A1`` form loads filament into the path and is not counted.

Moves before the first ``T`` command count for tool 0, as the slicer counts them.

Layers are the ``SET_PRINT_STATS_INFO ... CURRENT_LAYER=<n>`` lines the slicer
writes at each layer change, which the firmware reports back as the current
layer. A file without them falls back to counting ``;LAYER_CHANGE`` comments.

The replay does not match the slicer's totals exactly (the slicer also counts
filament the printer moves on its own, such as the first load), so
``used_fractions`` returns each slot's share of its own replayed total, to be
applied to the slicer's figures.
"""

from __future__ import annotations

import re

_LINE = re.compile(
    rb"^(?:"
    rb"G[0-3][ \t][^;\n]*?E(?P<move>-?[\d.]+)"
    rb"|G92[ \t][^;\n]*?E(?P<reset>-?[\d.]+)"
    rb"|T(?P<tool>\d+)(?![\w])"
    rb"|M8(?P<mode>[23])(?![\w])"
    rb"|M6211(?![\w])(?P<change>[^;\n]*)"
    rb"|SET_PRINT_STATS_INFO[^;\n]*?CURRENT_LAYER=(?P<layer>\d+)"
    rb"|(?P<layer_change>;LAYER_CHANGE)"
    rb")",
    re.MULTILINE,
)
_CHANGE_TOOL = re.compile(rb"(?:^|\s)T(\d+)")
_CHANGE_LENGTH = re.compile(rb"(?:^|\s)L(-?[\d.]+)")
_CHANGE_LOAD = re.compile(rb"(?:^|\s)A1(?:\s|$)")


class ExtrusionReplay:
    """Follow each tool's extrusion through a G-code file, layer by layer."""

    def __init__(self) -> None:
        """Start before the first line of the file."""
        self._partial = b""
        self._tool = 0
        self._absolute = False
        self._last_e = 0.0
        self._totals: dict[int, float] = {}
        # Running totals at the start of each layer, keyed by layer number.
        self._layers: dict[int, dict[int, float]] = {}
        self._layer_changes: list[dict[int, float]] = []

    def feed(self, chunk: bytes) -> None:
        """Replay the next chunk of the file."""
        data = self._partial + chunk
        end = data.rfind(b"\n") + 1
        self._partial = data[end:]
        self._replay(data[:end])

    def finish(self) -> None:
        """Replay what is left after the last line break."""
        if self._partial:
            self._replay(self._partial + b"\n")
            self._partial = b""

    def _replay(self, lines: bytes) -> None:
        totals = self._totals
        for match in _LINE.finditer(lines):
            move = match.group("move")
            if move is not None:
                value = float(move)
                if self._absolute:
                    value, self._last_e = value - self._last_e, value
                totals[self._tool] = totals.get(self._tool, 0.0) + value
            elif match.group("tool") is not None:
                self._tool = int(match.group("tool"))
            elif match.group("reset") is not None:
                self._last_e = float(match.group("reset"))
            elif match.group("mode") is not None:
                self._absolute = match.group("mode") == b"2"
            elif match.group("change") is not None:
                self._replay_filament_change(match.group("change"))
            elif match.group("layer") is not None:
                self._layers.setdefault(int(match.group("layer")), dict(totals))
            else:
                self._layer_changes.append(dict(totals))

    def _replay_filament_change(self, arguments: bytes) -> None:
        tool = _CHANGE_TOOL.search(arguments)
        length = _CHANGE_LENGTH.search(arguments)
        if tool is None or length is None or _CHANGE_LOAD.search(arguments):
            return
        slot = int(tool.group(1))
        self._totals[slot] = self._totals.get(slot, 0.0) + float(length.group(1))

    @property
    def layer_count(self) -> int:
        """How many layers the file has, by its layer markers."""
        return len(self._layer_starts())

    def _layer_starts(self) -> list[dict[int, float]]:
        """Return the running totals at the start of layers 1, 2, 3 and so on."""
        if self._layers:
            return [self._layers[n] for n in sorted(self._layers)]
        return self._layer_changes

    def used_fractions(self, stopped_at_layer: int, slots: int) -> list[float] | None:
        """
        Return each slot's share of its own total used by the stop.

        The printer reports the layer it was printing, not how far into it, so
        that layer counts as half printed. Layer 0 is the preparation before
        the first layer (the purge line), likewise counted as half done.

        Returns None when the file has no layer markers to replay against.

        Arguments:
            stopped_at_layer: The last layer the printer reported for the print.
            slots: How many slots to return a share for.

        """
        starts = self._layer_starts()
        if not starts:
            return None
        # bounds[n] is the running total at the start of layer n; bounds[0] is
        # the start of the file and the last entry the end of the print.
        bounds = [{}, *starts, self._totals]
        last_layer = len(bounds) - 2
        if stopped_at_layer >= last_layer:
            return [1.0] * slots
        layer = max(stopped_at_layer, 0)
        before, after = bounds[layer], bounds[layer + 1]
        fractions = []
        for slot in range(slots):
            total = self._totals.get(slot, 0.0)
            if total <= 0:
                fractions.append(0.0)
                continue
            used = (before.get(slot, 0.0) + after.get(slot, 0.0)) / 2
            fractions.append(min(max(used / total, 0.0), 1.0))
        return fractions

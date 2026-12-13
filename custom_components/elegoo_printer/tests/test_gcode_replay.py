"""Estimating what a print that stopped early used, by replaying its G-code."""

from __future__ import annotations

import pytest

from custom_components.elegoo_printer.gcode.replay import ExtrusionReplay


def _layer(number: int) -> bytes:
    return f"SET_PRINT_STATS_INFO TOTAL_LAYER=4 CURRENT_LAYER={number}\n".encode()


def _replay(gcode: bytes, chunk_size: int = 1 << 16) -> ExtrusionReplay:
    replay = ExtrusionReplay()
    for start in range(0, len(gcode), chunk_size):
        replay.feed(gcode[start : start + chunk_size])
    replay.finish()
    return replay


# Four layers; tool 1 extrudes 10 mm in each, tool 2 only in layer 4, after a
# filament change that purges 30 mm of it.
TWO_TOOLS = (
    b"M83\nT1\n"
    + _layer(1)
    + b"G1 X1 Y1 E10\n"
    + _layer(2)
    + b"G1 X2 E4\nG1 E-0.8\nG1 E0.8\nG1 X3 E6\n"
    + _layer(3)
    + b"G1 X1 E10\n"
    + _layer(4)
    + b"G1 X1 E10\n"
    + b"M6211 T2 L30 M523 N523 Q210 R240 S215\nT2\nG1 X5 E20\n"
)


class TestUsedFractions:
    """Each slot's share of its own total, at the layer the print stopped."""

    def test_the_layer_it_stopped_on_counts_as_half_printed(self) -> None:
        replay = _replay(TWO_TOOLS)

        # Layer 1 (10) and half of layer 2 (5), of tool 1's 40 mm.
        assert replay.used_fractions(2, 4) == [0.0, 15 / 40, 0.0, 0.0]

    def test_the_last_layer_or_beyond_is_the_whole_print(self) -> None:
        replay = _replay(TWO_TOOLS)

        assert replay.layer_count == 4
        assert replay.used_fractions(4, 4) == [1.0, 1.0, 1.0, 1.0]
        assert replay.used_fractions(9, 4) == [1.0, 1.0, 1.0, 1.0]

    def test_a_filament_change_purge_counts_for_the_new_filament(self) -> None:
        replay = _replay(TWO_TOOLS + _layer(5) + b"G1 X1 E10\n")

        # Tool 2: 30 mm purged and 20 mm printed in layer 4, 10 in layer 5.
        fractions = replay.used_fractions(4, 4)
        assert fractions is not None
        assert fractions[2] == pytest.approx(25 / 60)

    def test_the_filament_load_is_not_counted(self) -> None:
        gcode = b"M6211 A1 L200 T1 Q215 R215 S215\nT1\nM83\n" + _layer(1)
        gcode += b"G1 X1 E10\n" + _layer(2) + b"G1 X1 E10\n"

        assert _replay(gcode).used_fractions(1, 2) == [0.0, 0.25]

    def test_layer_0_is_half_the_preparation(self) -> None:
        gcode = b"M83\nT1\nG1 X1 E8\n" + _layer(1) + b"G1 X1 E32\n" + _layer(2)

        # Half the 8 mm purge line, of 40 mm.
        assert _replay(gcode).used_fractions(0, 2) == [0.0, 0.1]

    def test_moves_before_any_tool_count_for_tool_0(self) -> None:
        gcode = b"M83\nG1 X1 E5\nT1\n" + _layer(1) + b"G1 X1 E10\n" + _layer(2)

        assert _replay(gcode).used_fractions(9, 2) == [1.0, 1.0]
        assert _replay(gcode).used_fractions(0, 2) == [0.5, 0.0]

    def test_absolute_extrusion_with_resets(self) -> None:
        gcode = (
            b"M82\nT0\n"
            + _layer(1)
            + b"G1 X1 E5\nG1 X2 E10\nG92 E0\n"
            + _layer(2)
            + b"G1 X1 E10\nG1 E9.2\nG1 E10\n"
            + _layer(3)
        )

        # 10 mm in each of layers 1 and 2; the retraction nets out.
        assert _replay(gcode).used_fractions(1, 1) == [0.25]
        assert _replay(gcode).used_fractions(2, 1) == [0.75]

    def test_comments_and_other_commands_are_ignored(self) -> None:
        gcode = (
            b"M83\nT1\n"
            + _layer(1)
            + b"; G1 X1 E99\nG1 X1 ; E99\nM73 P50 R3\nTIMELAPSE_TAKE_FRAME\n"
            + b"G1 X1 E10\n"
            + _layer(2)
            + b"G1 X1 E10\n"
        )

        assert _replay(gcode).used_fractions(1, 2) == [0.0, 0.25]

    def test_layer_change_comments_when_there_are_no_layer_numbers(self) -> None:
        gcode = b"M83\nT0\n;LAYER_CHANGE\nG1 X1 E10\n;LAYER_CHANGE\nG1 X1 E10\n"

        assert _replay(gcode).used_fractions(1, 1) == [0.25]

    def test_a_file_without_layer_markers_gives_none(self) -> None:
        assert _replay(b"M83\nT0\nG1 X1 E10\n").used_fractions(1, 1) is None

    def test_lines_split_across_chunks_are_read_whole(self) -> None:
        assert _replay(TWO_TOOLS, chunk_size=7).used_fractions(2, 4) == [
            0.0,
            15 / 40,
            0.0,
            0.0,
        ]

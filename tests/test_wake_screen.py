"""Tests for the hibernated pane's screen. Run from the repo root: python3 -m unittest discover -s tests"""
import importlib.machinery
import importlib.util
import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import wake_screen as ws  # noqa: E402


def load_script():
    loader = importlib.machinery.SourceFileLoader("herdr_park", os.path.join(ROOT, "herdr-park"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("herdr_park", loader))
    loader.exec_module(module)
    return module


def paint(output, cols, nrows):
    """The cells a terminal shows after `output`, row by row ("" right of a wide character), failing if anything
    is written past column `cols`. Like a real terminal, after a write into the last column the cursor stays on
    that column, so an erase there clears it."""
    grid = [[" "] * cols for _ in range(nrows)]
    y = x = 0
    for token in re.split(r"(\x1b\[[0-9;?]*[A-Za-z])", output):
        if not token:
            continue
        move = re.fullmatch(r"\x1b\[(\d+);(\d+)H", token)
        if move:
            y, x = int(move[1]) - 1, int(move[2]) - 1
        elif token == "\x1b[K":
            grid[y][min(x, cols - 1):] = [" "] * (cols - min(x, cols - 1))
        elif token == "\x1b[J":
            grid[y][min(x, cols - 1):] = [" "] * (cols - min(x, cols - 1))
            for row in grid[y + 1:]:
                row[:] = [" "] * cols
        elif not token.startswith("\x1b"):
            for c in token:
                w = ws.cell_width(c)
                if not w:
                    continue
                assert x + w <= cols, f"wrote past column {cols} on row {y}"
                grid[y][x] = c
                if w == 2:
                    grid[y][x + 1] = ""
                x += w
    return grid


def lines(grid):
    return ["".join(row) for row in grid]


def text_of(row):
    return "".join(text for _, text, _ in row)


class ApplySgr(unittest.TestCase):
    def sgr(self, params, style=ws.PLAIN):
        return ws.apply_sgr(style, params)

    def test_truecolor_semicolon_and_colon_forms(self):
        self.assertEqual(self.sgr("38;2;1;2;3").fg, ("rgb", 1, 2, 3))
        self.assertEqual(self.sgr("48:2::4:5:6").bg, ("rgb", 4, 5, 6))
        self.assertEqual(self.sgr("38:2:7:8:9").fg, ("rgb", 7, 8, 9))

    def test_indexed_and_bright_colours(self):
        self.assertEqual(self.sgr("38;5;200").fg, ("idx", 200))
        self.assertEqual(self.sgr("31").fg, ("idx", 1))
        self.assertEqual(self.sgr("97").fg, ("idx", 15))
        self.assertEqual(self.sgr("104").bg, ("idx", 12))

    def test_parameters_after_a_colour_still_apply(self):
        style = self.sgr("38;2;1;2;3;1")
        self.assertEqual(style.fg, ("rgb", 1, 2, 3))
        self.assertIn("bold", style.attrs)

    def test_reset_and_defaults(self):
        styled = self.sgr("1;7;31;42")
        self.assertEqual(self.sgr("0", styled), ws.PLAIN)
        self.assertEqual(self.sgr("", styled), ws.PLAIN)
        self.assertIsNone(self.sgr("39", styled).fg)
        self.assertIsNone(self.sgr("49", styled).bg)

    def test_underline_styles(self):
        self.assertIn("underline", self.sgr("4:3").attrs)
        self.assertNotIn("underline", self.sgr("4:0", self.sgr("4")).attrs)
        self.assertNotIn("underline", self.sgr("24", self.sgr("4")).attrs)

    def test_truncated_colour_is_not_read_as_other_parameters(self):
        style = self.sgr("38;2;1")
        self.assertNotIn("bold", style.attrs)
        self.assertIsNone(style.fg)


class ParseScreen(unittest.TestCase):
    def test_rows_and_styles(self):
        rows = ws.parse_screen("\x1b[31mab\x1b[0mc\nd")
        self.assertEqual([text_of(r) for r in rows], ["abc", "d"])
        self.assertEqual(rows[0][0][0].fg, ("idx", 1))
        self.assertEqual(rows[0][2][0], ws.PLAIN)

    def test_wide_and_combining_characters(self):
        (row,) = ws.parse_screen("界é")
        self.assertEqual([(t, w) for _, t, w in row], [("界", 2), ("é", 1)])

    def test_escapes_other_than_sgr_are_dropped_with_their_payload(self):
        (row,) = ws.parse_screen("\x1b(Bab\x1b]8;;https://x\x07cd\x1b_Gf=24;AAAA\x1b\\ef")
        self.assertEqual(text_of(row), "abcdef")

    def test_control_characters_are_dropped(self):
        (row,) = ws.parse_screen("a\tb\rc\x07")
        self.assertEqual(text_of(row), "abc")


class Colours(unittest.TestCase):
    def test_to_rgb(self):
        self.assertEqual(ws.to_rgb(None, (1, 2, 3)), (1, 2, 3))
        self.assertEqual(ws.to_rgb(("idx", 9), None), ws.ANSI16[9])
        self.assertEqual(ws.to_rgb(("idx", 16), None), (0, 0, 0))
        self.assertEqual(ws.to_rgb(("idx", 231), None), (255, 255, 255))
        self.assertEqual(ws.to_rgb(("idx", 232), None), (8, 8, 8))
        self.assertEqual(ws.to_rgb(("idx", 255), None), (238, 238, 238))

    def test_fade_moves_toward_the_background(self):
        self.assertEqual(ws.fade((200, 100, 0), (0, 0, 0), keep=0.5), (100, 50, 0))
        self.assertEqual(ws.fade((0, 0, 0), (100, 100, 100), keep=0), (100, 100, 100))

    def test_reverse_swaps_colours_before_fading(self):
        style = ws.Style(("rgb", 200, 0, 0), None, frozenset({"reverse"}))
        sgr = ws.faded_sgr(style, (255, 255, 255), (0, 0, 0))
        self.assertIn("38;2;0;0;0", sgr)       # the default background, as foreground
        self.assertIn("48;2;70;0;0", sgr)      # the red, as a faded background

    def test_parse_osc_colors(self):
        reply = "\x1b]10;rgb:ffff/8080/0000\x1b\\\x1b]11;rgb:14/16/1b\x07"
        self.assertEqual(ws.parse_osc_colors(reply), ((255, 128, 0), (20, 22, 27)))

    def test_parse_osc_colors_falls_back_per_colour(self):
        self.assertEqual(ws.parse_osc_colors("\x1b]11;rgb:00/00/00\x07", ((1, 1, 1), (2, 2, 2))),
                         ((1, 1, 1), (0, 0, 0)))
        self.assertEqual(ws.parse_osc_colors(""), (ws.DEFAULT_FG, ws.DEFAULT_BG))


class Clip(unittest.TestCase):
    def test_clip(self):
        self.assertEqual(ws.clip("hello", 5), "hello")
        self.assertEqual(ws.clip("hello", 4), "hel…")
        self.assertEqual(ws.clip("界界界", 4), "界…")
        self.assertEqual(ws.clip("hello", 0), "")


class WakeBox(unittest.TestCase):
    def texts(self, nrows, cols=40, resuming=False):
        box = ws.wake_box("A title", "since 12:00", cols, nrows, ws.RESET, resuming)
        return None if box is None else ["".join(t for _, t in segs) for segs in box[2]]

    def test_full_box(self):
        lines = self.texts(20)
        self.assertEqual(len(lines), 8)
        self.assertIn("HIBERNATED", lines[1])
        self.assertTrue(any("Enter" in line for line in lines))
        self.assertTrue(lines[0].startswith("╭") and lines[-1].startswith("╰"))

    def test_the_resume_key_survives_short_panes(self):
        for nrows in (4, 5, 6, 7):
            lines = self.texts(nrows)
            self.assertLessEqual(len(lines), nrows)
            self.assertTrue(any("Enter" in line for line in lines), nrows)

    def test_too_small_for_a_box(self):
        self.assertIsNone(self.texts(2))
        self.assertIsNone(self.texts(20, cols=7))

    def test_resuming_box_has_no_keys(self):
        lines = self.texts(20, resuming=True)
        self.assertIn("RESUMING", lines[1])
        self.assertFalse(any("Enter" in line for line in lines))

    def test_box_is_centred(self):
        top, left, lines = ws.wake_box("t", "", 40, 20, ws.RESET)
        width = ws.text_width("".join(t for _, t in lines[0]))
        self.assertEqual((top, left), ((20 - len(lines)) // 2, (40 - width) // 2))


class Frame(unittest.TestCase):
    SCREEN = ws.parse_screen("\n".join(f"\x1b[32mline {i:02d} " + "界x" * 30 for i in range(30)))
    COLORS = ((200, 200, 200), (0, 0, 0))

    def frame(self, layout, terminal, **kw):
        return ws.frame(kw.get("screen", self.SCREEN), layout, terminal, self.COLORS, kw.get("title", "Title"),
                        "since 12:00", kw.get("resuming", False))

    def test_never_writes_past_the_visible_width(self):
        for cols in (1, 9, 10, 37, 80, 121):
            for nrows in (1, 3, 8, 24):
                paint(self.frame((cols, nrows), (cols, nrows)), cols, nrows)

    def test_last_column_and_bottom_right_cell_are_kept(self):
        screen = ws.parse_screen("\n".join("abcdefghij" * 3 for _ in range(12)))
        for size in ((10, 12), (17, 12), (30, 12)):
            rows = lines(paint(self.frame(size, size, screen=screen, title=""), *size))
            self.assertEqual(rows[0][-1], ("abcdefghij" * 3)[size[0] - 1], size)
            self.assertEqual(rows[-1][-1], ("abcdefghij" * 3)[size[0] - 1], size)

    def test_terminal_larger_than_the_layout_is_cleared_around_it(self):
        screen = ws.parse_screen("\n".join("x" * 50 for _ in range(30)))
        stale = "".join(f"\x1b[{y + 1};1H" + "#" * 40 for y in range(20))
        rows = lines(paint(stale + self.frame((20, 10), (40, 20), screen=screen, title=""), 40, 20))
        self.assertEqual(rows[0], "x" * 20 + " " * 20)
        self.assertTrue(all(r.strip() == "" for r in rows[10:]))

    def test_saved_screen_is_clipped_not_wrapped(self):
        rows = lines(paint(self.frame((20, 30), (20, 30)), 20, 30))
        self.assertTrue(rows[0].startswith("line 00 界x界x"))
        self.assertTrue(rows[2].startswith("line 02"))

    def test_larger_pane_is_padded_with_blank_space(self):
        rows = lines(paint(self.frame((200, 40), (200, 40)), 200, 40))
        self.assertEqual(rows[35].strip(), "")
        self.assertTrue(rows[0].rstrip().endswith("界x"))

    def test_layout_wider_than_the_terminal_shows_its_left_part(self):
        full = paint(self.frame((60, 20), (60, 20)), 60, 20)
        part = paint(self.frame((60, 20), (40, 20)), 40, 20)
        for full_row, part_row in zip(full, part):
            left = full_row[:40]
            if left[-1] != "" and ws.cell_width(left[-1]) == 2:   # a wide character cut in half shows as a space
                left[-1] = " "
            self.assertEqual(left, part_row)

    def test_box_over_wide_characters_never_leaves_half_a_character(self):
        for cols in range(30, 45):
            for row in lines(paint(self.frame((cols, 12), (cols, 12)), cols, 12)):
                self.assertEqual(ws.text_width(row), cols)

    def test_tiny_pane_shows_a_single_line(self):
        rows = lines(paint(self.frame((12, 2), (12, 2)), 12, 2))
        self.assertIn("Enter resum…", rows[0])

    def test_concealed_text_stays_hidden(self):
        screen = ws.parse_screen("\x1b[8msecret\x1b[0m shown")
        rows = lines(paint(ws.frame(screen, (40, 3), (40, 3), self.COLORS, "", "", False), 40, 3))
        self.assertNotIn("secret", rows[0])
        self.assertIn("shown", rows[0])


class WakeOptions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.script = load_script()

    def test_wake_options(self):
        self.assertEqual(self.script.wake_options(["sid"]), ("sid", None, False))
        self.assertEqual(self.script.wake_options(["sid", "--size=80x24", "--alt-screen"]), ("sid", (80, 24), True))

    def test_unusable_sizes_are_ignored(self):
        for arg in ("--size=0x24", "--size=80x", "--size=axb", "--size=80x24x1"):
            self.assertIsNone(self.script.wake_options(["sid", arg])[1], arg)


if __name__ == "__main__":
    unittest.main()

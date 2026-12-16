"""The screen a hibernated pane shows: the agent's last screen, faded, with a box saying how to resume it.

Pure terminal rendering plus the wake stub's input loop. It knows nothing about herdr.
"""
import os
import re
import select
import signal
import sys
import termios
import time
import tty
import unicodedata
from collections import namedtuple

FADE_KEEP = 0.35        # share of each colour kept when the saved screen is faded toward the background
SINCE_KEEP = 0.6        # the same for the box's "since" line: readable, but quieter than the title
HINT_SECONDS = 5        # longest a size hint wins over the terminal's own size
COLOR_QUERY_SECONDS = 0.3
DEFAULT_FG, DEFAULT_BG = (204, 204, 204), (0, 0, 0)   # when the terminal doesn't answer OSC 10/11

# CSI; OSC up to BEL or ST; DCS, SOS, PM and APC strings up to ST; any other escape (intermediates, final byte).
ESC_RE = re.compile(r"(\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[PX^_].*?\x1b\\|[ -/]*[0-~]))")
SGR_RE = re.compile(r"\x1b\[([0-9;:]*)m")
OSC_COLOR_RE = re.compile(r"\x1b\]1([01]);rgb:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)")

ATTR_ON = {1: "bold", 3: "italic", 4: "underline", 7: "reverse", 8: "conceal", 9: "strike", 21: "underline"}
ATTR_OFF = {22: {"bold"}, 23: {"italic"}, 24: {"underline"}, 27: {"reverse"}, 28: {"conceal"}, 29: {"strike"}}
SGR_OF_ATTR = {"bold": 1, "italic": 3, "underline": 4, "strike": 9}
ANSI16 = [(0, 0, 0), (205, 49, 49), (13, 188, 121), (229, 229, 16), (36, 114, 200), (188, 63, 188), (17, 168, 205),
          (229, 229, 229), (102, 102, 102), (241, 76, 76), (35, 209, 139), (245, 245, 67), (59, 142, 234),
          (214, 112, 214), (41, 184, 219), (255, 255, 255)]

RESET, BOLD = "\x1b[0m", "\x1b[0;1m"
ALT_SCREEN_ON = "\x1b[?1049h\x1b[?25l"
ALT_SCREEN_OFF = "\x1b[0m\x1b[?25h\x1b[?1049l"

Style = namedtuple("Style", "fg bg attrs")   # colours are ("rgb", r, g, b), ("idx", n) or None for the default
PLAIN = Style(None, None, frozenset())
Cell = namedtuple("Cell", "sgr text width")
BLANK = Cell(RESET, " ", 1)
WIDE_TAIL = None   # grid slot covered by the right half of the wide cell before it


# ---------------------------------------------------------------- text width

def cell_width(ch):
    category = unicodedata.category(ch)
    if category == "Cc" or category in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def text_width(s):
    return sum(cell_width(c) for c in s)


def clip(s, width):
    """s cut to at most `width` cells, ending in an ellipsis when something was cut."""
    if text_width(s) <= width:
        return s
    if width <= 0:
        return ""
    out, used = "", 0
    for c in s:
        w = cell_width(c)
        if used + w > width - 1:
            break
        out, used = out + c, used + w
    return out + "…"


# ---------------------------------------------------------------- parsing the saved screen

def apply_sgr(style, params):
    """The style after one SGR sequence (the part between "\\e[" and "m")."""
    fg, bg, attrs = style.fg, style.bg, set(style.attrs)
    groups = params.split(";") if params else ["0"]
    i = 0
    while i < len(groups):
        sub = [int(x) if x else 0 for x in groups[i].split(":")]
        n = sub[0]
        if n in (38, 48, 58):
            if len(sub) > 1:   # colon form, all in this group: 2::r:g:b (colour space id optional) or 5:n
                color, _ = extended_color([2, *sub[-3:]] if sub[1] == 2 else sub[1:])
            else:
                color, used = extended_color([int(x) if x else -1 for x in groups[i + 1:]])
                if not used:
                    break   # malformed: what follows can't be told apart from other parameters
                i += used
            if n == 38:
                fg = color
            elif n == 48:
                bg = color
        elif n == 0:
            fg, bg, attrs = None, None, set()
        elif n == 4 and len(sub) > 1:
            attrs = attrs | {"underline"} if sub[1] else attrs - {"underline"}
        elif 30 <= n <= 37 or 90 <= n <= 97:
            fg = ("idx", n - 30 if n < 90 else n - 82)
        elif 40 <= n <= 47 or 100 <= n <= 107:
            bg = ("idx", n - 40 if n < 100 else n - 92)
        elif n == 39:
            fg = None
        elif n == 49:
            bg = None
        elif n in ATTR_ON:
            attrs.add(ATTR_ON[n])
        elif n in ATTR_OFF:
            attrs -= ATTR_OFF[n]
        i += 1
    return Style(fg, bg, frozenset(attrs))


def extended_color(fields):
    """The colour in the fields after 38/48/58 (2, r, g, b or 5, n), and how many fields it used, 0 when
    malformed."""
    if fields[:1] == [2] and len(fields) >= 4 and min(fields[1:4]) >= 0:
        return ("rgb", *fields[1:4]), 4
    if fields[:1] == [5] and len(fields) >= 2 and fields[1] >= 0:
        return ("idx", fields[1]), 2
    return None, 0


def parse_screen(text):
    """Rows of (style, text, width) cells from `herdr pane read --format ansi` output.

    Only SGR is interpreted. Other escapes and control characters are dropped, and zero-width characters join
    the cell before them.
    """
    style, rows = PLAIN, []
    for line in text.split("\n"):
        cells = []
        for token in ESC_RE.split(line):
            if token.startswith("\x1b"):
                m = SGR_RE.fullmatch(token)
                if m:
                    style = apply_sgr(style, m.group(1))
                continue
            for c in token:
                w = cell_width(c)
                if w:
                    cells.append((style, c, w))
                elif cells and unicodedata.category(c) != "Cc":
                    s, t, cw = cells[-1]
                    cells[-1] = (s, t + c, cw)
        rows.append(cells)
    return rows


# ---------------------------------------------------------------- colours

def to_rgb(color, default):
    if color is None:
        return default
    if color[0] == "rgb":
        return tuple(color[1:])
    n = color[1]
    if n < 16:
        return ANSI16[n]
    if n < 232:
        n -= 16
        return tuple(0 if v == 0 else 55 + v * 40 for v in (n // 36, n // 6 % 6, n % 6))
    return (8 + (min(n, 255) - 232) * 10,) * 3


def fade(rgb, bg, keep=FADE_KEEP):
    return tuple(round(b + (c - b) * keep) for c, b in zip(rgb, bg))


def faded_sgr(style, fg_default, bg_default):
    """An SGR sequence for `style` with both colours faded toward the background."""
    fg = to_rgb(style.fg, fg_default)
    bg = to_rgb(style.bg, bg_default) if style.bg is not None else None
    if "reverse" in style.attrs:
        fg, bg = bg or bg_default, fg
    parts = ["0", *(str(SGR_OF_ATTR[a]) for a in sorted(style.attrs) if a in SGR_OF_ATTR)]
    parts.append("38;2;%d;%d;%d" % fade(fg, bg_default))
    if bg is not None:
        parts.append("48;2;%d;%d;%d" % fade(bg, bg_default))
    return "\x1b[" + ";".join(parts) + "m"


def rgb_sgr(rgb):
    return "\x1b[0;38;2;%d;%d;%dm" % tuple(rgb)


def parse_osc_colors(reply, fallback=(DEFAULT_FG, DEFAULT_BG)):
    """(foreground, background) from a terminal's answers to OSC 10 and OSC 11, each falling back on its own."""
    found = {}
    for which, *channels in OSC_COLOR_RE.findall(reply):
        found[which] = tuple(int(h, 16) * 255 // (16 ** len(h) - 1) for h in channels)
    return found.get("0", fallback[0]), found.get("1", fallback[1])


def query_terminal_colors(fd):
    """The terminal's default foreground and background, so the saved screen fades toward the real background."""
    saved = termios.tcgetattr(fd)
    reply = ""
    try:
        tty.setraw(fd)
        sys.stdout.write("\x1b]10;?\x1b\\\x1b]11;?\x1b\\")
        sys.stdout.flush()
        deadline = time.monotonic() + COLOR_QUERY_SECONDS
        while len(OSC_COLOR_RE.findall(reply)) < 2:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([fd], [], [], left)[0]:
                break
            reply += os.read(fd, 256).decode(errors="ignore")
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
    return parse_osc_colors(reply)


# ---------------------------------------------------------------- composing a frame

def box_lines(title, since, resuming):
    """The box's lines by name as (text, sgr, centred); the order they appear in; and the order they're kept in
    when the pane is too short for all of them. An sgr of None means the faded "since" colour."""
    header = ("RESUMING…" if resuming else "HIBERNATED", BOLD, True)
    lines = {"header": header, "title": (title, BOLD, False)}
    if since:
        lines["since"] = (since, None, False)
    if not resuming:
        lines.update(gap=("", RESET, False), enter=("Enter   resume", RESET, False),
                     shell=("Ctrl-C  plain shell", RESET, False))
    order = [k for k in ("header", "title", "since", "gap", "enter", "shell") if k in lines]
    keep_order = [k for k in ("header", "enter", "title", "shell", "since", "gap") if k in lines]
    return lines, order, keep_order


def wake_box(title, since, cols, nrows, since_sgr, resuming=False):
    """(top, left, rows of (sgr, text) segments) for the box centred in cols x nrows, shrunk to fit, or None
    when not even a three-row box fits."""
    lines, order, keep_order = box_lines(title, since, resuming)
    shown = set(keep_order[:max(0, nrows - 2)])
    rows = [lines[k] for k in order if k in shown]
    if not rows:
        return None
    inner = min(max(text_width(t) for t, _, _ in rows) + 4, cols - 2)
    if inner < 6:
        return None
    top, left = (nrows - len(rows) - 2) // 2, (cols - inner - 2) // 2
    out = [[(RESET, f"╭{'─' * inner}╮")]]
    for text, sgr, centred in rows:
        t = clip(text, inner - 4)
        gap = inner - 4 - text_width(t)
        pad = gap // 2 if centred else 0
        out.append([(RESET, "│  " + " " * pad), (sgr or since_sgr, t), (RESET, " " * (gap - pad) + "  │")])
    out.append([(RESET, f"╰{'─' * inner}╯")])
    return top, left, out


def put(row, x, cell):
    """Place a cell, blanking any wide cell it partly covers."""
    for p in range(x, x + cell.width):
        if row[p] is WIDE_TAIL:
            row[p - 1] = BLANK
        elif row[p].width == 2 and p == x + cell.width - 1 and p + 1 < len(row):
            row[p + 1] = BLANK
    row[x] = cell
    if cell.width == 2:
        row[x + 1] = WIDE_TAIL


def write_text(row, x, sgr, text):
    """Lay text into a grid row from x, clipped to the row; returns the column after it."""
    for c in text:
        w = cell_width(c)
        if not w:
            if x > 0 and row[x - 1] is not WIDE_TAIL and unicodedata.category(c) != "Cc":
                prev = row[x - 1]
                row[x - 1] = Cell(prev.sgr, prev.text + c, prev.width)
            continue
        if x + w > len(row):
            break
        put(row, x, Cell(sgr, c, w))
        x += w
    return x


def compose(screen, cols, nrows, colors, title, since, resuming=False):
    """The full frame for a cols x nrows pane: the faded screen with the box over it, as rows of cells."""
    fg, bg = colors
    grid = [[BLANK] * cols for _ in range(nrows)]
    sgr_of = {}
    for row, cells in zip(grid, screen):
        x = 0
        for style, text, w in cells:
            if x + w > cols:
                break
            if style not in sgr_of:
                sgr_of[style] = faded_sgr(style, fg, bg)
            put(row, x, Cell(sgr_of[style], " " * w if "conceal" in style.attrs else text, w))
            x += w
    box = wake_box(title, since, cols, nrows, rgb_sgr(fade(fg, bg, SINCE_KEEP)), resuming)
    if box:
        top, left, lines = box
        for y, segments in enumerate(lines, top):
            x = left
            for sgr, text in segments:
                x = write_text(grid[y], x, sgr, text)
    elif nrows and cols:
        write_text(grid[(nrows - 1) // 2], 0, BOLD, clip("Resuming…" if resuming else "Enter resumes", cols))
    return grid


def emit(grid, cols, nrows, terminal):
    """Escape sequences that paint the grid's top-left cols x nrows and clear the rest of the terminal.

    Every cell is painted in place, so a redraw never flashes a cleared screen. The erases run only where the
    terminal extends past what was painted: after a character in the last column the cursor stays on that
    column, and an erase there would take the character with it.
    """
    out = []
    clear_right = "\x1b[K" if cols < terminal[0] else ""
    for y in range(min(nrows, len(grid))):
        out.append(f"\x1b[{y + 1};1H")
        last = None
        for x, cell in enumerate(grid[y][:cols]):
            if cell is WIDE_TAIL:
                continue
            if x + cell.width > cols:
                cell = BLANK
            if cell.sgr != last:
                out.append(cell.sgr)
                last = cell.sgr
            out.append(cell.text)
        out.append(RESET + clear_right)
    if nrows < terminal[1]:
        out.append(f"\x1b[{nrows + 1};1H\x1b[J")
    return "".join(out)


def frame(screen, layout, terminal, colors, title, since, resuming=False):
    """Paint the screen laid out for `layout` (cols, rows) on a terminal of size `terminal`, showing the part of
    the layout that fits."""
    visible = (min(layout[0], terminal[0]), min(layout[1], terminal[1]))
    return emit(compose(screen, *layout, colors, title, since, resuming), *visible, terminal)


# ---------------------------------------------------------------- the wake stub's screen

class WakeScreen:
    """The hibernated screen, live in this terminal until Enter or Ctrl-C.

    The saved screen is never re-wrapped: it is clipped to the pane or padded with blank space, and the box is
    centred again on every resize. While idle it blocks without a timeout, so it uses no CPU.
    """

    def __init__(self, snapshot, title, since, size_hint=None, stay_on_alt_screen=False):
        """size_hint: the (cols, rows) the pane is about to have; the screen is laid out for it until the pane
        gets there, or for HINT_SECONDS at most. stay_on_alt_screen: after Enter, keep this screen up for an
        agent that draws on the alternate screen itself; otherwise leave it, as an inline agent needs."""
        self.screen = parse_screen(snapshot)
        self.title, self.since = title, since
        self.size_hint = tuple(size_hint) if size_hint else None
        self.hint_until = time.monotonic() + HINT_SECONDS
        self.stay_on_alt_screen = stay_on_alt_screen
        self.fd = sys.stdin.fileno()
        self.colors = (DEFAULT_FG, DEFAULT_BG)
        self.resized = True

    def sizes(self):
        """(layout, terminal): the size to lay the frame out for, and the terminal's own."""
        terminal = tuple(os.get_terminal_size(self.fd))
        if self.size_hint and (self.size_hint == terminal or time.monotonic() >= self.hint_until):
            self.size_hint = None
        return self.size_hint or terminal, terminal

    def draw(self, prefix="", resuming=False):
        layout, terminal = self.sizes()
        sys.stdout.write(prefix + frame(self.screen, layout, terminal, self.colors, self.title, self.since, resuming))
        sys.stdout.flush()

    def run(self, on_first_frame=None):
        """True on Enter, False on Ctrl-C or end of input. on_first_frame runs once the screen is up."""
        saved_tty = termios.tcgetattr(self.fd)
        # A resize interrupts select(), which Python then retries on its own; the wakeup pipe is how the loop
        # hears about it.
        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_w, False)
        previous_handler = signal.signal(signal.SIGWINCH, self._on_resize)
        previous_wakeup = signal.set_wakeup_fd(wake_w)
        resume = False
        try:
            self.colors = query_terminal_colors(self.fd)
            tty.setcbreak(self.fd)   # keeps ISIG, so Ctrl-C still arrives as KeyboardInterrupt
            self.draw(prefix=ALT_SCREEN_ON)   # one write, so there is never a blank screen in between
            self.resized = False
            if on_first_frame:
                on_first_frame()
            resume = self._wait_for_enter(wake_r)
        except KeyboardInterrupt:
            resume = False
        finally:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, saved_tty)
            signal.set_wakeup_fd(previous_wakeup)
            signal.signal(signal.SIGWINCH, previous_handler)
            os.close(wake_r)
            os.close(wake_w)
            if not resume:
                sys.stdout.write(ALT_SCREEN_OFF)
                sys.stdout.flush()
        if resume:
            self._hand_over()
        return resume

    def _on_resize(self, *_):
        self.resized = True

    def _wait_for_enter(self, wake_r):
        while True:
            timeout = max(0.0, self.hint_until - time.monotonic()) if self.size_hint else None
            ready = select.select([self.fd, wake_r], [], [], timeout)[0]
            if wake_r in ready:
                os.read(wake_r, 512)
            if self.resized or not ready:   # a resize, or the size hint running out
                self.resized = False
                self.draw()
            if self.fd in ready:
                data = os.read(self.fd, 64)
                if not data:
                    return False
                if b"\r" in data or b"\n" in data:
                    return True

    def _hand_over(self):
        """Prepare the terminal for the agent about to be exec'd here.

        The normal screen is cleared without showing it: mode 47 switches buffers without the clear and cursor
        save that 1049 does. An agent that draws on the alternate screen replaces the RESUMING frame left up for
        it, and its exit then reveals an empty screen. An inline agent gets that empty normal screen right away.
        """
        sys.stdout.write("\x1b[?47l\x1b[0m\x1b[2J\x1b[H\x1b[?47h")
        if self.stay_on_alt_screen:
            self.draw(resuming=True)
            sys.stdout.write("\x1b[H")
        else:
            sys.stdout.write(ALT_SCREEN_OFF + "\x1b[H")
        sys.stdout.flush()

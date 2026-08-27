#!/usr/bin/env python3
"""Herdr plugin: every agent's lifecycle state, and a way to close the finished ones.

  ./reap.py             interactive TUI (what the popup pane runs)
  ./reap.py --json      machine-readable dump
  ./reap.py --finished  print only what is safe to close, close nothing
  ./reap.py --demo      print one static frame
"""

import json
import os
import re
import select
import sys
import termios
import time
import tty

from herdrctl import call

# ---------------------------------------------------------------- theme ----
C = {
    "base": "1e1e2e", "mantle": "181825", "surface0": "313244",
    "surface1": "45475a", "overlay0": "6c7086", "overlay1": "7f849c",
    "text": "cdd6f4", "subtext0": "a6adc8", "subtext1": "bac2de",
    "blue": "89b4fa", "lavender": "b4befe", "teal": "94e2d5",
    "green": "a6e3a1", "yellow": "f9e2af", "peach": "fab387",
    "red": "f38ba8", "mauve": "cba6f7",
}
BOLD = "\x1b[1m"
RESET = "\x1b[0m"
CLEAR_ATTRS = "\x1b[22;23;24;39m"


def _rgb(name):
    h = C[name]
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def fg(name):
    return "\x1b[38;2;%d;%d;%dm" % _rgb(name)


def bg(name):
    return "\x1b[48;2;%d;%d;%dm" % _rgb(name)


def line(segs, width, back="base"):
    buf = [bg(back)]
    used = 0
    for style, text in segs:
        if used >= width:
            break
        text = text[: width - used]
        buf.append(CLEAR_ATTRS + bg(back) + style + text)
        used += len(text)
    buf.append(CLEAR_ATTRS + bg(back) + " " * max(0, width - used) + RESET)
    return "".join(buf)


def fit(s, w):
    s = s if s is not None else ""
    if len(s) > w - 1:
        s = s[: w - 2] + "…"
    return s.ljust(w)


# ----------------------------------------------------------------- data ----
# Reap targets first: an agent that finished is what you came here to close.
STATUS_ORDER = {"done": 0, "idle": 1, "unknown": 2, "blocked": 3, "working": 4}
STATUS_COLOUR = {"done": "green", "idle": "teal", "unknown": "overlay1",
                 "blocked": "yellow", "working": "blue"}
# done and idle mean the agent is at its prompt with nothing running.
FINISHED = ("done", "idle")


class Agent(object):
    __slots__ = ("status", "kind", "name", "pane_id", "tab_id", "workspace_id",
                 "workspace", "cwd", "title", "focused", "protected", "why")

    def __init__(self, raw, workspaces, protected_panes):
        self.status = raw.get("agent_status") or "unknown"
        self.kind = raw.get("agent") or raw.get("display_agent") or "?"
        self.name = raw.get("name") or ""
        self.pane_id = raw.get("pane_id") or ""
        self.tab_id = raw.get("tab_id") or ""
        self.workspace_id = raw.get("workspace_id") or ""
        self.workspace = workspaces.get(self.workspace_id) or self.workspace_id
        self.cwd = raw.get("cwd") or ""
        self.title = (raw.get("terminal_title_stripped")
                      or raw.get("terminal_title") or "").strip()
        self.focused = bool(raw.get("focused"))
        self.protected = self.focused or self.pane_id in protected_panes
        self.why = ("self" if self.pane_id == os.environ.get("HERDR_PANE_ID")
                    else "focused" if self.protected else "")

    @property
    def project(self):
        return os.path.basename(self.cwd.rstrip("/")) or self.cwd

    @property
    def label(self):
        return self.name or self.kind

    def finished(self):
        return self.status in FINISHED and not self.protected

    def as_dict(self):
        d = {k: getattr(self, k) for k in self.__slots__}
        d["project"] = self.project
        d["reapable"] = self.finished()
        return d


def protected_panes():
    """Panes this plugin must never close: its own, and whoever opened it."""
    panes = set()
    for var in ("HERDR_PANE_ID", "HERDR_ACTIVE_PANE_ID"):
        if os.environ.get(var):
            panes.add(os.environ[var])
    ctx = os.environ.get("HERDR_PLUGIN_CONTEXT_JSON")
    if ctx:
        try:
            data = json.loads(ctx)
        except ValueError:
            data = {}
        if data.get("focused_pane_id"):
            panes.add(data["focused_pane_id"])
    return panes


def collect():
    reply = call("agent.list")
    if "error" in reply:
        return [], reply["error"].get("message", "agent.list failed")
    raw = reply["result"].get("agents", [])
    workspaces = {}
    ws = call("workspace.list")
    if "result" in ws:
        for w in ws["result"].get("workspaces", []):
            workspaces[w.get("workspace_id")] = w.get("label") or w.get("name")
    guard = protected_panes()
    agents = [Agent(a, workspaces, guard) for a in raw]
    agents.sort(key=lambda a: (STATUS_ORDER.get(a.status, 9),
                               a.workspace.lower(), a.pane_id))
    return agents, None


def close_pane(pane_id):
    reply = call("pane.close", {"pane_id": pane_id})
    if "error" in reply:
        return reply["error"].get("message") or reply["error"].get("code")
    return None


# ------------------------------------------------------------------ ui -----
class App(object):
    def __init__(self):
        self.rows = []
        self.view = []
        self.sel = 0
        self.top = 0
        self.filter = ""
        self.mode = "list"          # list | filter | confirm | confirm_bulk
        self.sort = "reap"          # reap | workspace
        self.error = None
        self.toast = None
        self.toast_until = 0.0
        self.reload()

    def reload(self):
        self.rows, self.error = collect()
        self.apply_filter()

    def apply_filter(self):
        f = self.filter.lower()
        rows = self.rows
        if f:
            rows = [r for r in rows if f in r.label.lower() or f in r.status
                    or f in r.workspace.lower() or f in r.project.lower()
                    or f in r.pane_id.lower()]
        self.view = list(rows)
        if self.sort == "workspace":
            self.view.sort(key=lambda a: (a.workspace.lower(), a.pane_id))
        self.sel = min(self.sel, max(0, len(self.view) - 1))

    def current(self):
        return self.view[self.sel] if self.view else None

    def finished(self):
        return [r for r in self.view if r.finished()]

    def say(self, text, colour="subtext0", secs=4.0):
        self.toast = (text, colour)
        self.toast_until = time.time() + secs

    def reap(self, rows):
        closed, failed = 0, []
        for row in rows:
            if row.protected:
                continue
            err = close_pane(row.pane_id)
            if err:
                failed.append("%s: %s" % (row.pane_id, err))
            else:
                closed += 1
        if failed:
            self.say("closed %d, failed %d (%s)" % (closed, len(failed), failed[0]),
                     "red", 6.0)
        elif closed:
            self.say("closed %d pane%s" % (closed, "" if closed == 1 else "s"),
                     "green")
        time.sleep(0.3)
        self.reload()

    # -- drawing --------------------------------------------------------
    def frame(self, w, h):
        out = []
        done = len([r for r in self.rows if r.finished()])
        right = "%d agents · %d finished · %s" % (
            len(self.rows), done, "reap first" if self.sort == "reap" else "by workspace")
        colour = fg("overlay1")
        if self.error:
            right, colour = self.error[:60], fg("red")
        elif self.toast and time.time() < self.toast_until:
            right, colour = self.toast[0], fg(self.toast[1])
        head = [(fg("mauve") + BOLD, " ◆ "), (fg("text") + BOLD, "Agents")]
        head += [("", " " * max(1, w - 3 - len("Agents") - len(right) - 2)),
                 (colour, right), ("", " ")]
        out.append(line(head, w, "mantle"))
        out.append(line([], w))

        cols = self.columns(w)
        out.append(line([(fg("overlay0"), "  ")] +
                        [(fg("overlay0"), fit(c[0].upper(), c[1])) for c in cols], w))

        body = h - 6
        if self.sel < self.top:
            self.top = self.sel
        if self.sel >= self.top + body:
            self.top = self.sel - body + 1
        if not self.view:
            out.append(line([], w))
            out.append(line([(fg("overlay0"), "   no agents" if not self.filter
                             else "   no agents match")], w))
            for _ in range(max(0, body - 2)):
                out.append(line([], w))
        else:
            for i in range(body):
                idx = self.top + i
                if idx >= len(self.view):
                    out.append(line([], w))
                else:
                    out.append(self.row_line(self.view[idx], idx == self.sel, cols, w))

        out.append(line([], w))
        out.append(line(self.footer(), w, "mantle"))
        if self.mode == "confirm":
            self.overlay_confirm(out, w, h)
        elif self.mode == "confirm_bulk":
            self.overlay_bulk(out, w, h)
        return out[:h]

    def columns(self, w):
        wide = w >= 120
        cols = [("state", 11), ("agent", 20 if wide else 16),
                ("workspace", 22 if wide else 16), ("project", 22 if wide else 16),
                ("pane", 8)]
        used = sum(c[1] for c in cols) + 2
        if w - used > 14:
            cols.append(("doing", w - used))
        return cols

    def row_line(self, r, active, cols, w):
        back = "surface0" if active else "base"
        segs = [(fg("blue"), "▌" if active else " "), ("", " ")]
        mark = "●" if r.finished() else ("·" if r.protected else "○")
        vals = {
            "state": (fg(STATUS_COLOUR.get(r.status, "overlay1")) +
                      (BOLD if active else ""), "%s %s" % (mark, r.status)),
            "agent": (fg("text") if active else fg("subtext1"),
                      r.label + ((" · " + r.why) if r.why else "")),
            "workspace": (fg("lavender"), r.workspace),
            "project": (fg("overlay1"),
                        "" if r.project == r.workspace else r.project),
            "pane": (fg("overlay0"), r.pane_id),
            "doing": (fg("overlay0"), r.title if active else ""),
        }
        for name, width in cols:
            style, text = vals[name]
            segs.append((style, fit(text, width)))
        return line(segs, w, back)

    def footer(self):
        if self.mode == "filter":
            return [(fg("mauve"), "  /"), (fg("text"), self.filter),
                    (fg("blue") + BOLD, "█"),
                    (fg("overlay0"), "   enter accept   esc clear")]
        keys = [("↑↓/jk", "move"), ("enter", "focus"), ("x", "close"),
                ("R", "reap finished"), ("s", "sort"), ("/", "filter"), ("q", "quit")]
        segs = [("", "  ")]
        for key, label in keys:
            segs += [(fg("blue") + BOLD, key), ("", " "),
                     (fg("overlay1"), label), ("", "   ")]
        return segs

    def box(self, out, w, h, rows, colour="red"):
        bw = min(w - 8, 66)
        x = (w - bw) // 2
        top = max(2, (h - len(rows) - 2) // 2)
        drawn = [("t", "")] + rows + [("b", "")]
        for i, spec in enumerate(drawn):
            y = top + i
            if y >= h - 1:
                break
            kind = spec[0]
            if kind == "t":
                inner = [(fg("surface1"), "┌" + "─" * (bw - 2) + "┐")]
            elif kind == "b":
                inner = [(fg("surface1"), "└" + "─" * (bw - 2) + "┘")]
            else:
                inner = [(fg("surface1"), "│"), ("", " ")]
                used = 2
                for style, text in spec[1:]:
                    inner.append((style, text))
                    used += len(text)
                inner.append(("", " " * max(0, bw - used - 1)))
                inner.append((fg("surface1"), "│"))
            out[y] = line([("", " " * x)] + inner, w, "base")

    def overlay_confirm(self, out, w, h):
        r = self.current()
        if not r:
            return
        busy = r.status in ("working", "blocked")
        rows = [
            ("c", (fg("red") + BOLD, "Close "), (fg("text") + BOLD, r.label),
             (fg("overlay1"), "  %s · %s · %s" % (r.pane_id, r.status, r.workspace))),
            ("c", (fg("overlay0"), fit(r.cwd, 58).rstrip())),
            ("c", ("", "")),
        ]
        if busy:
            rows.append(("c", (fg("yellow"), "⚠ still %s — closing kills it mid-task"
                               % r.status)))
        if r.protected:
            rows.append(("c", (fg("red"), "⚠ this is your own pane, refusing")))
        rows += [
            ("c", (fg("green") + BOLD, "enter"), (fg("subtext0"), "   close the pane")),
            ("c", (fg("overlay1") + BOLD, "esc  "), (fg("subtext0"), "   cancel")),
        ]
        self.box(out, w, h, rows)

    def overlay_bulk(self, out, w, h):
        targets = self.finished()
        rows = [("c", (fg("red") + BOLD, "Reap %d finished agent%s"
                       % (len(targets), "" if len(targets) == 1 else "s")))]
        for t in targets[:6]:
            rows.append(("c", (fg("overlay1"), "  %-8s " % t.status),
                         (fg("subtext1"), fit(t.label, 18)),
                         (fg("overlay0"), t.workspace)))
        if len(targets) > 6:
            rows.append(("c", (fg("overlay0"), "  … and %d more" % (len(targets) - 6))))
        rows += [
            ("c", ("", "")),
            ("c", (fg("green") + BOLD, "enter"), (fg("subtext0"), "   close them all")),
            ("c", (fg("overlay1") + BOLD, "esc  "), (fg("subtext0"), "   cancel")),
        ]
        self.box(out, w, h, rows)


# ---------------------------------------------------------------- input ----
CSI_KEYS = {"[A": "up", "[B": "down", "[C": "right", "[D": "left",
            "[5~": "pgup", "[6~": "pgdn", "[H": "home", "[F": "end",
            "[1~": "home", "[4~": "end", "OA": "up", "OB": "down"}
SGR_MOUSE = re.compile(r"\[<(\d+);(\d+);(\d+)([Mm])")


def parse_escape(seq):
    s = seq.decode("latin-1")
    m = SGR_MOUSE.match(s)
    if m:
        return {64: "wheelup", 65: "wheeldown"}.get(int(m.group(1)))
    for prefix, name in CSI_KEYS.items():
        if s.startswith(prefix):
            return name
    return None


def read_key(fd, timeout):
    try:
        ready, _, _ = select.select([fd], [], [], timeout)
    except select.error:
        return None
    if not ready:
        return None
    ch = os.read(fd, 1)
    if not ch:
        return "q"
    if ch == b"\x1b":
        seq = b""
        while len(seq) < 64:
            ready, _, _ = select.select([fd], [], [], 0.02)
            if not ready:
                break
            chunk = os.read(fd, 32)
            if not chunk:
                break
            seq += chunk
        return parse_escape(seq) if seq else "esc"
    if ch in (b"\r", b"\n"):
        return "enter"
    if ch in (b"\x7f", b"\x08"):
        return "backspace"
    if ch == b"\x03":
        return "q"
    return ch.decode("utf-8", "replace")


def run():
    if not sys.stdin.isatty():
        sys.stderr.write("reap: needs a terminal — try --json or --finished\n")
        return 1
    fd = sys.stdin.fileno()
    app = App()
    old = termios.tcgetattr(fd)
    sys.stdout.write("\x1b[?1049h\x1b[?25l")
    try:
        tty.setraw(fd)
        last = 0.0
        while True:
            w, h = os.get_terminal_size()
            buf = ["\x1b[H"]
            for i, ln in enumerate(app.frame(w, h)):
                buf.append("\x1b[%d;1H" % (i + 1))
                buf.append(ln)
            sys.stdout.write("".join(buf))
            sys.stdout.flush()

            key = read_key(fd, 1.0)
            now = time.time()
            if key is None:
                if now - last > 4.0 and app.mode == "list":
                    last = now
                    app.reload()
                continue

            if app.mode == "filter":
                if key == "enter":
                    app.mode = "list"
                elif key == "esc":
                    app.filter, app.mode = "", "list"
                    app.apply_filter()
                elif key == "backspace":
                    app.filter = app.filter[:-1]
                    app.apply_filter()
                elif len(key) == 1 and key.isprintable():
                    app.filter += key
                    app.apply_filter()
                continue

            if app.mode == "confirm":
                row = app.current()
                if key in ("enter", "y") and row and not row.protected:
                    app.mode = "list"
                    app.reap([row])
                elif key in ("esc", "n", "q"):
                    app.mode = "list"
                elif key in ("enter", "y"):
                    app.mode = "list"
                    app.say("refusing to close your own pane", "red")
                continue

            if app.mode == "confirm_bulk":
                if key in ("enter", "y"):
                    app.mode = "list"
                    app.reap(app.finished())
                elif key in ("esc", "n", "q"):
                    app.mode = "list"
                continue

            if key == "q":
                break
            elif key == "esc":
                if app.filter:
                    app.filter = ""
                    app.apply_filter()
                else:
                    app.say("press q to close", "overlay1", 2.0)
            elif key in ("down", "j"):
                app.sel = min(app.sel + 1, max(0, len(app.view) - 1))
            elif key in ("up", "k"):
                app.sel = max(app.sel - 1, 0)
            elif key == "wheeldown":
                app.sel = min(app.sel + 3, max(0, len(app.view) - 1))
            elif key == "wheelup":
                app.sel = max(app.sel - 3, 0)
            elif key == "pgdn":
                app.sel = min(app.sel + 10, max(0, len(app.view) - 1))
            elif key == "pgup":
                app.sel = max(app.sel - 10, 0)
            elif key in ("g", "home"):
                app.sel = 0
            elif key in ("G", "end"):
                app.sel = max(0, len(app.view) - 1)
            elif key == "r":
                app.reload()
                app.say("reloaded", "subtext0", 1.5)
            elif key == "s":
                app.sort = "workspace" if app.sort == "reap" else "reap"
                app.apply_filter()
            elif key == "/":
                app.mode = "filter"
            elif key == "enter":
                row = app.current()
                if row:
                    reply = call("agent.focus", {"target": row.pane_id})
                    if "error" in reply:
                        reply = call("pane.focus", {"pane_id": row.pane_id})
                    if "error" in reply:
                        app.say(reply["error"].get("message", "focus failed"), "red")
                    else:
                        return 0          # the user asked to be somewhere else
            elif key == "x":
                if app.current():
                    app.mode = "confirm"
            elif key == "R":
                if app.finished():
                    app.mode = "confirm_bulk"
                else:
                    app.say("nothing finished to reap", "overlay1", 2.0)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write("\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
    return 0


def demo(mode="list"):
    app = App()
    if mode == "confirm":
        app.mode = "confirm"
    elif mode == "bulk":
        app.mode = "confirm_bulk"
    try:
        w, h = os.get_terminal_size()
        w, h = min(w, 118), min(h, 26)
    except OSError:
        w, h = 110, 24
    sys.stdout.write("\n".join(app.frame(w, h)) + "\n")


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "--json":
        rows, err = collect()
        print(json.dumps({"error": err, "agents": [r.as_dict() for r in rows]}, indent=2))
    elif arg == "--finished":
        rows, err = collect()
        done = [r for r in rows if r.finished()]
        if err:
            print("error: %s" % err)
        for r in done:
            print("%-10s %-18s %-22s %s" % (r.status, r.label, r.workspace, r.pane_id))
        print("%d of %d agents are finished and safe to close" % (len(done), len(rows)))
    elif arg == "--demo":
        demo(sys.argv[2] if len(sys.argv) > 2 else "list")
    else:
        sys.exit(run() or 0)

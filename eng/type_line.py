"""An answer_send command: types one of the member's fixed lines (next, save, /clear) into its own pane.
Use: python3 type_line.py --dir TEAM_FOLDER --from MEMBER [--prompt P]     (eng puts the line on stdin)
Exit 0: typed. Otherwise one line that says why, and nothing was typed: 2 busy or a menu or text in the input line,
3 no quota, 4 no pane, 6 not an allowed fixed line."""
import argparse, os, re, sys

a = argparse.ArgumentParser()
a.add_argument("--dir", required=True)
a.add_argument("--from", dest="who", required=True)
a.add_argument("--prompt", default=None, help="what the input line starts with (default: Claude Code's)")
a = a.parse_args()
os.environ["ENG_DIR"] = a.dir
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import eng, loop, window


def stop(code, why):
    print(why)
    sys.exit(code)


cfg = loop.placed(eng.team())
m = cfg["members"].get(a.who) or stop(4, f"{a.who} is not a member")
pane = m.get("pane") or stop(4, cfg["lost"].get(a.who) or f"no pane has ENG_MEMBER={a.who}")
raw = sys.stdin.read().strip()
allowed = {loop.line(what, a.who) for what in (loop.NEXT, loop.SAVE, loop.CLEAR, loop.STOP, loop.LATER_CMD, loop.END_WAIT)}
text = next((line for line in allowed if line == raw), None)
if text is None:
    stop(6, "not the fixed next line")
if loop.is_agy(m):
    from agents import agy
    from views.cells import cells, clean

    if not m.get("send") or a.prompt != ">" or text not in (loop.line(loop.NEXT, a.who), loop.line(loop.STOP, a.who)):
        stop(6, "agy requires its configured send and prompt")
    if not loop.agy_ready(a.who, cfg, m):
        stop(2, "agy is not idle in its pinned pane")

    def snapshot():
        capture = window.tmux(cfg, "display-message", "-p", "-t", pane,
                              "#{cursor_y} #{cursor_x} #{pane_width} #{pane_in_mode} #{pane_dead} #{pane_current_command}",
                              ";", "capture-pane", "-p", "-t", pane)
        where, _, screen = (capture or "").partition("\n")
        y, x, width, mode, dead, command = where.split()
        if (mode, dead, command) != ("0", "0", "agy"):
            raise ValueError("agy foreground unavailable")
        return int(y), int(x), int(width), screen

    try:
        idle_y, idle_x, idle_width, screen = snapshot()
        idle = agy.observe(screen, idle_y, idle_x, 0)
        idle_footer = screen.split("\n")[idle_y + 2]
        hint = re.match(r" *\? for shortcuts {2,}(?=\S)", idle_footer, re.I)
        if idle.get("state") != "idle" or not idle.get("model") or not hint:
            raise ValueError("agy default idle footer unavailable")
    except (IndexError, ValueError, OSError):
        stop(2, "agy is not idle in its pinned pane")

    def before_enter():
        y, x, width, capture = snapshot()
        rows = capture.split("\n")
        top = next((i for i in range(min(y, len(rows)) - 1, -1, -1) if rows[i].startswith(window.RULE)), None)
        end = next((i for i in range(y + 1, len(rows)) if rows[i].startswith(window.RULE)), None)
        if top is None or end is None or end + 1 >= len(rows) or y != end - 1 or x != cells(clean(rows[y])):
            raise ValueError("agy echo unavailable")
        draft = rows[top + 1:end]
        if (not draft[0].startswith("> ") or any(not row.startswith("  ") for row in draft[1:])
                or "".join(row[2:] for row in draft) != text):
            raise ValueError("agy draft changed before Enter")

        # Only the exact echo can use the previous footer with its shortcut hint erased.
        bare_footer = " " * hint.end() + idle_footer[hint.end():]
        if width == idle_width == cells(clean(idle_footer)) and rows[end + 1] == bare_footer:
            rows[end + 1] = idle_footer
        cleaned = "\n".join(rows[:top + 1] + [">"] + rows[end:])
        seen = agy.observe(cleaned, top + 1, 2, 0)
        if seen != idle or not loop.agy_ready(a.who, cfg, m, idle=False):
            raise ValueError("agy is no longer idle")
else:
    before_enter = None
allow_shell_text = text in (loop.line(loop.LATER_CMD, a.who), loop.line(loop.END_WAIT, a.who))
if m.get("state"):
    s = loop.asked(m["state"])
    if s["state"] != "idle" and not (allow_shell_text and s["state"] == "shell"):
        stop(2, f"busy: {s['state']}")
    if s.get("quota") is not None and s["quota"] < 1:
        stop(3, "no quota")
if text == loop.line(loop.CLEAR, a.who) and m.get("state") and window.screen_timer(cfg, pane) is not None:
    stop(2, "timer running")
try:
    why = window.type_line(cfg, pane, text, before_enter=before_enter, prompt=a.prompt or window.PROMPT)
except (ValueError, OSError):
    stop(2, "agy changed before Enter")
if why:
    stop(2, why)
print("typed")

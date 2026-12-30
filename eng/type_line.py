"""An answer_send command: types one of the member's fixed lines (next, save, /clear) into its own pane.
Use: python3 type_line.py --dir TEAM_FOLDER --from MEMBER [--prompt P]     (eng puts the line on stdin)
Exit 0: typed. Otherwise one line that says why, and nothing was typed: 2 busy or a menu or text in the input line,
3 no quota, 4 no pane, 6 not an allowed fixed line."""
import argparse, os, sys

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
    if not m.get("send") or a.prompt != ">" or text not in (loop.line(loop.NEXT, a.who), loop.line(loop.STOP, a.who)):
        stop(6, "agy requires its configured send and prompt")
    if not loop.agy_ready(a.who, cfg, m):
        stop(2, "agy is not idle in its pinned pane")

    def before_enter():
        # Check the same foreground and frame again with our fixed line removed from the capture.
        if not loop.agy_ready(a.who, cfg, m, idle=False) or window.input_line(cfg, pane, ">") != "".join(text.split()):
            raise ValueError("agy changed before Enter")
        where = window.tmux(cfg, "display-message", "-p", "-t", pane, "#{cursor_y} #{cursor_x} #{pane_in_mode}")
        capture = window.tmux(cfg, "capture-pane", "-p", "-t", pane)
        if not where or capture is None:
            raise ValueError("agy capture unavailable")
        y, x, mode = map(int, where.split())
        rows = capture.splitlines()
        top = next((i for i in range(min(y, len(rows)) - 1, -1, -1) if rows[i].startswith(window.RULE)), None)
        end = next((i for i in range(y + 1, len(rows)) if rows[i].startswith(window.RULE)), None)
        if top is None or end is None:
            raise ValueError("agy frame unavailable")
        from agents import agy
        cleaned = "\n".join(rows[:top + 1] + [">"] + rows[end:])
        if agy.observe(cleaned, top + 1, 2, mode).get("state") != "idle" or not loop.agy_ready(a.who, cfg, m, idle=False):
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

"""An answer_send command: types the member's fixed next line into its own pane, and never clears the context.
Use: python3 type_line.py --dir TEAM_FOLDER --from MEMBER [--prompt P]     (eng puts the line on stdin)
Exit 0: typed. Otherwise one line that says why, and nothing was typed: 2 busy or a menu or text in the input line,
3 no quota, 4 no pane, 6 not the fixed line."""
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


cfg = eng.team()
m = cfg["members"].get(a.who) or stop(4, f"{a.who} is not a member")
pane = m.get("pane") or stop(4, f"{a.who} has no pane in the team file")
text = sys.stdin.read().strip()
if text != loop.line(loop.NEXT, a.who):
    stop(6, "not the fixed next line")
if m.get("state"):
    s = loop.asked(m["state"])
    if s["state"] != "idle":
        stop(2, f"busy: {s['state']}")
    if s.get("quota") is not None and s["quota"] < 1:
        stop(3, "no quota")
why = window.type_line(cfg, pane, text, prompt=a.prompt or window.PROMPT)
if why:
    stop(2, why)
print("typed")

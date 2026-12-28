"""A made-up Claude Code session for a tmux pane: python3 fake_member.py NAME. It draws the input line, keeps the session's files
under $HOME/.claude, and appends each line that it gets to $HOME/NAME.got. It does not reproduce: colours other than the hint's,
long lines that wrap at words, and how long a real clear takes. The file $HOME/NAME.how says how it behaves:
dialog: a menu instead of an input line. deaf: Enter does nothing. slip: it adds a letter to what is typed."""
import json, os, sys, termios, time, tty, uuid

name, home = sys.argv[1], os.environ["HOME"]
base = os.path.join(home, ".claude"); os.makedirs(os.path.join(base, "projects/x"), exist_ok=True); os.makedirs(os.path.join(base, "sessions"), exist_ok=True)
s = dict(pid=os.getpid(), sessionId=str(uuid.uuid4()), status="idle", statusUpdatedAt=int(time.time() * 1000), name="its-old-name")
text = os.environ.get("DRAFT", "")


def how():
    try:
        with open(os.path.join(home, name + ".how")) as f: return f.read()
    except OSError: return ""


def keep(**new):
    s.update(new); file = os.path.join(base, "sessions", f"{os.getpid()}.json")
    with open(file + ".new", "w") as f: json.dump(s, f)
    os.replace(file + ".new", file)


def record(kind, content, **more):
    now = time.time(); at = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now * 1000) % 1000:03}Z"
    with open(os.path.join(base, "projects/x", s["sessionId"] + ".jsonl"), "a") as f:
        f.write(json.dumps({"type": kind, "timestamp": at, "message": {"content": content, **more}}) + "\n")


def draw():
    rule = "─" * os.get_terminal_size().columns
    if "dialog" in how(): sys.stdout.write(f"\x1b[2J\x1b[H{rule}\r\n Do you want this?\r\n ❯ 1. Yes\r\n   2. No\r\n")
    else: sys.stdout.write(f"\x1b[2J\x1b[Hhello\r\n{rule}\r\n❯\xa0\x1b7{text or chr(27) + '[2mTry this' + chr(27) + '[0m'}{chr(27) + '7' if text else ''}\r\n{rule}\r\n  status\x1b8")
    sys.stdout.flush()


tty.setraw(0); termios.tcflush(0, termios.TCIFLUSH); keep(); draw()
while True:
    for c in os.read(0, 1000).decode():
        if c != "\r": text += c + ("x" if "slip" in how() else ""); continue
        if "deaf" in how(): continue
        with open(os.path.join(home, name + ".got"), "a") as f: f.write(text + "\n")
        if text.startswith("/rename "): keep(name=text.split()[1])
        elif text == "/clear": keep(sessionId=str(uuid.uuid4()))
        else: keep(status="busy", statusUpdatedAt=int(time.time() * 1000))
        if text[0] != "/" or text == "/clear": record("user", text)
        if text[0] != "/":
            record("assistant", [], usage={"input_tokens": 200_000}); time.sleep(0.3)
            keep(status="idle", statusUpdatedAt=int(time.time() * 1000))
        text = ""
    draw()

"""A made-up session for a tmux pane: python3 fake_member.py NAME [--external].
Default mode mimics Claude Code ($HOME/.claude, input line, $HOME/NAME.got).
--external mimics an external tool with a status file ($HOME/NAME.state: STATE TOKENS QUOTA) that clears to
idle 0 on /clear and runs 'Run: ...' lines, reading the job file and report command from line 1 of the output.
The file $HOME/NAME.how says how it behaves:
SOCKET in the environment: it takes messages there and records them, unless it is mute.
dialog: a menu instead of an input line. deaf: Enter does nothing. slip: it adds a letter to what is typed.
hold-clear: publish the replacement session as busy until the flag is removed."""
import json, os, re, shlex, socket, subprocess, sys, termios, threading, time, tty, uuid

name, home = sys.argv[1], os.environ["HOME"]
external = "--external" in sys.argv[2:]
base = os.path.join(home, ".claude")
if not external:
    os.makedirs(os.path.join(base, "projects/x"), exist_ok=True)
    os.makedirs(os.path.join(base, "sessions"), exist_ok=True)
def how():
    try:
        with open(os.path.join(home, name + ".how")) as f: return f.read()
    except OSError: return ""


s = dict(pid=os.getpid(), sessionId=str(uuid.uuid4()),
         status="busy" if "busy" in how() else "idle",
         statusUpdatedAt=int(os.environ.get("STATUS_AT", str(int(time.time() * 1000)))),
         name=os.environ.get("SESSION_NAME", "its-old-name"))
if os.environ.get("SOCKET"):
    s.update(messagingSocketPath=os.environ["SOCKET"], peerProtocol=1)
ext = dict(state="idle", tokens=int(os.environ.get("TOKENS", "0")), quota=os.environ.get("QUOTA", "90.0"))
text = os.environ.get("DRAFT", "")
detail = os.environ.get("DETAIL", "")


def keep(**new):
    if external:
        ext.update(new); file = os.path.join(home, name + ".state")
        with open(file + ".new", "w") as f: f.write(f"{ext['state']} {ext['tokens']} {ext['quota']}\n")
        os.replace(file + ".new", file); return
    s.update(new); file = os.path.join(base, "sessions", f"{os.getpid()}.json")
    with open(file + ".new", "w") as f: json.dump(s, f)
    os.replace(file + ".new", file)


def record(kind, content, **more):
    now = time.time(); at = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now * 1000) % 1000:03}Z"
    with open(os.path.join(base, "projects/x", s["sessionId"] + ".jsonl"), "a") as f:
        f.write(json.dumps({"type": kind, "timestamp": at, "message": {"content": content, **more}}) + "\n")


def messages():
    os.makedirs(os.path.dirname(s["messagingSocketPath"]), 0o700, exist_ok=True)
    server = socket.socket(socket.AF_UNIX); server.bind(s["messagingSocketPath"])
    os.chmod(s["messagingSocketPath"], 0o600); server.listen()
    while True:
        link = server.accept()[0]
        with link, link.makefile() as f: rows = f.readlines()
        for row in rows:
            with open(os.path.join(home, name + ".socket"), "a") as f: f.write(json.loads(row)["message"]["content"] + "\n")
            if "mute" in how(): continue
            with open(os.path.join(base, "projects/x", s["sessionId"] + ".jsonl"), "a") as f:
                f.write(json.dumps({"type": "queue-operation", "operation": "enqueue", "content": json.loads(row)["message"]["content"]}) + "\n")


def draw():
    rule = "─" * os.get_terminal_size().columns
    if detail:
        footer = "Showing detailed transcript · ctrl+o to toggle"
        rows = ["Earlier status", "Conversation"]
        if detail == "near": footer += " this"
        if detail == "approval": rows += ["Do you want to proceed?", " ❯ 1. Yes", "   2. No"]
        if detail == "interrupt": rows.append("Running (esc to interrupt)")
        if detail == "draft": rows += [rule, "❯ visible draft", rule]
        rows.append(footer)
        if detail == "history": rows.append("Ordinary status")
        cursor = 2 if detail == "cursor" else len(rows)
        sys.stdout.write("\x1b[2J\x1b[H" + "\r\n".join(rows) + f"\x1b[{cursor};1H")
    elif "dialog" in how(): sys.stdout.write(f"\x1b[2J\x1b[H{rule}\r\n Do you want this?\r\n ❯ 1. Yes\r\n   2. No\r\n")
    else: sys.stdout.write(f"\x1b[2J\x1b[Hhello\r\n{rule}\r\n❯\xa0\x1b7{text or chr(27) + '[2mTry this' + chr(27) + '[0m'}{chr(27) + '7' if text else ''}\r\n{rule}\r\n  status\x1b8")
    sys.stdout.flush()


def run_external(line):
    if line == "/clear":
        if "noclear" in how(): return
        keep(state="busy"); time.sleep(float(os.environ.get("CLEAR_SEC", "0.1"))); keep(state="idle", tokens=0); return
    keep(state="busy")
    if line.startswith("Run: "):
        r = subprocess.run(shlex.split(line[5:]), capture_output=True, text=True, timeout=20)
        first = r.stdout.splitlines()[0] if r.stdout.splitlines() else ""
        m = re.match(r"^Read (\S+) and report with: (.+)$", first)
        if m:
            job_path, rep = m.group(1), m.group(2)
            with open(job_path, encoding="utf-8") as jf: job_text = jf.read().strip()
            rep_file = os.path.join(home, f"{name}-rep-{uuid.uuid4().hex[:6]}.md")
            with open(rep_file, "w", encoding="utf-8") as rf: rf.write(f"done: {job_text}\n")
            cmd = rep.replace('"<one line>"', f'"finished {os.path.basename(job_path)}"').replace("<report file>", shlex.quote(rep_file))
            subprocess.run(shlex.split(cmd), capture_output=True, text=True, timeout=20)
    time.sleep(0.05)
    keep(state="idle", tokens=50_000)


if s.get("messagingSocketPath"): threading.Thread(target=messages, daemon=True).start(); time.sleep(0.1)
tty.setraw(0); termios.tcflush(0, termios.TCIFLUSH); keep(); draw()
while True:
    for c in os.read(0, 1000).decode():
        if c == "\x0f" and os.environ.get("DETAIL"):
            with open(os.path.join(home, name + ".toggles"), "a") as f: f.write("toggle\n")
            if detail == "session-after": keep(sessionId=str(uuid.uuid4()))
            if detail == "draft-after": text = "existing draft"
            if detail != "persistent": detail = ""
            draw()
            continue
        if c != "\r": text += c + ("x" if "slip" in how() else ""); continue
        if "deaf" in how(): continue
        with open(os.path.join(home, name + ".got"), "a") as f: f.write(text + "\n")
        if external:
            run_external(text)
        else:
            if text.startswith("/rename "): keep(name=text.split()[1])
            elif text == "/clear":
                s["sessionId"] = str(uuid.uuid4())
                if "hold-clear" in how():
                    keep(status="busy")
                    deadline = time.monotonic() + 20
                    while "hold-clear" in how() and time.monotonic() < deadline:
                        time.sleep(0.05)
                record("user", text)
                keep(status="idle", statusUpdatedAt=int(time.time() * 1000))
            elif text == "/compact":
                try:
                    with open(os.path.join(base, "sessions", f"{os.getpid()}.json")) as sf:
                        prev = json.load(sf).get("status", s["status"])
                except (OSError, ValueError):
                    prev = s["status"]
                keep(status="busy", statusUpdatedAt=int(time.time() * 1000))
                now = time.time(); at = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now * 1000) % 1000:03}Z"
                with open(os.path.join(base, "projects/x", s["sessionId"] + ".jsonl"), "a") as f:
                    f.write(json.dumps({"type": "system", "subtype": "compact_boundary", "timestamp": at,
                                        "compactMetadata": {"trigger": "manual", "preTokens": 200_000, "postTokens": 20_000}}) + "\n")
                    f.write(json.dumps({"type": "user", "isCompactSummary": True, "timestamp": at,
                                        "message": {"content": "This session is being continued from a previous conversation."}}) + "\n")
                    f.write(json.dumps({"type": "user", "timestamp": at,
                                        "message": {"content": "<command-name>/compact</command-name>\n<command-message>compact</command-message>"}}) + "\n")
                    f.write(json.dumps({"type": "user", "timestamp": at,
                                        "message": {"content": "<local-command-stdout>Compacted</local-command-stdout>"}}) + "\n")
                time.sleep(0.1)
                keep(status=prev, statusUpdatedAt=int(time.time() * 1000))
            else: keep(status="busy", statusUpdatedAt=int(time.time() * 1000))
            if text[0] != "/":
                record("user", text)
                record("assistant", [], usage={"input_tokens": int(os.environ.get("CLAUDE_TOKENS", "200000"))}); time.sleep(0.3)
                keep(status="busy" if "busy" in how() else "idle", statusUpdatedAt=int(time.time() * 1000))
        text = ""
    draw()

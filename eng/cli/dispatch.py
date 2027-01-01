"""CLI identity, command dispatch and main entry point."""
import os
import signal
import sys

from agents import terminal
from domain.errors import No
from engine import review
from store.db import DatabaseError
from . import batch, remote
from . import chat as chat_cli


def me(b, given):
    def here():
        """Who sits in the pane that this command comes from."""
        if not os.path.exists(os.path.join(b.folder(), "team.json")):
            return None
        cfg = b.team()
        pane = terminal.current_pane(cfg)
        if not pane:
            return None
        cfg = b.placed(cfg)
        panes = {m["pane"]: n for n, m in cfg["members"].items() if m.get("pane")}
        panes.update({p: n for n, p in cfg["meta"].get("lead_panes", {}).items()})
        return panes.get(pane)
    who = b.whose(given, here) if given else here()
    if not who:
        raise No("who are you? Add --from NAME")
    return who


def basic(b, cmd, who, a):
    if cmd == "init":
        return b.init()
    if cmd == "plugin":
        cfg = b.team()
        item = next((p for p in cfg.get("machine_plugins", []) if p["name"] == a["name"]), None)
        if item is None:
            raise No("no such configured machine plugin")
        result = b.plugin_run(b.folder(), item["name"], list(cfg.get("machines", {})), b.now(), item.get("timeout", 2))
        if not result["ok"]:
            raise No(result["error"])
        return b.as_json(result)
    if cmd == "show":
        return b.show(a["task"])
    if cmd == "stats":
        return b.stats(a["hours"])


def view(b, cmd, who, a):
    if cmd == "start":
        return b.start_team(who)
    if cmd == "run":
        try:
            if a["rounds"] is not None:
                with b.beside():
                    return b.loop_run(a["rounds"])
            if a["stop"]:
                b.team()
                return b.request_stop(b.folder())
            try:
                b.team()
                asked = b.supervisor_run(b.folder(), b.program(), b.beside)
            except Exception as e:
                b.run_failed(b.folder(), e)
                raise
            if asked == signal.SIGINT:
                print("aem run interrupted", file=sys.stderr)
        except KeyboardInterrupt:
            print("aem run interrupted", file=sys.stderr)
            raise SystemExit(130) from None
        return
    if cmd == "dash":
        return b.watch()
    if cmd == "status":
        if a["last"] is not None:
            return b.last_rounds(a["last"])
        return b.as_json(b.status()) if a["json"] else b.screen(b.status())
    if cmd == "config":
        if not a["file"]:
            return b.as_json(b.team())
        if not who and os.path.exists(os.path.join(b.folder(), "team.json")):
            who = b.me(None)
        with open(0 if a["file"] == "-" else a["file"], encoding="utf-8") as f:
            return b.config(who, f.read())


def work(b, cmd, who, a):
    if cmd in ("schedule", "job", "monitor"):
        return b.terminal_text(b.timed_run(cmd, who, a, b.team(), b.data))
    if cmd == "next":
        return b.next_task(who, a["task"])
    if cmd == "report":
        return b.report(who, a["task"], a["state"], a["line"], a["file"], a["keep"], a["escalate"], a["no_compact"])
    if cmd == "answer":
        return b.answer(who, a["task"], a["line"], a["file"], to=a["to"])
    if cmd == "team":
        if a["what"] == "integrate":
            if any(a.get(k) is not None for k in ("file", "count", "model", "agent", "loop_pane")):
                raise No("aem team integrate takes only --apply and --restore")
            return b.team_integrate(who, a["apply"], a["restore"])
        if a.get("restore"):
            raise No("--restore is only for aem team integrate")
        if a["what"] == "recover":
            if not a["file"] or any(a.get(k) is not None for k in ("count", "model", "agent", "loop_pane")):
                raise No("aem team recover needs MEMBER [--apply]")
            return b.team_recover(who, a["file"], a["apply"])
        if a["what"] == "add":
            if not a["file"] or not a["agent"] or not a["model"] or a["count"] is not None or a["loop_pane"] is not None:
                raise No("aem team add needs MEMBER --agent ASSISTANT --model MODEL [--apply]")
            return b.team_add(who, a["file"], a["agent"], a["model"], a["apply"], lead_pane=a["lead_pane"])
        if a["what"] == "set":
            if a["file"] or a["count"] is None or not a["model"] or a["loop_pane"]:
                raise No("aem team set needs --count N and --model MODEL, and no FILE")
            return b.team_set(who, a["count"], a["model"], a["agent"], a["apply"])
        if a.get("agent") or a.get("model") or a.get("count") is not None:
            raise No("--count is for team set. Use --model and --agent with team set or add.")
        if a["what"] == "reshuffle":
            if a["file"]:
                raise No("aem team reshuffle takes no FILE")
            return b.team_reshuffle(who, a["apply"], a["loop_pane"])
        if a.get("apply") or a.get("loop_pane"):
            raise No("--loop-pane is only for aem team reshuffle. Use --apply with team reshuffle, set, or add.")
        if a["what"] == "back":
            return b.team_back(who)
        if not a["file"]:
            raise No(f"aem team {a['what']} needs a FILE, - is stdin")
        with open(0 if a["file"] == "-" else a["file"], encoding="utf-8") as f:
            if a["what"] not in ("plan", "apply"):
                raise AttributeError(f"module 'shuffle' has no attribute {a['what']!r}")
            return (b.team_plan if a["what"] == "plan" else b.team_apply)(who, f.read())


def resource(b, cmd, who, a):
    if cmd == "take":
        return b.take(who, a["machine"], a["task"], a["until"])
    if cmd == "until":
        return b.until(who, a["task"], a["file"], a["match"], a["by"], a["no_compact"],
                       fail_marker=a.get("fail_marker"), stall_after=a.get("stall_after"))
    if cmd == "open":
        return b.open_task(who, a["task"])
    if cmd == "free":
        if a["why"] is not None:
            if a["force"]:
                raise No("--force is only for freeing a machine")
            try:
                no = b.whole(a["what"])
            except ValueError:
                if a["what"] in b.team().get("machines", {}):
                    raise No(f"to free this machine, use {b.free_hint(who, [a['what']])}") from None
                raise No(f"not a task number: {a['what']}") from None
            return b.free_task(who, no, a["why"])
        if a["what"].isdigit() and a["what"] not in b.team().get("machines", {}):
            cfg = b.team()
            with b.data() as db:
                t = b.task_owner(db, a["what"])
                machines = b.held(db, t["id"]) if t and (who in cfg["meta"]["lead"] or t["member"] == who) else []
            hint = f". To free its machines: {b.free_hint(who, machines)}" if machines else ""
            raise No('aem free TASK "WHY" needs a reason' + hint)
        return b.free(who, a["what"], a["force"])


def member(b, cmd, who, a):
    if cmd == "out":
        return b.out(who, a["member"], a["why"].strip(), keep_context=a["keep_context"])
    if cmd == "idle-ok":
        return b.idle_ok(who, a["member"], a["until"], a["why"], a["off"])
    if cmd == "idle-confirm":
        return b.idle_confirm(who, a["ident"])
    if cmd == "hold-machine":
        return b.hold_machine(who, a["machine"], a["until"], a["why"], a["off"])
    if cmd == "compact":
        return b.compact(who)
    if cmd == "checkpoint":
        return b.checkpoint(who, a["member"])
    if cmd == "save":
        return b.save(who, a["file"])
    if cmd == "later":
        return b.later(who, a["task"], a["when"], a["file"])
    if cmd == "stop":
        return b.stop_msg(who)
    if cmd == "end-wait":
        return b.end_wait_msg(who)
    if cmd == "mode":
        return b.mode(who, a["mode"])
    if cmd == "wait":
        new = b.wait(who)
        text, shown = (b.as_json(new), new) if a["json"] else b.short(new)
        print(text, flush=True)
        return b.told(shown)
    if cmd == "notices":
        with b.notice_session(who):
            new = b.read_notices(who)
            if not new:
                return "[]" if a["json"] else b.nothing_new()
            text, shown = (b.as_json(new), new) if a["json"] else b.short(new)
            print(text, flush=True)
            return b.mark_read(shown)


def do(b, cmd, who, a):
    if cmd == "remote-dash":
        return b.watch(a["connector_folder"])
    folder = os.environ.get("ENG_DIR")
    if folder and remote.local(folder):
        return remote.worker(folder, who, cmd, a)
    if cmd == "remote":
        return b.remote(who, a["name"], a["settings"])
    if cmd == "remote-serve":
        return b.remote_answer(a["name"])
    if cmd == "remote-register":
        return remote.register(a["settings"])
    if cmd == "remote-gateway":
        return remote.gateway(a["settings"])
    if cmd == "remote-connect":
        return remote.dial(a["settings"], a["launch"], None if a["headless"] else b.watch)
    if cmd in ("init", "plugin", "show", "stats"):
        return basic(b, cmd, who, a)
    if cmd in ("start", "run", "dash", "status", "config"):
        return view(b, cmd, who, a)
    if cmd == "team" and a.get("lead_pane") is not None:
        if a["what"] != "add":
            raise No("--lead-pane is only for aem team add")
        if not who:
            raise No("--lead-pane needs --from LEAD")
        return work(b, cmd, who, a)
    who = b.me(who)
    if cmd in ("clear", "lead-save", "lead-restore", "lead-guard"):
        return b.lead_reset(cmd, who, a.get("file") or a.get("operation") or a.get("cancel"))
    if cmd == "resolve":
        return review.resolve(b.team, b.data, who, a["task"], a["close"], a["repair"])
    if cmd in ("schedule", "job", "monitor", "next", "report", "answer", "team"):
        return work(b, cmd, who, a)
    if cmd in ("chat", "inbox"):
        return chat_cli.run(b, cmd, who, a)
    if cmd in ("take", "until", "free", "open"):
        return resource(b, cmd, who, a)
    if cmd == "add" and "batch" in a:
        return batch.run(b, who, a["batch"])
    if cmd in ("out", "idle-ok", "idle-confirm", "hold-machine", "compact", "checkpoint", "save", "later", "stop", "end-wait", "mode", "wait", "notices"):
        return member(b, cmd, who, a)
    if a.get("only"):
        print("WARNING: --only can leave a task waiting. Consider --seniority instead.", file=sys.stderr)
    return b.change(who, a.pop("task", None), a)


def main(b, argv):
    p = b.parser()
    command = []
    if argv and argv[0] in ("job", "monitor", "schedule") and "--" in argv:
        index = argv.index("--")
        argv, command = argv[:index], argv[index + 1:]
    if argv and argv[0] in ("idle-ok", "hold-machine", "out", "later", "job") and "-h" not in argv and "--help" not in argv:
        a = {"cmd": argv[0], **vars(p.subcommands[argv[0]].parse_intermixed_args(argv[1:]))}
    elif batch.asked(argv):
        a = batch.parse(argv[1:])
    else:
        a = vars(p.parse_args(argv))
    cmd, who, where = a.pop("cmd"), a.pop("who"), a.pop("dir")
    if where:
        os.environ["ENG_DIR"] = where
    try:
        if command:
            a["argv"] = command
        text = b.do(cmd, who, a)
    except DatabaseError as e:
        sys.exit(f"NOT DONE: the database: {e}")
    except (No, OSError, UnicodeDecodeError) as e:
        sys.exit(f"NOT DONE: {e}")
    if text:
        print(text)

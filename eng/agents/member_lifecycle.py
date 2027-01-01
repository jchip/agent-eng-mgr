"""Local lifecycle operations driven by AEM's authorized roster and recovery records."""
import os
import signal
import subprocess

from domain.errors import No
from domain.values import FixedLine
from .session_delivery import CHANGED, Changed
from .terminal_launch import lifecycle


def local(cfg, who):
    member = cfg["members"].get(who)
    return (member is not None and "remote" not in member
            and not any(who in binding["members"] for binding in cfg.get("remotes", {}).values()))


def require(cfg, who, operation, pane=None):
    if not local(cfg, who):
        raise No(f"{operation} is unavailable for {who}: expected a local member")
    if operation != "add" and (not pane or cfg["members"][who].get("pane") != pane):
        raise No(f"{operation} cannot verify the configured pane for {who}")


class Lifecycle:
    """Only trusted AEM callers can request these operations. The caller holds its usual locks."""

    def inventory(self, window, cfg):
        return lifecycle(cfg, window).resize_rows()

    def detect(self, launch, cfg, who, pane):
        return local(cfg, who) and launch.owned(cfg, who, pane)

    def add(self, launch, cfg, who, session):
        require(cfg, who, "add")
        return launch.launch(cfg, who, session)

    def spawn(self, launch, cfg, who, session, args, initial, caller):
        require(cfg, who, "add")
        return launch._spawn(cfg, who, session, args, initial, caller=caller)

    def remove(self, launch, cfg, who, pane):
        require(cfg, who, "remove", pane)
        return launch.stop_owned(cfg, who, pane)

    def dead_pane(self, launch, cfg, who, pane):
        if not (pane and local(cfg, who)):
            return None
        row = launch._slot(cfg, launch.records(), who, pane)
        return row if row and row[6] == "1" else None

    def remove_dead(self, window, cfg, who, row):
        require(cfg, who, "remove", row[4])
        return lifecycle(cfg, window).remove_dead(row)

    def restart(self, launch, cfg, who, pane, replacement, *, integration=False):
        require(cfg, who, "restart", pane)
        if not local(replacement, who) or replacement["members"][who].get("pane", pane) != pane:
            raise No(f"invalid replacement pane or binding for {who}")
        if integration:
            return launch.restart_owned(cfg, who, pane, replacement, integration=True)
        return launch.restart_owned(cfg, who, pane, replacement)

    def resume_integration(self, launch, cfg, who, pane, state):
        require(cfg, who, "restart", pane)
        if launch.records() != state:
            raise No("the launch record changed before restarting")
        return launch.resume_integration(cfg, state, who, pane)

    def resume(self, launch, cfg, who, state, row, line, shell, *, preview=False, startup=False):
        if startup:
            if not local(cfg, who) or state["panes"].get(who, {}).get("pane") != row[4]:
                raise No("cannot verify the original member pane for startup")
        else:
            require(cfg, who, "restart", row[4])
        if launch.records() != state:
            raise No("the launch record changed before restarting")
        return launch._run(cfg, state, who, row, line, shell, preview=preview)

    def stop_for_resume(self, launch, cfg, who, pane, state):
        require(cfg, who, "restart", pane)
        if launch.records() != state or not launch.verified(cfg, state, who, pane, launch.panes(cfg)):
            raise No("the settings, launch records or process changed before the stop")
        record = state["panes"][who]
        if launch.process_started(record["pid"]) != record["birth"]:
            raise No("the member's process changed before the stop")
        os.kill(record["pid"], signal.SIGTERM)

    def labels(self, ops, cfg, pin):
        if not pin or ops.server() != pin:
            return
        windows, names = ops.windows(), {}
        for who, member in cfg["members"].items():
            pane = member.get("pane")
            if local(cfg, who) and pane in windows:
                names.setdefault(windows[pane][0], []).append((pane, member["name"]))
        for window, members in names.items():
            ops.rename(window, members, pin=pin)

    def rename_session(self, driver, cfg, who, seen, before_enter):
        member = cfg["members"][who]
        pane = member.get("pane")
        require(cfg, who, "rename", pane)
        pin = driver.server(cfg)
        fields = ("session", "pin", "_model_identity", "_continuation")

        def same_target():
            found = driver.look(member, driver.seats(cfg)) or {}
            return pin and driver.server(cfg) == pin and all(found.get(k) == seen.get(k) for k in fields)

        if not seen.get("session") or not same_target():
            return CHANGED

        def claim():
            if not same_target():
                raise Changed
            before_enter()

        line = FixedLine("rename", who, name=member["name"])
        return driver.type_line(cfg, pane, line, before_enter=claim, seen=seen)

    def add_in_shell(self, launch, window, cfg, state, member, args, here, who, lead_pane, row):
        require(cfg, member, "add")
        addition = state["additions"][member]
        repo, line = launch._program(cfg, member, args, addition["token"])
        title = cfg["members"][member]["name"]
        if row is None:
            spec = (state["session"], state["name"], title, repo)
            row = launch._new_window(cfg, here, spec, {member, title})
            if not launch.same_session(cfg, state, row):
                raise No("terminal session changed during launch")
            addition["waiting"] = dict(shell=launch._interactive(row), repo=repo, title=title, caller=here,
                                       lead=who, detached=bool(lead_pane), token=addition["token"], phase="waiting")
            launch.save(state)
        waiting = addition["waiting"]
        parent = waiting["shell"]
        driver = lifecycle(cfg, window)
        frame = None
        try:
            driver.verify_shell(row[4], repo, title)
            frame = launch._prompt(cfg, state, row, parent, driver, initial=True)
            # A crash from this point on must never cause a second submission.
            waiting["phase"] = "submitting"
            launch.save(state)
            launch._type(cfg, state, row, parent, driver, line, frame)
        except (No, OSError, subprocess.SubprocessError) as exc:
            if isinstance(exc, launch.PromptTimeout) and waiting["phase"] == "waiting":
                waiting["phase"] = "retry"
                launch.save(state)
                raise No(f"{exc} in {row[4]}. To retry, repeat the same command") from None
            waiting["phase"] = "failed"
            removed = _cleanup(launch, driver, cfg, state, row, waiting, frame)
            if removed:
                del state["additions"][member]
            launch.save(state)
            outcome = "removed the empty shell" if removed else "left the window for inspection"
            raise No(f"final launch failure in {row[4]}: {exc}. {outcome}") from None
        return launch._finish(cfg, state, member, row, parent, driver, line, frame[0], addition=True)


def _cleanup(launch, driver, cfg, state, row, waiting, frame):
    """Only before submission. Never wait for a draft or foreground job to disappear."""
    parent = waiting["shell"]
    try:
        driver.verify_shell(row[4], waiting["repo"], waiting["title"])
        if not launch.same_session(cfg, state, row) or launch.identity(row) != parent:
            return False
        before = frame or driver.prompt(row, parent, "")
        return (before and driver.prompt(row, parent, "") == before and launch.identity(row) == parent
                and driver.remove(row[4], before[1]))
    except (No, OSError, subprocess.SubprocessError):
        return False

"""Finite rounds, event scheduling and supervised worker progress."""

import fcntl
import os
import signal
import time
from functools import partial
from contextlib import closing, nullcontext

from domain.errors import No
from domain.notice import notice
from engine import supervisor
from engine.delivery_workers import DeliveryWorkers
from engine.progress import reporting, worker_pulse
from engine.event_queue import EventQueue, PROBE_EVERY, TimedEvents
from engine.log_scans import LogScans
from engine.host_power import RoundClock
from store.db import DatabaseError
from store.state import value


def run_timed(runner_factory, data, team, scan_log, /, now, runner=None):
    runner = runner or runner_factory()
    if not runner.pending(now, scan_log):
        return
    with data() as db:
        live = value(db, "mode") == "live"
        runner.tick(db, team(), now, live)


def run(team, folder, runner_factory, run_events, check_loop_lock, one_round, run_timed, round_failed, /,
        rounds, every, *, lock=None, progress=None, service=nullcontext):
    """Until it is stopped, or for so many rounds. A round that fails is written down, and the next one comes."""
    team()
    with (lock if lock is not None else supervisor.team_lock(folder())) as active, service(active) as channel:
        runner = runner_factory()
        if rounds is None:
            return run_events(active, runner, every, progress, channel)
        next_round = 0
        for _ in range(rounds):
            time.sleep(max(0, next_round - time.monotonic()))
            next_round = time.monotonic() + every
            check_loop_lock(active)
            try:
                one_round()
                run_timed(time.time(), runner)
            except Exception as e:
                round_failed(e)
            if progress:
                progress()


def check_loop_lock(folder, /, lock):
    folder = folder()
    if os.path.isdir(folder) and not supervisor.same_lock(folder, lock.fileno()):
        raise No("loop.lock is another file now, so a second loop could run. This one ends")


def round_failed(log, /, error):
    text = f"{type(error).__name__}: {error}"
    for say in (lambda: log(time.time(), f"FAILED {text}"),
                lambda: print(time.strftime("%H:%M:%S"), "the round failed:", text, flush=True)):
        try:
            say()
        except (OSError, No):
            pass


def report_round_gap(clock, mono, report_gap, failed):
    clock.observe(time.time(), mono)
    try:
        clock.report(report_gap)
    except (OSError, No, DatabaseError) as error:
        failed(error)


def run_events(team, check_ttl, check_loop_lock, start_round, run_timed, round_failed, inhibitor, report_gap, /,
               lock, runner, every, progress, channel):
    queue, start = EventQueue(), time.monotonic()
    queue.set("probe", start)
    queue.set("round", start)
    clock = RoundClock(every)
    observation, apply, pending, runner.background = None, None, False, LogScans()
    with closing(inhibitor()) as awake, closing(TimedEvents(runner.folder, team, check_ttl)) as timed, \
            closing(DeliveryWorkers()) as delivery:
        pulse = partial(delivery.observation_pulse, worker_pulse())
        while True:
            event = delivery.wait(queue, observation, runner.background.unseen)
            check_loop_lock(lock)
            mono, finished = time.monotonic(), False
            try:
                if event == "round":
                    if observation is not None:
                        pending = True
                        continue
                    queue.set("round", mono + every)
                    report_round_gap(clock, mono, report_gap, round_failed)
                    observation, apply = start_round(channel, pulse, delivery)
                    if observation is None:
                        queue.sooner("probe", time.monotonic())
                elif event == "observed":
                    done, observation = observation, None
                    if pending:
                        pending = False
                        queue.set("round", mono)
                    queue.sooner("probe", mono)
                    apply(done.result())
                elif event == "scanned":
                    runner.background.acknowledge()
                    queue.sooner("timed", max(mono, timed.retry_after))
                elif event == "delivery":
                    finished = delivery.step()
                elif event == "probe":
                    queue.set("probe", mono + PROBE_EVERY)
                    awake.sync(timed.probe(queue, runner, mono, time.time()), mono)
                else:
                    timed.last_attempt = time.time()
                    run_timed(timed.last_attempt, runner)
                    timed.retry_after = 0
                    queue.sooner("probe", time.monotonic())
            except Exception as e:
                if event == "timed":
                    timed.retry_after = time.monotonic() + PROBE_EVERY
                round_failed(e)
            if progress and (finished or (observation is None and not delivery.active())):
                progress()


def engine_child(data, keep, run, /, lock_fd, beat, recovery, *, startup=None):
    """Run under the supervisor's inherited lock and report progress after each finished step."""
    def progress():
        nonlocal recovery
        pulse = b"."
        if recovery:
            key, reason = recovery
            now = time.time()
            when = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(now))
            try:
                with data() as db:
                    keep(db, [notice("LATER", "engine restart " + key, None, None,
                                     f"Engine restarted at {when}. {reason.capitalize()}.", "lead")], now)
            except (OSError, No, DatabaseError):
                pass  # keep trying until the notice commits
            else:
                recovery, pulse = None, b"R"
        os.write(beat, pulse)

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        with os.fdopen(lock_fd, "rb") as lock, reporting(progress, lambda: os.write(beat, b".")):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if startup and not recovery:    # a startup that hung or crashed must not do it again
                try:
                    startup()
                except Exception as e:
                    print("the startup check failed:", e, flush=True)
            run(lock=lock, progress=progress)
    except (KeyboardInterrupt, BrokenPipeError):
        return
    finally:
        os.close(beat)

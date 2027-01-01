"""Reconnect with the same backoff for either remote transport."""
import sys
import time

WAITS = (1, 2, 5, 10, 30, 60)


def retry(name, attempt, wait):
    failures = 0
    while True:
        welcomed, why = attempt()
        failures = 0 if welcomed else failures + 1
        pause = WAITS[min(failures, len(WAITS) - 1)]
        print(f"{time.strftime('%H:%M:%S')} {name}: {why}. Next try in {pause} s", file=sys.stderr, flush=True)
        wait(pause)

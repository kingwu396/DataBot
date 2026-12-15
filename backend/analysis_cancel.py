"""Cooperative cancellation for analysis work and its thread pools."""
from concurrent.futures import FIRST_COMPLETED, wait
from contextvars import ContextVar, copy_context
import time


class AnalysisCancelled(BaseException):
    """Unwind analysis without retrying it or treating it as a model failure."""


stop_event = ContextVar('analysis_stop_event', default=None)
POLL_SECONDS = 0.2


def check_cancelled():
    event = stop_event.get()
    if event is not None and event.is_set():
        raise AnalysisCancelled()


def submit(executor, fn, *args):
    return executor.submit(copy_context().run, fn, *args)


def wait_for_work(pending, deadline):
    event = stop_event.get()
    while True:
        check_cancelled()
        remaining = max(0, deadline - time.monotonic())
        timeout = min(remaining, POLL_SECONDS) if event is not None else remaining
        done, _ = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
        check_cancelled()
        if done or timeout == remaining:
            return done


def retry_delay(seconds):
    event = stop_event.get()
    if event is None:
        time.sleep(seconds)
    else:
        event.wait(seconds)
        check_cancelled()

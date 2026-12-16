"""Request-scoped authentication timings with fixed stage and error labels."""

from contextlib import contextmanager
from contextvars import ContextVar
import json
import logging
import sqlite3
from time import perf_counter
from uuid import uuid4


_timings = ContextVar("hsp_auth_timings", default=None)
logger = logging.getLogger("highschoolphysics.auth")


def sqlite_busy(error):
    code = getattr(error, "sqlite_errorcode", None)
    if code is not None:
        return (code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return isinstance(error, sqlite3.OperationalError) and str(error) in (
        "database is locked", "database table is locked",
    )


@contextmanager
def auth_request(route):
    data = {"request_id": uuid4().hex, "route": route, "stages": []}
    token = _timings.set(data)
    start = perf_counter()
    try:
        yield data
    finally:
        data["elapsed_ms"] = round((perf_counter() - start) * 1000, 1)
        _timings.reset(token)
        logger.info("auth %s", json.dumps(data, separators=(",", ":")))


@contextmanager
def auth_stage(name):
    data = _timings.get()
    if data is None:
        yield
        return
    start = perf_counter()
    outcome = "ok"
    try:
        yield
    except Exception as exc:
        outcome = "sqlite_busy" if sqlite_busy(exc) else "failed"
        raise
    finally:
        data["stages"].append([name, round((perf_counter() - start) * 1000, 1), outcome])


def auth_outcome(outcome):
    data = _timings.get()
    if data is not None:
        data["outcome"] = outcome

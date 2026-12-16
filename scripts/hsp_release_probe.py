"""Bound subprocess and local readiness stages of the update script."""

import json
import os
import signal
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def command(seconds, argv):
    with subprocess.Popen(argv, start_new_session=True) as process:
        try:
            return process.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            print("stage exceeded its time limit", file=sys.stderr)
            return 124


def ready(seconds, base, expected, legacy):
    url = urlsplit(base)
    if url.scheme != "http" or url.hostname not in ("127.0.0.1", "::1") or url.username:
        raise ValueError("readiness requires a loopback HTTP address")
    origin = f"{url.scheme}://{url.netloc}"
    opener = build_opener(ProxyHandler({}), NoRedirect())
    started = time.monotonic()
    deadline = started + seconds
    last = "socket_unavailable"
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            with opener.open(origin + "/readyz", timeout=min(remaining, 1)) as response:
                state = json.loads(response.read(4096))
                if state.get("status") == "ready" and state.get("revision") == expected:
                    print(f"[PASS] candidate ready elapsed_ms={(time.monotonic() - started) * 1000:.0f}")
                    return 0
                last = "revision_or_database_not_ready"
        except HTTPError as exc:
            last = f"http_{exc.code}"
            if exc.code == 404 and legacy:
                try:
                    with opener.open(origin + "/login", timeout=min(remaining, 1)) as response:
                        if response.status == 200:
                            print("[PASS] restored legacy /login HTTP 200")
                            return 0
                except OSError:
                    pass
        except OSError as exc:
            cause = exc.reason if isinstance(exc, URLError) else exc
            last = "socket_unavailable" if isinstance(cause, ConnectionRefusedError) else "connection_unavailable"
        except (ValueError, AttributeError):
            last = "invalid_readiness_response"
        time.sleep(min(max(0, deadline - time.monotonic()), 0.25))
    print(f"[FAIL] readiness deadline exceeded ({last})", file=sys.stderr)
    return 1


if __name__ == "__main__":
    mode, seconds, *args = sys.argv[1:]
    if mode == "command":
        raise SystemExit(command(float(seconds), args))
    if mode == "ready":
        base, expected, legacy = args
        raise SystemExit(ready(float(seconds), base, expected, legacy == "1"))
    raise SystemExit("unknown release stage")

"""Is IPv6 broken on this network? Windows tries a host's IPv6 address first
and blocking clients (httpx.get, urllib) wait out the whole connect timeout
before falling back to IPv4: 15 to 21 s per request when IPv6 is advertised
but dead. check() finds out, apply() makes this process skip IPv6 when it is.

Setting general.ip_version: "auto" = skip IPv6 only if the last check found it
broken; "ipv4" = always skip it. IPv6 stays on for the rest of the machine.

    python -m backend.netcheck
"""

import json
import socket
import time
from datetime import datetime, timezone

from paths import data

HOST, PORT, TIMEOUT_S = "api.spotify.com", 443, 2.0  # dual-stack, and the host that exposed this
_FILE = data("backend", "network.json")  # last result, shared by every ekko process
_real = socket.getaddrinfo
_memo: tuple[float, bool] = (-1e9, False)


def _try(family: int) -> tuple[bool, float | None]:
    """(host has an address of this family, seconds to connect). Seconds is None only on a
    timeout: an instant "unreachable" costs nothing, so it is not a stall."""
    try:
        addr = _real(HOST, PORT, family, socket.SOCK_STREAM)[0][4]
    except OSError:
        return False, None
    start = time.perf_counter()
    try:
        with socket.socket(family) as s:
            s.settimeout(TIMEOUT_S)
            s.connect(addr)
    except TimeoutError:
        return True, None
    except OSError:
        pass  # refused or unreachable at once
    return True, round(time.perf_counter() - start, 3)


def check() -> dict:
    """Connect over IPv6 and IPv4 to the same host. Broken = IPv6 times out while IPv4 connects.
    Takes up to 2 * TIMEOUT_S; saves the result for every process to read."""
    has6, v6 = _try(socket.AF_INET6)
    _, v4 = _try(socket.AF_INET)
    result = {"ipv6_broken": has6 and v6 is None and v4 is not None, "v6_s": v6, "v4_s": v4,
              "host": HOST, "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    _FILE.parent.mkdir(parents=True, exist_ok=True)
    _FILE.write_text(json.dumps(result), encoding="utf-8")
    return result


def last() -> dict | None:
    try:
        return json.loads(_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def ipv4_only() -> bool:
    """The setting plus the last check. Re-read every 10 s, so a settings edit or a new
    check takes effect without a restart, in every process."""
    global _memo
    if time.monotonic() - _memo[0] > 10:
        try:
            from backend.config import get

            mode = get("general").ip_version
            forced = mode == "ipv4" or (mode == "auto" and bool((last() or {}).get("ipv6_broken")))
        except Exception:  # noqa: BLE001 - settings unreadable: leave the network alone
            forced = False
        _memo = (time.monotonic(), forced)
    return _memo[1]


def _v4_first(host, port, family=0, *args, **kwargs):
    if family == 0 and ipv4_only():
        try:
            return _real(host, port, socket.AF_INET, *args, **kwargs)
        except socket.gaierror:  # an IPv6-only host: better than not connecting
            pass
    return _real(host, port, family, *args, **kwargs)


def apply() -> None:
    """Route this process's name lookups through ipv4_only(). Covers httpx, urllib and requests alike."""
    socket.getaddrinfo = _v4_first


def status() -> dict:
    from backend.config import get

    return {**(last() or {}), "checked": last() is not None, "ip_version": get("general").ip_version, "forcing_ipv4": ipv4_only()}


if __name__ == "__main__":
    print(check())

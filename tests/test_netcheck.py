"""IPv6 detector, the IPv4 override and the /api/network route, no network."""
import socket

import pytest

from backend import netcheck
from tests.conftest import AUTH


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    monkeypatch.setattr(netcheck, "_FILE", tmp_path / "network.json")
    monkeypatch.setattr(netcheck, "_memo", (-1e9, False))


def _tries(v6, v4):
    return lambda fam: v6 if fam == socket.AF_INET6 else v4


@pytest.mark.parametrize("v6, v4, broken", [
    ((True, None), (True, 0.05), True),     # IPv6 advertised, dead
    ((True, 0.04), (True, 0.05), False),    # both fine
    ((False, None), (True, 0.05), False),   # no IPv6 address at all
    ((True, None), (True, None), False),    # offline: not an IPv6 problem
])
def test_check(monkeypatch, v6, v4, broken):
    monkeypatch.setattr(netcheck, "_try", _tries(v6, v4))
    assert netcheck.check()["ipv6_broken"] is broken
    assert netcheck.last()["ipv6_broken"] is broken


def test_override_only_when_broken(monkeypatch):
    seen = []
    monkeypatch.setattr(netcheck, "_real", lambda h, p, fam=0, *a, **k: seen.append(fam) or [(fam,)])
    netcheck._v4_first("x", 443)
    assert seen[-1] == 0  # nothing known: untouched
    monkeypatch.setattr(netcheck, "_try", _tries((True, None), (True, 0.05)))
    netcheck.check()
    monkeypatch.setattr(netcheck, "_memo", (-1e9, False))  # the 10 s re-read
    netcheck._v4_first("x", 443)
    assert seen[-1] == socket.AF_INET
    netcheck._v4_first("x", 443, socket.AF_INET6)
    assert seen[-1] == socket.AF_INET6  # an explicit family is respected


def test_route_and_setting(client):
    body = client.get("/api/network", headers=AUTH).json()
    assert body["ip_version"] == "auto" and body["forcing_ipv4"] is False
    assert client.patch("/api/settings/general", json={"ip_version": "ipv4"}, headers=AUTH).status_code == 200
    netcheck._memo = (-1e9, False)
    assert client.get("/api/network", headers=AUTH).json()["forcing_ipv4"] is True
    assert client.patch("/api/settings/general", json={"ip_version": "nope"}, headers=AUTH).status_code == 422

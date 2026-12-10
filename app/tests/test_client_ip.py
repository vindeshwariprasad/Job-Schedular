"""utils.client_ip: which address counts as "the client" for rate limits and the audit log."""

from types import SimpleNamespace

import pytest
from utils.client_ip import client_ip


def req(xff: str | None = None, peer: str | None = "172.18.0.5"):
    headers = {"X-Forwarded-For": xff} if xff is not None else {}
    return SimpleNamespace(client=SimpleNamespace(host=peer) if peer else None, headers=headers)


@pytest.mark.parametrize(("xff", "trusted", "expected"), [
    (None, 0, "172.18.0.5"),                              # no proxy: TCP peer
    ("203.0.113.7", 0, "172.18.0.5"),                     # header ignored when no proxy is trusted
    ("203.0.113.7", 1, "203.0.113.7"),                    # nginx appended the client
    ("1.2.3.4, 203.0.113.7", 1, "203.0.113.7"),           # forged prefix ignored
    ("1.2.3.4, 203.0.113.7, 10.0.0.2", 2, "203.0.113.7"),  # LB -> nginx: the LB's entry
    ("203.0.113.7", 2, "172.18.0.5"),                     # fewer entries than proxies: not via our proxies
    ("", 1, "172.18.0.5"),                                # empty header
    (" 203.0.113.7 ,", 1, "203.0.113.7"),                 # whitespace / trailing comma
])
def test_client_ip(xff, trusted, expected):
    assert client_ip(req(xff), trusted) == expected


def test_no_peer():
    assert client_ip(req(None, peer=None), 0) is None


def test_reads_config_by_default(monkeypatch):
    import config
    monkeypatch.setattr(config, "TRUSTED_PROXY_COUNT", 1)
    assert client_ip(req("1.2.3.4, 203.0.113.7")) == "203.0.113.7"

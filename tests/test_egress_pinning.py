"""S-UP-09: the outbound connection is pinned to the address that was vetted.

The guard resolved a hostname once and then handed the *name* to urllib, which
resolved it again — a rebinding host could pass the check and connect to a loopback
or metadata address with the request's Authorization header. These tests pin the
transport behaviour: TCP goes to the literal vetted IP, TLS still verifies the
original hostname, and the opener disables environment proxies (a proxy would
resolve on its own side, bypassing the pin).
"""

from __future__ import annotations

import ssl
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from updatepilot import egress

PUBLIC_IP = "93.184.216.34"  # example.com, never contacted — only a literal here


class _FakeContext:
    # ``HTTPSConnection.__init__`` reads these to decide whether hostname checking
    # is on (Python 3.10 does it earlier than 3.12); a context missing them is not
    # a context. The real value is irrelevant — ``connect`` is stubbed.
    verify_mode = ssl.CERT_REQUIRED
    check_hostname = True
    post_handshake_auth = None

    def __init__(self) -> None:
        self.server_names: list[str | None] = []

    def wrap_socket(self, sock, server_hostname=None):
        self.server_names.append(server_hostname)
        return ("tls", sock)


def test_the_connection_dials_the_vetted_ip_and_validates_the_hostname(monkeypatch) -> None:
    dialed: list[tuple] = []

    def fake_create_connection(address, timeout=None, source_address=None):
        dialed.append(address)
        return "socket"

    monkeypatch.setattr(egress.socket, "create_connection", fake_create_connection)
    context = _FakeContext()
    connection = egress.pinned_connection_class(PUBLIC_IP, "api.example")(
        "api.example", 443, context=context
    )

    connection.connect()

    assert dialed == [(PUBLIC_IP, 443)]
    assert context.server_names == ["api.example"], "TLS must validate the name, not the IP"


def test_the_opener_has_no_environment_proxy(monkeypatch) -> None:
    captured: list[tuple] = []

    def fake_build(*handlers):
        captured.extend(handlers)
        return object()

    monkeypatch.setattr(egress.urllib.request, "build_opener", fake_build)
    egress.pinned_opener(PUBLIC_IP, "api.example")

    proxies = [h for h in captured if isinstance(h, urllib.request.ProxyHandler)]
    assert len(proxies) == 1
    assert proxies[0].proxies == {}, "an env proxy would resolve on its own side"

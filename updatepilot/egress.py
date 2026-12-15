"""Pinned-IP HTTPS transport for the two outbound guards.

The guards (model endpoint, registries) resolve a hostname once and refuse
non-public addresses. Handing the *name* to urllib afterwards resolves it a second
time, so a rebinding host can pass the check and then connect to 127.0.0.1 /
169.254.169.254 — with the request's ``Authorization`` header attached (S-UP-09).

This module keeps the connection pointed at the address that was vetted: TCP goes to
the literal IP, TLS still verifies the certificate against the original hostname
(SNI + ``server_hostname``), and proxies from the environment are disabled by the
callers — a proxy would tunnel to its own resolution, bypassing the pin.
"""

from __future__ import annotations

import http.client
import socket
import ssl
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect walks past the pre-flight check, so it is a failure, not a hop."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def pinned_connection_class(address: str, hostname: str) -> type[http.client.HTTPSConnection]:
    """An ``HTTPSConnection`` that dials ``address`` but validates ``hostname``."""

    class _PinnedHTTPSConnection(http.client.HTTPSConnection):
        # Set by http.client at runtime but absent from its type stubs.
        source_address: tuple[str, int] | None
        _context: ssl.SSLContext

        def connect(self) -> None:
            self.sock = socket.create_connection(
                (address, self.port), self.timeout, self.source_address
            )
            self.sock = self._context.wrap_socket(
                self.sock, server_hostname=hostname
            )

    return _PinnedHTTPSConnection


class PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    """``HTTPSHandler`` that hands urllib the pinned connection class."""

    def __init__(self, connection_class: type[http.client.HTTPSConnection]) -> None:
        super().__init__()
        self._connection_class = connection_class

    def https_open(self, req):
        return self.do_open(self._connection_class, req, context=self._context)


def pinned_opener(address: str, hostname: str) -> urllib.request.OpenerDirector:
    """Opener with the pin, no redirects and no environment proxy."""
    return urllib.request.build_opener(
        NoRedirect(),
        PinnedHTTPSHandler(pinned_connection_class(address, hostname)),
        urllib.request.ProxyHandler({}),
    )

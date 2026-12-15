"""Release notes are best-effort: a failed hostname pre-flight yields None.

Regression: the notes fetch let ``RegistryError`` (raised by the pre-flight on
DNS failure or a non-public address) escape its "None on any failure" contract.
The pre-flight itself runs for real here; only ``getaddrinfo`` is stubbed.
"""

from __future__ import annotations

import socket

import pytest

from updatepilot import registries


def _fail_dns(*_args, **_kwargs):
    raise socket.gaierror(-2, "name or service not known")


def _private_address(*_args, **_kwargs):
    return [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.5", 443)),
    ]


def test_release_notes_none_on_dns_failure(monkeypatch):
    monkeypatch.setattr(registries.socket, "getaddrinfo", _fail_dns)
    assert registries.github_latest_release_notes("octo/repo", None) is None


def test_release_notes_none_on_non_public_address(monkeypatch):
    monkeypatch.setattr(registries.socket, "getaddrinfo", _private_address)
    assert registries.github_latest_release_notes("octo/repo", None) is None


def test_action_lookup_still_raises_on_dns_failure(monkeypatch):
    # github_action_latest's contract is to surface failures as RegistryError.
    monkeypatch.setattr(registries.socket, "getaddrinfo", _fail_dns)
    with pytest.raises(registries.RegistryError):
        registries.github_action_latest("actions/checkout", None)

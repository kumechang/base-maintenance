from __future__ import annotations

import subprocess
import sys

import pytest

from base_sync import keychain

META = '''keychain: "/Users/x/Library/Keychains/login.keychain-db"
attributes:
    "acct"<blob>="shop@example.com"
    "svce"<blob>="base-sync-login"
'''


def _fake(returns):
    calls = []

    def run(args, capture_output=True, text=True):
        calls.append(args)
        out, rc = returns(args)
        return subprocess.CompletedProcess(args, rc, stdout=out, stderr="")

    return run, calls


@pytest.fixture(autouse=True)
def _mac(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")


def test_get_credentials_reads_account_then_password(monkeypatch):
    run, calls = _fake(lambda a: ("s3cret\n", 0) if "-w" in a else (META, 0))
    monkeypatch.setattr(keychain.subprocess, "run", run)
    assert keychain.get_credentials() == ("shop@example.com", "s3cret")
    assert calls[1][-3:] == ["-a", "shop@example.com", "-w"]


def test_get_credentials_returns_empty_when_missing(monkeypatch):
    run, _ = _fake(lambda a: ("", 44))
    monkeypatch.setattr(keychain.subprocess, "run", run)
    assert keychain.get_credentials() == ("", "")


def test_get_credentials_returns_empty_when_password_denied(monkeypatch):
    run, _ = _fake(lambda a: ("", 51) if "-w" in a else (META, 0))
    monkeypatch.setattr(keychain.subprocess, "run", run)
    assert keychain.get_credentials() == ("", "")


def test_get_credentials_empty_off_mac(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert keychain.get_credentials() == ("", "")


def test_set_credentials_never_puts_password_on_command_line(monkeypatch):
    seen = {}
    monkeypatch.setattr(keychain.subprocess, "call", lambda args: seen.setdefault("args", args) and 0)
    assert keychain.set_credentials("shop@example.com") == 0
    assert seen["args"][-1] == "-w"  # 値なし: security が端末で尋ねる

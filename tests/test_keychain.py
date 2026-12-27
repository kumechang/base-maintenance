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


def test_file_code_reader_reads_code_and_removes_file(tmp_path):
    from base_sync.mail import FileCodeReader, extract_code

    f = tmp_path / "code"
    f.write_text("123456\n")
    mail = FileCodeReader(str(f), timeout=2, interval=0.01).wait_for_login_mail(0)
    assert extract_code(mail.text) == "123456"
    assert not f.exists()


def test_file_code_reader_clear_drops_stale_code_and_times_out(tmp_path):
    from base_sync.mail import FileCodeReader, MailError

    f = tmp_path / "code"
    f.write_text("111111")
    r = FileCodeReader(str(f), timeout=0.1, interval=0.01)
    r.clear()
    with pytest.raises(MailError):
        r.wait_for_login_mail(0)

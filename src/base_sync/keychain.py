"""macOS キーチェーンに保存した BASE のログイン情報(メール/パスワード)を読む。

手元PCの `login-local` 専用。パスワードは Python 経由で受け渡さず、登録は `security` コマンドが
端末で直接尋ねる(コマンドラインや履歴、ログに値が残らない)。
"""
from __future__ import annotations

import re
import subprocess
import sys

SERVICE = "base-sync-login"

_ACCT_RE = re.compile(r'"acct"<blob>="((?:[^"\\]|\\.)*)"')


def _security(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["security", *args], capture_output=True, text=True)


def get_credentials(service: str = SERVICE) -> tuple[str, str]:
    """(メール, パスワード) を返す。macOS でない・未登録・拒否された場合は ("", "")。"""
    if sys.platform != "darwin":
        return "", ""
    try:
        meta = _security("find-generic-password", "-s", service)
        if meta.returncode != 0:
            return "", ""
        m = _ACCT_RE.search(meta.stdout)
        if not m:
            return "", ""
        email = m.group(1)
        pw = _security("find-generic-password", "-s", service, "-a", email, "-w")
        if pw.returncode != 0:
            return "", ""
        return email, pw.stdout.rstrip("\n")
    except FileNotFoundError:
        return "", ""


def set_credentials(email: str, service: str = SERVICE) -> int:
    """パスワードを `security` に端末で直接入力してもらい、キーチェーンに保存(上書き)する。"""
    if sys.platform != "darwin":
        print("macOS のキーチェーン専用です")
        return 2
    # -w を値なしで最後に置くと、security が端末でパスワードを(2回)尋ねる
    return subprocess.call(["security", "add-generic-password", "-U", "-s", service, "-a", email, "-w"])

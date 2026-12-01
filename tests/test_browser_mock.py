"""BASE の画面を模したモックサーバーで、ブラウザ操作の流れ(ログイン→差し替え→保存→再読込検証)を確認する。

実際の BASE 画面とは作りが違う可能性があるため、これは「コードの流れの確認」であり
本番画面での動作保証ではない(README 参照)。
"""
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

pytest.importorskip("playwright")

STORE = {"file": None, "logged_in": False}

LOGIN = """<form method=post action=/users/login><input id=mail type=email name=m>
<input id=pass type=password name=p><button type=submit>ログイン</button></form>"""

EDIT = """<h1>商品編集</h1>
<section><h2>商品画像</h2><input type=file accept="image/*" id=img></section>
<section><h2>デジタルコンテンツ</h2><input type=file id=dl>
<div id=cur>{cur}</div></section>
<script>
document.getElementById('dl').addEventListener('change', e => {{
  const f = e.target.files[0]; window._name = f.name;
  document.getElementById('cur').textContent = f.name + ' (未保存)';
}});
</script>
<button id=save onclick="fetch('/save?name='+encodeURIComponent(window._name||'')).then(()=>location.reload())">保存する</button>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body, code=200, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_POST(self):
        STORE["logged_in"] = True
        self._send("", 302, {"Location": "/"})

    def do_GET(self):
        if self.path.startswith("/users/login"):
            return self._send(LOGIN)
        if not STORE["logged_in"]:
            return self._send("", 302, {"Location": "/users/login"})
        if self.path.startswith("/save"):
            STORE["file"] = self.path.split("name=")[1]
            return self._send("ok")
        if self.path.startswith("/items/edit/"):
            from urllib.parse import unquote
            return self._send(EDIT.format(cur=unquote(STORE["file"] or "")))
        self._send("<h1>top</h1>")


@pytest.fixture()
def server(monkeypatch):
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("BASE_ADMIN_ORIGIN", f"http://127.0.0.1:{srv.server_port}")
    STORE.update(file=None, logged_in=False)
    yield
    srv.shutdown()


def test_replace_file_flow(server, tmp_path):
    import importlib
    from base_sync import base_client
    importlib.reload(base_client)  # ADMIN_ORIGIN を読み直す

    csv = tmp_path / "products.csv"
    csv.write_text("id,name\n1,x\n", encoding="utf-8")
    with base_client.browser_session() as page:
        c = base_client.BaseClient(page, tmp_path / "debug")
        c.ensure_login("a@example.com", "pw")
        c.replace_file("42", csv, "products.csv")
    assert STORE["file"] == "products.csv"


def test_save_not_reflected_is_detected(server, tmp_path, monkeypatch):
    import importlib
    from base_sync import base_client
    importlib.reload(base_client)
    csv = tmp_path / "x.csv"
    csv.write_text("a\n", encoding="utf-8")
    with base_client.browser_session() as page:
        c = base_client.BaseClient(page, tmp_path / "debug")
        c.ensure_login("a@example.com", "pw")
        monkeypatch.setattr(c, "_click_save", lambda: None)  # 保存し忘れ → 検証で失敗するはず
        with pytest.raises(base_client.BaseError):
            c.replace_file("42", csv, "x.csv")

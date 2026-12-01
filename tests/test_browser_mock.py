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

STORE = {"file": None, "logged_in": False, "created": None}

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


ADD = """<h1>商品登録</h1>
<input id=itemDetail_name placeholder=商品名>
<section><input type=file accept="image/*" id=img><span id=imgname></span></section>
<textarea id=itemDetail_detail></textarea>
<input id=itemDetail_price><input id=itemDetail_stock>
<label><input type=checkbox id=orderfirst>商品一覧の先頭に追加する</label>
<label><input type=radio name=display id=displaytrue0>公開</label>
<label><input type=radio name=display id=displayfalse1>非公開</label>
<section><h2>デジタルコンテンツ</h2><input type=file id=dl><div id=cur></div></section>
<label><input type=checkbox id=c1>Yahoo!ショッピング</label>
<label><input type=checkbox id=c2>au PAY マーケット</label>
<button id=reg>商品を登録</button>
<script>
let fname='', iname='';
document.getElementById('dl').addEventListener('change', e => { fname = e.target.files[0].name; document.getElementById('cur').textContent = fname; });
document.getElementById('img').addEventListener('change', e => { iname = e.target.files[0].name; });
document.getElementById('reg').addEventListener('click', async () => {
  const body = {name: itemDetail_name.value, detail: itemDetail_detail.value, price: itemDetail_price.value, stock: itemDetail_stock.value,
    display: displaytrue0.checked ? 'public' : (displayfalse1.checked ? 'private' : ''), cats: [c1.checked && 'Yahoo!ショッピング', c2.checked && 'au PAY マーケット'].filter(Boolean),
    file: fname, image: iname};
  await fetch('/create', {method: 'POST', body: JSON.stringify(body)});
  location.href = '/shop_admin/items/edit/777';
});
</script>"""

EDIT_NEW = """<h1>商品編集</h1><input id=itemDetail_name value="{name}"><input id=itemDetail_price value="{price}"><div id=cur>{file}</div>"""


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
        if self.path == "/create":
            import json
            n = int(self.headers.get("Content-Length", 0))
            STORE["created"] = json.loads(self.rfile.read(n).decode())
            return self._send("ok")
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
        if self.path.startswith("/shop_admin/items/add"):
            return self._send(ADD)
        if self.path.endswith("/edit/777") and STORE["created"]:
            c = STORE["created"]
            return self._send(EDIT_NEW.format(name=c["name"], price=c["price"], file=c["file"]))
        if "/items/edit/" in self.path:
            from urllib.parse import unquote
            return self._send(EDIT.format(cur=unquote(STORE["file"] or "")))
        self._send("<h1>top</h1>")


@pytest.fixture()
def server(monkeypatch):
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("BASE_ADMIN_ORIGIN", f"http://127.0.0.1:{srv.server_port}")
    STORE.update(file=None, logged_in=False, created=None)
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
        STORE["logged_in"] = True  # 保存済みセッションでログイン済みの状態を模す
        c.ensure_session()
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
        STORE["logged_in"] = True
        c.ensure_session()
        monkeypatch.setattr(c, "_click_save", lambda: None)  # 保存し忘れ → 検証で失敗するはず
        with pytest.raises(base_client.BaseError):
            c.replace_file("42", csv, "x.csv")


def test_expired_session_is_reported(server, tmp_path):
    import importlib
    from base_sync import base_client
    importlib.reload(base_client)
    with base_client.browser_session() as page:
        c = base_client.BaseClient(page, tmp_path / "debug")  # 未ログイン = セッション切れ
        with pytest.raises(base_client.SessionExpired):
            c.ensure_session()


def test_base_session_roundtrip_via_s3(server, tmp_path, monkeypatch):
    """S3 のセッションを取得 → 管理画面を開く → 更新したセッションを S3 に書き戻す。"""
    import importlib
    from base_sync import base_client, cli
    from tests.fakes import FakeS3
    importlib.reload(base_client)
    monkeypatch.setattr(cli, "BaseClient", base_client.BaseClient)
    monkeypatch.setattr(cli, "browser_session", base_client.browser_session)
    monkeypatch.setenv("S3_BUCKET", "b")
    monkeypatch.setenv("DEBUG_DIR", str(tmp_path / "debug"))

    s3 = FakeS3()
    # セッションが無い → 案内つきエラー
    with pytest.raises(cli.LoginError, match="login-local"):
        with cli.base_session(s3):
            pass

    s3.put(".base-sync/session.json", b'{"cookies": [], "origins": []}')
    STORE["logged_in"] = True
    with cli.base_session(s3) as client:
        assert client._logged_in()
    assert b"cookies" in s3.objs[".base-sync/session.json"][0]


def test_inspect_lists_controls_without_values(server, tmp_path, capsys):
    import importlib
    from base_sync import base_client
    importlib.reload(base_client)
    with base_client.browser_session() as page:
        STORE["logged_in"] = True
        c = base_client.BaseClient(page, tmp_path / "debug")
        c.ensure_session()
        c.inspect_item(path="/shop_admin/items/edit/42")
    out = capsys.readouterr().out
    assert "見出し" in out and "デジタルコンテンツ" in out and "input[type=file]" in out and "保存する" in out


def test_inspect_click_through(server, tmp_path, capsys):
    """指定した文字のボタンを順にクリックして遷移先を出力する(「商品を登録→デジタルコンテンツ」の辿り方の再現)。"""
    import importlib
    from base_sync import base_client
    importlib.reload(base_client)
    with base_client.browser_session() as page:
        STORE["logged_in"] = True
        c = base_client.BaseClient(page, tmp_path / "debug")
        c.ensure_session()
        c.inspect_item(path="/shop_admin/items/edit/42", clicks=["保存する"])
    assert "click '保存する' -> URL:" in capsys.readouterr().out


def test_empty_edit_url_env_uses_default(server, tmp_path, monkeypatch):
    import importlib
    from base_sync import base_client
    importlib.reload(base_client)
    monkeypatch.setenv("BASE_ITEM_EDIT_URL", "")  # Actions の未設定 vars
    with base_client.browser_session() as page:
        c = base_client.BaseClient(page, tmp_path / "debug")
        assert c.edit_url.endswith("/shop_admin/items/edit/{item_id}")


def _make_files(tmp_path):
    from PIL import Image
    img = tmp_path / "image.png"; Image.new("RGB", (8, 8)).save(img)
    csv = tmp_path / "aupay.csv"; csv.write_text("a,b\n1,2\n", encoding="utf-8")
    return img, csv


def test_create_digital_item_flow(server, tmp_path):
    import importlib
    from base_sync import base_client
    importlib.reload(base_client)
    img, csv = _make_files(tmp_path)
    with base_client.browser_session() as page:
        STORE["logged_in"] = True
        c = base_client.BaseClient(page, tmp_path / "debug")
        item_id = c.create_digital_item(title="テスト商品", description="説明\n項目", price=3600, stock=9999,
                                        image_path=img, file_path=csv, upload_name="aupay.csv", category="au PAY マーケット")
        c.verify_item(item_id, title="テスト商品", price=3600, upload_name="aupay.csv")
    assert item_id == "777"
    got = STORE["created"]
    assert got["display"] == "private"          # 既定は非公開
    assert got["cats"] == ["au PAY マーケット"]  # 指定カテゴリだけチェック
    assert (got["price"], got["stock"], got["file"], got["image"]) == ("3600", "9999", "aupay.csv", "image.png")
    assert got["detail"] == "説明\n項目"


def test_create_publish_and_missing_category(server, tmp_path):
    import importlib
    from base_sync import base_client
    importlib.reload(base_client)
    img, csv = _make_files(tmp_path)
    with base_client.browser_session() as page:
        STORE["logged_in"] = True
        c = base_client.BaseClient(page, tmp_path / "debug")
        with pytest.raises(base_client.BaseError, match="カテゴリ"):
            c.create_digital_item(title="t", description="d", price=1, stock=1, image_path=img, file_path=csv,
                                  upload_name="aupay.csv", category="存在しないカテゴリ")
        assert STORE["created"] is None  # 失敗時は登録されない
        c.create_digital_item(title="t", description="d", price=1, stock=1, image_path=img, file_path=csv,
                              upload_name="aupay.csv", publish=True)
    assert STORE["created"]["display"] == "public"


def test_verify_detects_mismatch(server, tmp_path):
    import importlib
    from base_sync import base_client
    importlib.reload(base_client)
    img, csv = _make_files(tmp_path)
    with base_client.browser_session() as page:
        STORE["logged_in"] = True
        c = base_client.BaseClient(page, tmp_path / "debug")
        item_id = c.create_digital_item(title="A", description="d", price=100, stock=1, image_path=img, file_path=csv, upload_name="aupay.csv")
        with pytest.raises(base_client.BaseError, match="価格が違います"):
            c.verify_item(item_id, title="A", price=999, upload_name="aupay.csv")

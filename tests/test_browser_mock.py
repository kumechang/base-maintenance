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

STORE = {"file": None, "logged_in": False, "created": None, "twostep": False, "pending": False}

LOGIN = """<form method=post action=/users/login><input id=mail type=email name=m>
<input id=pass type=password name=p><button type=submit>ログイン</button></form>"""

CODE_PAGE = """<h1>認証コードを入力</h1><p>登録のメールアドレス(a@example.com)に 987654 を送りました</p>
<form method=post action=/users/verify><input name=code inputmode=numeric maxlength=6><button type=submit>認証する</button></form>"""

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
  location.href = '/shop_admin/items/?page=1';
});
</script>"""

EDIT_NEW = """<h1>商品編集</h1><input id=itemDetail_name value="{name}"><input id=itemDetail_price value="{price}">
<textarea id=itemDetail_detail>{detail}</textarea><div id=cur>{file}</div>
<div class="images_x"><div class="image_x draggable"><div class="imageBlock_a"><img src="/img/{image}"><button type=button class="delete_q">x</button></div></div>
<div class="image_x"><input type=file accept="image/*"></div></div>
<label><input type=radio name=display id=displaytrue0 {pub}>公開</label>
<label><input type=radio name=display id=displayfalse1 {priv}>非公開</label>
<label><input type=checkbox id=c1 {c1}>Yahoo!ショッピング</label>
<label><input type=checkbox id=c2 {c2}>au PAY マーケット</label>
<button id=save>変更を保存</button>
<script>
document.querySelector('button.delete_q').addEventListener('click', e => e.target.closest('.imageBlock_a').remove());
document.querySelector('input[type=file]').addEventListener('change', e => {{
  const d = document.createElement('div'); d.className = 'imageBlock_a';
  d.innerHTML = '<img src="/img/' + e.target.files[0].name + '"><button type=button class="delete_q">x</button>';
  document.querySelector('.images_x').insertBefore(d, document.querySelector('.images_x').lastElementChild);
}});
document.getElementById('save').addEventListener('click', async () => {{
  const im = document.querySelector('.imageBlock_a img');
  await fetch('/update', {{method: 'POST', body: JSON.stringify({{image: im ? im.getAttribute('src').split('/').pop() : '', detail: itemDetail_detail.value,
    name: itemDetail_name.value, price: itemDetail_price.value,
    display: displaytrue0.checked ? 'public' : (displayfalse1.checked ? 'private' : ''),
    cats: [c1.checked && 'Yahoo!ショッピング', c2.checked && 'au PAY マーケット'].filter(Boolean)}})}});
  location.reload();
}});
</script>"""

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
        if self.path == "/update":
            import json
            n = int(self.headers.get("Content-Length", 0))
            STORE["created"].update(json.loads(self.rfile.read(n).decode()))
            return self._send("ok")
        if self.path == "/create":
            import json
            n = int(self.headers.get("Content-Length", 0))
            STORE["created"] = json.loads(self.rfile.read(n).decode())
            return self._send("ok")
        if self.path.startswith("/users/verify"):
            n = int(self.headers.get("Content-Length", 0))
            if "code=123456" in self.rfile.read(n).decode():
                STORE["logged_in"], STORE["pending"] = True, False
                return self._send("", 302, {"Location": "/"})
            return self._send(CODE_PAGE)
        if STORE["twostep"]:  # パスワード後にメール認証コードの入力を求める
            STORE["pending"] = True
            return self._send(CODE_PAGE)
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
        if self.path.startswith("/shop_admin/items/?") or self.path == "/shop_admin/items/":
            c = STORE["created"]
            rows = f'<tr><td><a href="/shop_admin/items/edit/777">{c["name"]}</a></td><td>{c["price"]}</td></tr>' if c else ""
            return self._send(f"<h1>商品管理</h1><table>{rows}</table>")
        if self.path.startswith("/shop_admin/items/add"):
            return self._send(ADD)
        if self.path.endswith("/edit/777") and STORE["created"]:
            c = STORE["created"]
            return self._send(EDIT_NEW.format(name=c["name"], price=c["price"], file=c["file"], detail=c["detail"],
                                              image=c.get("image", ""),
                                              pub="checked" if c.get("display") == "public" else "",
                                              priv="checked" if c.get("display") == "private" else "",
                                              c1="checked" if "Yahoo!ショッピング" in c["cats"] else "",
                                              c2="checked" if "au PAY マーケット" in c["cats"] else ""))
        if "/items/edit/" in self.path:
            from urllib.parse import unquote
            return self._send(EDIT.format(cur=unquote(STORE["file"] or "")))
        self._send("<h1>top</h1>")


@pytest.fixture()
def server(monkeypatch):
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("BASE_ADMIN_ORIGIN", f"http://127.0.0.1:{srv.server_port}")
    STORE.update(file=None, logged_in=False, created=None, twostep=False, pending=False)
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


def test_find_items_by_title_and_duplicate_guard(server, tmp_path):
    """登録後は一覧へ移動する実画面の動きに対応。同名の商品が既にあれば新規登録しない(二重登録の防止)。"""
    import importlib
    from base_sync import base_client
    importlib.reload(base_client)
    img, csv = _make_files(tmp_path)
    with base_client.browser_session() as page:
        STORE["logged_in"] = True
        c = base_client.BaseClient(page, tmp_path / "debug")
        assert c.find_items_by_title("テスト商品") == []
        item_id = c.create_digital_item(title="テスト商品", description="d", price=100, stock=1,
                                        image_path=img, file_path=csv, upload_name="aupay.csv")
        assert item_id == "777" and c.find_items_by_title("テスト商品") == ["777"]
        before = dict(STORE["created"])
        with pytest.raises(base_client.ExistingItemError) as e:
            c.create_digital_item(title="テスト商品", description="d", price=100, stock=1,
                                  image_path=img, file_path=csv, upload_name="aupay.csv")
        assert e.value.ids == ["777"] and STORE["created"] == before  # 2件目は作られない


def test_update_existing_item_description_and_category(server, tmp_path):
    """既存商品(前回の実行で作られたもの)の説明文とカテゴリを更新し、内容を検証する。"""
    import importlib
    from base_sync import base_client
    importlib.reload(base_client)
    img, csv = _make_files(tmp_path)
    with base_client.browser_session() as page:
        STORE["logged_in"] = True
        c = base_client.BaseClient(page, tmp_path / "debug")
        item_id = c.create_digital_item(title="商品A", description="古い説明", price=100, stock=1, image_path=img, file_path=csv, upload_name="aupay.csv")
        new_desc = "概要です。\n（データ取得日 2026.12.01）\n\n■項目\nURL"
        c.update_item(item_id, description=new_desc, category="au PAY マーケット")
        c.verify_item(item_id, title="商品A", price=100, upload_name="aupay.csv", description=new_desc, category="au PAY マーケット")
        with pytest.raises(base_client.BaseError, match="説明文が一致しません"):
            c.verify_item(item_id, title="商品A", price=100, upload_name="aupay.csv", description="別の説明")
    assert STORE["created"]["detail"] == new_desc and STORE["created"]["cats"] == ["au PAY マーケット"]
    assert STORE["created"]["price"] == "100"  # 価格は変更されない


def test_update_item_title_price_and_publish(server, tmp_path):
    """差し替え時の自動更新: 商品名・金額・説明文を更新し、非公開→公開にして、保存を検証する。"""
    import importlib
    from base_sync import base_client
    importlib.reload(base_client)
    img, csv = _make_files(tmp_path)
    with base_client.browser_session() as page:
        STORE["logged_in"] = True
        c = base_client.BaseClient(page, tmp_path / "debug")
        item_id = c.create_digital_item(title="商品A(約5,200件)", description="古い", price=3600, stock=1,
                                        image_path=img, file_path=csv, upload_name="aupay.csv")
        assert STORE["created"]["display"] == "private"
        c.update_item(item_id, description="新しい説明", category="au PAY マーケット",
                      title="商品A(約6,000件)", price=4200, publish=True)
        c.verify_item(item_id, title="商品A(約6,000件)", price=4200, upload_name="aupay.csv",
                      description="新しい説明", category="au PAY マーケット", public=True)
        with pytest.raises(base_client.BaseError, match="公開設定"):
            c.verify_item(item_id, title="商品A(約6,000件)", price=4200, upload_name="aupay.csv", public=False)
    assert STORE["created"]["display"] == "public" and STORE["created"]["price"] == "4200"


def test_update_item_replaces_main_image(server, tmp_path):
    """メイン画像を新しい画像に入れ替えて保存し、開き直して入れ替わったことを確認する。"""
    import importlib
    from base_sync import base_client
    importlib.reload(base_client)
    img, csv = _make_files(tmp_path)
    new_img = tmp_path / "new_image.png"
    new_img.write_bytes(img.read_bytes())
    with base_client.browser_session() as page:
        STORE["logged_in"] = True
        c = base_client.BaseClient(page, tmp_path / "debug")
        item_id = c.create_digital_item(title="商品B", description="d", price=100, stock=1, image_path=img, file_path=csv, upload_name="aupay.csv")
        old = STORE["created"]["image"]
        assert old == img.name
        c.update_item(item_id, description="d2", image_path=new_img)
    assert STORE["created"]["image"] == "new_image.png" and STORE["created"]["detail"] == "d2"


def test_update_item_image_not_replaced_is_detected(server, tmp_path):
    """同じ名前の画像で入れ替えても変わらない = 保存後も古い画像のまま、は検出する(入れ替え失敗の取りこぼし防止)。"""
    import importlib
    from base_sync import base_client
    importlib.reload(base_client)
    img, csv = _make_files(tmp_path)
    with base_client.browser_session() as page:
        STORE["logged_in"] = True
        c = base_client.BaseClient(page, tmp_path / "debug")
        item_id = c.create_digital_item(title="商品C", description="d", price=100, stock=1, image_path=img, file_path=csv, upload_name="aupay.csv")
        with pytest.raises(base_client.BaseError, match="入れ替わっていません"):
            c.update_item(item_id, description="d2", image_path=img)  # 同じファイル名 → 変化なしと判定


def test_list_and_read_items_are_read_only(server, tmp_path):
    """商品一覧と商品の詳細を読み取る(何も変更しない)。"""
    import importlib
    from base_sync import base_client
    importlib.reload(base_client)
    img, csv = _make_files(tmp_path)
    with base_client.browser_session() as page:
        STORE["logged_in"] = True
        c = base_client.BaseClient(page, tmp_path / "debug")
        item_id = c.create_digital_item(title="商品D", description="説明文です", price=1200, stock=5, image_path=img,
                                        file_path=csv, upload_name="aupay.csv", category="au PAY マーケット", publish=True)
        before = dict(STORE["created"])
        assert c.list_items() == [{"id": "777", "title": "商品D"}]
        info = c.read_item(item_id)
        assert info["title"] == "商品D" and info["price"] == "1200" and info["description"] == "説明文です"
        assert info["categories"] == ["au PAY マーケット"] and info["public"] is True and info["images"] == 1
        assert STORE["created"] == before


def test_idle_wait_timeout_does_not_stop_processing(capsys):
    """広告・計測の通信が続いて networkidle にならなくても、先へ進む(定期実行が一度これで失敗したため)。"""
    from playwright.sync_api import TimeoutError as PWTimeout

    from base_sync.base_client import BaseClient

    class Page:
        def wait_for_load_state(self, state, timeout=None):
            assert state == "networkidle"
            raise PWTimeout("Timeout 30000ms exceeded.")

    c = BaseClient.__new__(BaseClient)
    c.page = Page()
    c._idle()  # 例外にならない
    assert "先へ進みます" in capsys.readouterr().out


class _FakeMail:
    def __init__(self, text="認証コードは 123456 です", links=()):
        from base_sync.mail import Mail
        self.mail = Mail("【BASE】認証コード", "BASE <no-reply@thebase.in>", text, 0, list(links))
        self.waited = 0

    def wait_for_login_mail(self, since, timeout=150, interval=6):
        self.waited += 1
        return self.mail


def _client(tmp_path, monkeypatch, mail):
    import importlib
    from base_sync import base_client
    importlib.reload(base_client)
    monkeypatch.setenv("BASE_EMAIL", "a@example.com")
    monkeypatch.setenv("BASE_PASSWORD", "pw")
    return base_client


def test_login_with_mail_enters_code_automatically(server, tmp_path, monkeypatch, capsys):
    base_client = _client(tmp_path, monkeypatch, None)
    STORE["twostep"] = True
    with base_client.browser_session() as page:
        c = base_client.BaseClient(page, tmp_path / "debug")
        c.mail = _FakeMail()
        assert c.can_auto_login()
        c.login_with_mail()
        c.ensure_session()
    out = capsys.readouterr().out
    assert "自動ログイン: OK" in out and c.mail.waited == 1
    assert "a@example.com" not in out and "987654" not in out and "123456" not in out  # メールアドレス・コードはログに出さない
    assert "[login:step1]" in out


def test_login_with_mail_without_code_field_or_link_fails(server, tmp_path, monkeypatch):
    base_client = _client(tmp_path, monkeypatch, None)
    STORE["twostep"] = True
    with base_client.browser_session() as page:
        c = base_client.BaseClient(page, tmp_path / "debug")
        c.mail = _FakeMail(text="コードはありません")
        with pytest.raises(base_client.LoginError, match="見つかりません"):
            c.login_with_mail()


def test_login_with_mail_requires_settings(server, tmp_path, monkeypatch):
    base_client = _client(tmp_path, monkeypatch, None)
    monkeypatch.delenv("BASE_PASSWORD")
    for k in ("GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    with base_client.browser_session() as page:
        c = base_client.BaseClient(page, tmp_path / "debug")
        assert not c.can_auto_login()
        with pytest.raises(base_client.LoginError, match="設定が足りません"):
            c.login_with_mail()


def test_write_forbidden_triggers_relogin_and_one_retry(tmp_path, monkeypatch, capsys):
    from base_sync import base_client

    class Dummy:
        def __init__(self, relogin_ok=True):
            self.calls, self.logins, self.ok = 0, 0, relogin_ok

        def can_auto_login(self):
            return self.ok

        def login_with_mail(self):
            self.logins += 1

        @base_client.retry_after_reauth
        def save(self):
            self.calls += 1
            if self.calls == 1:
                raise base_client.WriteForbidden("403")
            return "saved"

    d = Dummy()
    assert d.save() == "saved" and d.calls == 2 and d.logins == 1
    d2 = Dummy(relogin_ok=False)
    with pytest.raises(base_client.WriteForbidden):
        d2.save()
    assert d2.calls == 1 and d2.logins == 0


def test_base_session_logs_in_again_automatically_when_session_is_gone_or_expired(server, tmp_path, monkeypatch, capsys):
    import importlib
    from base_sync import base_client, cli, mail
    from tests.fakes import FakeS3
    importlib.reload(base_client)
    monkeypatch.setattr(cli, "BaseClient", base_client.BaseClient)
    monkeypatch.setattr(cli, "browser_session", base_client.browser_session)
    monkeypatch.setattr(cli, "SessionExpired", base_client.SessionExpired)
    monkeypatch.setattr(cli, "LoginError", base_client.LoginError)
    monkeypatch.setenv("S3_BUCKET", "b")
    monkeypatch.setenv("DEBUG_DIR", str(tmp_path / "debug"))
    monkeypatch.setenv("BASE_EMAIL", "a@example.com")
    monkeypatch.setenv("BASE_PASSWORD", "pw")
    fake = _FakeMail()
    monkeypatch.setattr(mail.GmailReader, "from_env", classmethod(lambda cls: fake))
    STORE["twostep"] = True

    s3 = FakeS3()  # セッションが S3 に無い
    with cli.base_session(s3) as client:
        assert client._logged_in()
    assert "自動でログインします" in capsys.readouterr().out
    assert b"cookies" in s3.objs[".base-sync/session.json"][0]  # 入り直したセッションを保存する

    STORE["logged_in"] = False  # 保存済みセッションが期限切れ
    with cli.base_session(s3) as client:
        assert client._logged_in()
    assert "自動でログインし直します" in capsys.readouterr().out
    assert fake.waited == 2


def test_cmd_login_auto_saves_session_or_reports_missing_settings(server, tmp_path, monkeypatch, capsys):
    import importlib
    from base_sync import base_client, cli, mail
    from tests.fakes import FakeS3
    importlib.reload(base_client)
    monkeypatch.setattr(cli, "BaseClient", base_client.BaseClient)
    monkeypatch.setattr(cli, "browser_session", base_client.browser_session)
    monkeypatch.setattr(cli, "LoginError", base_client.LoginError)
    s3 = FakeS3()
    monkeypatch.setattr(cli.boto3, "client", lambda *_: s3)
    monkeypatch.setenv("S3_BUCKET", "b")
    monkeypatch.setenv("DEBUG_DIR", str(tmp_path / "debug"))
    monkeypatch.delenv("BASE_EMAIL", raising=False)
    monkeypatch.setattr(mail.GmailReader, "from_env", classmethod(lambda cls: None))
    assert cli.main(["login-auto"]) == 2 and "シークレット" in capsys.readouterr().out

    monkeypatch.setenv("BASE_EMAIL", "a@example.com")
    monkeypatch.setenv("BASE_PASSWORD", "pw")
    monkeypatch.setattr(mail.GmailReader, "from_env", classmethod(lambda cls: _FakeMail()))
    STORE["twostep"] = True
    assert cli.main(["login-auto"]) == 0
    assert b"cookies" in s3.objs[".base-sync/session.json"][0]

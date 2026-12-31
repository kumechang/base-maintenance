"""BASE 管理画面のブラウザ操作(Playwright)。

BASE の公式 API にはデジタルコンテンツのファイルを差し替える機能がないため、
管理画面を人間と同じように操作する。画面のログインフォームは確認済みだが、
ログイン後の商品編集画面(デジタルコンテンツ欄)は実店舗でしか確認できない。
画面の作りが想定と違う場合は `python -m base_sync inspect` の出力を見て、
環境変数 (BASE_FILE_INPUT_SELECTOR など)で合わせる。
"""
from __future__ import annotations

import functools
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import Page, TimeoutError as PWTimeout, sync_playwright

# 接続先。本番は BASE の管理画面。テスト時のみモックサーバーに差し替える。
ADMIN_ORIGIN = os.environ.get("BASE_ADMIN_ORIGIN", "https://admin.thebase.com").rstrip("/")
LOGIN_URL = f"{ADMIN_ORIGIN}/users/login"
DEFAULT_EDIT_URL = ADMIN_ORIGIN + "/shop_admin/items/edit/{item_id}"  # 実画面で確認済み
SAVE_BUTTON_RE = re.compile(r"^\s*(保存|保存する|更新|更新する|登録|登録する|変更を保存)\s*$")

# 「デジタルコンテンツ欄の <input type=file>」を、画像アップロード欄と区別して探す。
# 祖先要素(最大8階層)のテキストに「デジタルコンテンツ」等を含み、accept が画像でないもの。
_FIND_FILE_INPUT_JS = """
() => {
  const hints = ['デジタルコンテンツ', 'ダウンロード', 'DL商品', 'ファイル'];
  const out = [];
  document.querySelectorAll('input[type=file]').forEach((el, i) => {
    const accept = (el.getAttribute('accept') || '').toLowerCase();
    let node = el, ctx = '';
    for (let d = 0; d < 8 && node.parentElement; d++) { node = node.parentElement; ctx = (node.innerText || '').slice(0, 300); }
    let near = '', n2 = el;
    for (let d = 0; d < 8 && n2.parentElement; d++) { n2 = n2.parentElement; near = (n2.innerText || ''); if (hints.some(h => near.includes(h)) && near.length < 1500) break; }
    out.push({ index: i, accept, name: el.name || '', id: el.id || '',
               imageOnly: accept.includes('image'), hinted: hints.some(h => near.includes(h)) && near.length < 1500 });
  });
  return out;
}
"""


# 入力欄の一覧(種類・name・id・ラベル)。値は取得しない。
_CONTROLS_JS = """
() => [...document.querySelectorAll('input,textarea,select')].filter(e => e.type !== 'hidden').map(e => {
  const byFor = e.id && document.querySelector('label[for="' + e.id + '"]');
  const box = e.closest('label') || e.closest('div,section,li,tr,dl');
  const lab = ((byFor && byFor.innerText) || (box && box.innerText) || '').trim().replace(/\\s+/g, ' ').slice(0, 50);
  return { tag: e.tagName.toLowerCase(), type: e.type || '', name: e.name || '', id: e.id || '',
           placeholder: e.placeholder || '', accept: e.accept || '', label: lab };
})
"""


class BaseError(RuntimeError):
    pass


class LoginError(BaseError):
    pass


class SessionExpired(LoginError):
    pass


class WriteForbidden(LoginError):
    """画面の読み取りはできるが、保存の通信だけが 401/403 で拒否された(ログインセッションの書き込み権限が切れている)。"""


def _is_forbidden_write(posts: list[str], methods: tuple = ("PUT ", "POST ")) -> bool:
    """保存のときの通信(「メソッド パス 結果コード」)に、商品の更新を拒否されたものがあるか。"""
    return any(x.startswith(methods) and "/items/" in x and x.rsplit(" ", 1)[-1] in ("401", "403") for x in posts)


def retry_after_reauth(fn):
    """書き込みを 401/403 で拒否されたら、自動ログイン(メール認証つき)でログインし直して、1回だけやり直す。"""
    @functools.wraps(fn)
    def wrapper(self, *a, **k):
        try:
            return fn(self, *a, **k)
        except WriteForbidden:
            if not self.can_auto_login():
                raise
            print("  保存が拒否されたため、自動でログインし直して、もう一度試します")
            self.login_with_mail()
            return fn(self, *a, **k)
    return wrapper


def auto_login_configured(mail=None) -> bool:
    """自動ログインに必要な設定(BASE_EMAIL / BASE_PASSWORD と、Gmail の読み取り設定)がそろっているか。ブラウザは使わない。"""
    from .mail import GmailReader
    if not (os.environ.get("BASE_EMAIL") and os.environ.get("BASE_PASSWORD")):
        return False
    return mail is not None or GmailReader.from_env() is not None


_EMAIL_RE = re.compile(r"[\w.+-]+@[\w.-]+")
_LONG_NUM_RE = re.compile(r"\d{4,}")


class ExistingItemError(BaseError):
    """同名の商品が既に BASE にある(二重登録を避けるため、新規登録しない)。"""

    def __init__(self, ids: list[str]):
        super().__init__(f"同名の商品が既にあります(商品ID: {', '.join(ids)})")
        self.ids = ids


class BaseClient:
    def __init__(self, page: Page, debug_dir: Path):
        self.page = page
        self.debug_dir = debug_dir
        self.edit_url = os.environ.get("BASE_ITEM_EDIT_URL") or DEFAULT_EDIT_URL  # 空文字(未設定の Actions 変数)は既定値
        self.file_input_selector = os.environ.get("BASE_FILE_INPUT_SELECTOR", "").strip()
        self.delete_selector = os.environ.get("BASE_DELETE_FILE_SELECTOR", "").strip()
        self.save_selector = os.environ.get("BASE_SAVE_SELECTOR", "").strip()
        self.mail = None  # 認証メールの読み取り役(テストで差し替える)。未指定なら環境変数の Gmail 設定から作る

    # ---- デバッグ ----
    def dump(self, tag: str) -> None:
        self.debug_dir.mkdir(parents=True, exist_ok=True)
        stem = self.debug_dir / re.sub(r"[^\w.-]", "_", tag)
        try:
            self.page.screenshot(path=f"{stem}.png", full_page=True)
            Path(f"{stem}.html").write_text(self.page.content(), encoding="utf-8")
        except Exception as e:  # デバッグ出力の失敗で本処理を隠さない
            print(f"  (debug dump failed: {e})")

    # ---- ログイン / セッション ----
    # BASE のログインにはメール認証が必要なため、Actions 上ではパスワードログインしない。
    # 人が一度だけ手元でログイン(メール認証込み)して保存したセッションを使い回す。
    def _logged_in(self) -> bool:
        return "/users/login" not in self.page.url and self.page.url.startswith(ADMIN_ORIGIN)

    def _print_form_errors(self) -> None:
        """登録・保存が進まないとき、画面に出ている入力エラーの文言(店舗の情報を含まない固定の文言)を、URL とともにログに出す。"""
        try:
            print(f"  (現在のURL: {self.page.url})")
            texts = self.page.evaluate(
                """() => [...document.querySelectorAll('[role=alert], [class*="error" i], [class*="Error"], [class*="invalid" i]')]
                      .map(e => (e.innerText || '').trim()).filter(t => t && t.length < 200)"""
            )
            for t in dict.fromkeys(texts):
                print(f"  (画面のエラー表示: {t})")
            # 入力エラーの目印が拾えないときの手がかり: 画面の文言のうち、エラーや注意を思わせる行(編集中の商品の説明文は除く)
            body = self.page.evaluate("() => document.body.innerText || ''")
            hints = [ln.strip() for ln in body.splitlines()
                     if ln.strip() and len(ln.strip()) < 150 and re.search(r"エラー|必須|入力|できません|超え|大き|サイズ|容量|アップロード|失敗|無効|不正|ください", ln)]
            for t in list(dict.fromkeys(hints))[:40]:
                print(f"  (画面の文言: {t})")
            btn = self.page.get_by_role("button", name="商品を登録", exact=True)
            print(f"  (「商品を登録」ボタン: 表示={btn.count()} 押せる={btn.first.is_enabled() if btn.count() else None})")
        except Exception as e:  # 診断の失敗で本処理を隠さない
            print(f"  (エラー表示の取得に失敗: {e})")

    def _idle(self, timeout: int = 30_000) -> None:
        """ページの通信が落ち着くのを待つ。広告・計測の通信が続いて落ち着かないことがあるので、タイムアウトしても止めず先へ進む
        (画面の要素は、このあと各処理が個別に待つ)。"""
        try:
            self.page.wait_for_load_state("networkidle", timeout=timeout)
        except PWTimeout:
            print("  (通信が落ち着くのを待ちましたが、時間切れのため先へ進みます)")

    def ensure_session(self) -> None:
        p = self.page
        p.goto(ADMIN_ORIGIN + "/", wait_until="domcontentloaded")
        self._idle()
        if not self._logged_in():
            self.dump("session-expired")
            raise SessionExpired(
                "保存したセッションが無効です(期限切れ)。手元で `python -m base_sync login-local --upload` を"
                "実行して、メール認証つきでログインし直してください。"
            )
        print("session: OK")

    def interactive_login(self, email: str = "", password: str = "") -> None:
        """手元PCで使う。メール/パスワードを入力し、メール認証は人が行い、完了後に Enter を押す。"""
        p = self.page
        p.goto(LOGIN_URL, wait_until="domcontentloaded")
        if email and password:
            p.fill("#mail", email)
            p.fill("#pass", password)
            p.get_by_role("button", name="ログイン", exact=True).click()
        print("ブラウザでログインし、メールで届く認証(コード/リンク)まで完了して管理画面が表示されたら、")
        input("ここで Enter を押してください > ")
        self.ensure_session()

    # ---- 自動ログイン(パスワード + 認証メールを Gmail API で読み取る) ----
    def can_auto_login(self) -> bool:
        return auto_login_configured(self.mail)

    def _diag(self, tag: str) -> None:
        """今の画面の様子(ページのパス・見出し・ボタン・入力欄の種類)を文字で出す。メールアドレスと長い数字は伏せる。"""
        p = self.page
        try:
            info = p.evaluate("""() => {
              const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
              const txt = e => (e.innerText || e.value || '').trim().replace(/\\s+/g, ' ').slice(0, 40);
              return {
                title: document.title,
                heads: [...document.querySelectorAll('h1,h2,h3,legend,label')].filter(vis).map(txt).filter(Boolean).slice(0, 10),
                buttons: [...document.querySelectorAll('button,input[type=submit],a[role=button]')].filter(vis).map(txt).filter(Boolean).slice(0, 10),
                inputs: [...document.querySelectorAll('input:not([type=hidden])')].filter(vis).map(e =>
                  [e.type, e.name, e.id, e.getAttribute('autocomplete'), e.getAttribute('inputmode'), e.maxLength > 0 ? e.maxLength : ''].join('/')).slice(0, 10),
                body: (document.body.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 160),
              };
            }""")
        except Exception as e:
            print(f"  (画面の確認に失敗: {e})")
            return
        path = p.url.split("?")[0].split("#")[0].replace(ADMIN_ORIGIN, "")
        text = _LONG_NUM_RE.sub("#", _EMAIL_RE.sub("***", f"{info}"))
        print(f"  [login:{tag}] path={path} {text}")

    def _fill_verification(self, mail) -> bool:
        """認証メールの内容を画面に反映する。コード入力欄があればコードを入れて送信、無ければリンクを開く。反映できたら True。"""
        from .mail import extract_code
        p = self.page
        code = extract_code(mail.text)
        fields = p.locator(
            "input:visible:not([type=hidden]):not([type=password]):not([type=checkbox]):not([type=radio]):not([type=email]):not(#mail)"
        )
        if code and fields.count():
            fields.first.fill(code)
            btn = p.locator("button:visible, input[type=submit]:visible").filter(has_text=re.compile("認証|送信|確認|ログイン|次へ|OK"))
            if btn.count():
                btn.first.click()
            else:
                fields.first.press("Enter")
            return True
        if mail.links:
            for link in mail.links:  # 認証/ログインらしいリンクを優先
                if re.search(r"verif|auth|confirm|login|token|code", link, re.I):
                    p.goto(link, wait_until="domcontentloaded")
                    return True
            p.goto(mail.links[0], wait_until="domcontentloaded")
            return True
        return False

    def login_with_mail(self) -> None:
        """メールアドレス・パスワードでログインし、届いた認証メール(コード/リンク)を Gmail API で読んで認証まで自動で行う。

        環境変数: BASE_EMAIL / BASE_PASSWORD / GMAIL_CLIENT_ID / GMAIL_CLIENT_SECRET / GMAIL_REFRESH_TOKEN。
        既存の Cookie は消して、まっさらな状態から入り直す(書き込み権限が切れたセッションを引きずらないため)。
        """
        from .mail import GmailReader, MailError
        email, password = os.environ.get("BASE_EMAIL", ""), os.environ.get("BASE_PASSWORD", "")
        reader = self.mail or GmailReader.from_env()
        if not (email and password and reader):
            raise LoginError("自動ログインの設定が足りません(BASE_EMAIL / BASE_PASSWORD / GMAIL_* のシークレットが必要です)")
        p = self.page
        p.context.clear_cookies()
        started = time.time()
        p.goto(LOGIN_URL, wait_until="domcontentloaded")
        p.fill("#mail", email)
        p.fill("#pass", password)
        p.get_by_role("button", name="ログイン", exact=True).click()
        self._idle()
        for step in range(1, 4):
            if self._logged_in():
                break
            self._diag(f"step{step}")
            try:
                mail = reader.wait_for_login_mail(started)
            except MailError as e:
                self.dump("auto-login-no-mail")
                raise LoginError(f"自動ログインに失敗しました: {e}") from None
            if not self._fill_verification(mail):
                self.dump("auto-login-unknown")
                raise LoginError("自動ログインに失敗しました: 認証メールは届きましたが、画面に入れるコード欄/リンクが見つかりませんでした")
            self._idle()
            started = time.time()  # 次の確認が必要になったら、これ以降のメールを待つ
        if not self._logged_in():
            self._diag("failed")
            self.dump("auto-login-failed")
            raise LoginError("自動ログインに失敗しました(認証後も管理画面に入れませんでした)。画面の状態は上の [login:...] の行を確認してください")
        print("自動ログイン: OK")

    # ---- 商品のデジタルコンテンツ差し替え ----
    def _locate_file_input(self):
        p = self.page
        if self.file_input_selector:
            loc = p.locator(self.file_input_selector)
            if loc.count() != 1:
                raise BaseError(f"BASE_FILE_INPUT_SELECTOR が {loc.count()} 件にマッチ(1件である必要があります)")
            return loc
        cands = p.evaluate(_FIND_FILE_INPUT_JS)
        good = [c for c in cands if c["hinted"] and not c["imageOnly"]]
        if len(good) != 1:
            raise BaseError(
                f"デジタルコンテンツのファイル入力欄を特定できません(候補 {len(good)} 件 / file input 全 {len(cands)} 件)。"
                " `python -m base_sync inspect --item <ID>` の結果を見て BASE_FILE_INPUT_SELECTOR を設定してください"
            )
        return p.locator("input[type=file]").nth(good[0]["index"])

    def _click_save(self) -> None:
        p = self.page
        if self.save_selector:
            p.locator(self.save_selector).first.click()
            return
        buttons = [b for b in p.get_by_role("button").all() if SAVE_BUTTON_RE.match(b.inner_text() or "")]
        buttons = [b for b in buttons if b.is_visible() and b.is_enabled()]
        if not buttons:
            raise BaseError("保存ボタンが見つかりません。BASE_SAVE_SELECTOR を設定してください")
        buttons[-1].click()

    @retry_after_reauth
    def replace_file(self, item_id: str, file_path: Path, upload_name: str) -> None:
        p = self.page
        url = self.edit_url.format(item_id=item_id)
        p.goto(url, wait_until="domcontentloaded")
        self._idle()
        if "/users/login" in p.url:
            raise LoginError("セッションが切れました")
        if "edit" not in p.url and str(item_id) not in p.url:
            self.dump(f"item-{item_id}-unexpected-page")
            raise BaseError(f"商品編集ページを開けませんでした(商品ID {item_id} を確認): {p.url}")

        if self.delete_selector:
            for btn in p.locator(self.delete_selector).all():
                if btn.is_visible():
                    btn.click()
                    p.wait_for_timeout(500)

        file_input = self._locate_file_input()
        file_input.set_input_files(str(file_path))

        # アップロード完了待ち: 画面上にファイル名が現れるまで
        try:
            p.get_by_text(upload_name, exact=False).first.wait_for(timeout=120_000)
        except PWTimeout:
            self.dump(f"item-{item_id}-upload-timeout")
            raise BaseError(f"商品 {item_id}: アップロード後にファイル名 {upload_name} が画面に表示されませんでした"
                            f"(画面の状態: {self._upload_diagnostics()})") from None

        posts: list[str] = []  # 保存のときに送られた通信(メソッド・パス・結果コードだけ。検証に失敗したときの原因調べ用)

        def _on_response(resp):
            try:
                if resp.request.method != "GET":
                    posts.append(f"{resp.request.method} {resp.url.split('?')[0].split('thebase.com')[-1]} {resp.status}")
            except Exception:
                pass

        p.on("response", _on_response)
        try:
            self._click_save()
            self._idle()
            p.wait_for_timeout(1500)
            invalid = p.evaluate("() => [...document.querySelectorAll(':invalid')].map(e => (e.id || e.name || e.tagName)).slice(0, 8)")
        finally:
            p.remove_listener("response", _on_response)
        after_save = self._upload_diagnostics()  # 保存した直後の画面(検証に失敗したときの原因調べ用)
        url_after_save = p.url

        # 検証: 再読み込みして、保存済みファイル名が表示されていること
        p.goto(url, wait_until="domcontentloaded")
        self._idle()
        if p.get_by_text(upload_name, exact=False).count() == 0:
            self.dump(f"item-{item_id}-verify-failed")
            if _is_forbidden_write(posts):
                # 画面の読み取りはできても、保存の通信だけが拒否されている = ログインセッションの書き込み権限が切れている
                raise WriteForbidden(f"商品 {item_id}: BASE が保存を拒否しました(HTTP 403)。ログインセッションの書き込み権限が切れています。"
                                 f"手元で `python -m base_sync login-local --upload` をやり直してください(保存時の通信: {posts[:4]})")
            raise BaseError(f"商品 {item_id}: 保存後の再読み込みでファイル名 {upload_name} を確認できませんでした"
                            f"(保存時の通信: {posts[:8]} / 入力エラーの欄: {invalid} / 保存直後の画面: {url_after_save} {after_save} / 再読み込み後: {self._upload_diagnostics()})")

    def _upload_diagnostics(self) -> str:
        """アップロードが終わらないときの原因調べ用: ファイル欄の文字と、エラーらしい表示の文字(商品の情報は含まない)。"""
        try:
            return str(self.page.evaluate(
                """() => {
                  const dc = document.getElementById('digitalContents');
                  const box = dc ? (dc.closest('section,dl,div[class*=block]') || dc.parentElement) : null;
                  const t = e => (e.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 120);
                  const errs = [...document.querySelectorAll('[role=alert], [class*=rror], [class*=oast], [class*=lert]')].map(t).filter(Boolean).slice(0, 5);
                  const f = dc && dc.files && dc.files[0] ? dc.files[0].name + ' ' + dc.files[0].size + 'bytes' : 'none';
                  const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                  const btns = [...document.querySelectorAll('button, input[type=submit], a[role=button]')].filter(vis)
                    .map(e => (e.innerText || e.value || '').replace(/\\s+/g, ' ').trim().slice(0, 20)).filter(x => /保存|登録|更新|変更|確認|OK|はい/.test(x)).slice(0, 8);
                  const notes = [...document.querySelectorAll('p, li, span, div, dialog, [role=dialog]')].filter(e => vis(e) && e.children.length === 0)
                    .map(t).filter(x => /エラー|必須|入力してください|できません|失敗|保存しました|更新しました|確認してください|大きすぎ|形式/.test(x)).slice(0, 8);
                  return {file_area: box ? t(box) : '', errors: errs, input_file: f, buttons: btns, notices: notes, url: location.pathname};
                }"""))
        except Exception as e:  # 診断の失敗で本処理のエラーを隠さない
            return f"取得できませんでした: {e}"

    # ---- 新規登録(デジタルコンテンツ商品) ----
    ADD_DIGITAL_PATH = "/shop_admin/items/add?itemType=digital"  # 実画面で確認済み

    def _js_click(self, selector: str) -> None:
        """見た目を隠したラジオ/チェックでも確実に押すため、DOM の click() を直接呼ぶ。"""
        loc = self.page.locator(selector)
        if loc.count() != 1:
            raise BaseError(f"画面要素 {selector} が {loc.count()} 件(1件のはず)。画面が変わった可能性があります")
        loc.evaluate("e => e.click()")

    def _check_category(self, label: str) -> None:
        ok = self.page.evaluate(
            """(label) => {
              for (const el of document.querySelectorAll('input[type=checkbox]')) {
                if (el.id === 'orderfirst') continue;
                const box = el.closest('label') || el.parentElement;
                if (box && box.innerText.trim() === label) { if (!el.checked) el.click(); return true; }
              }
              return false;
            }""",
            label,
        )
        if not ok:
            raise BaseError(f"カテゴリ「{label}」が見つかりません。先に BASE 管理画面でカテゴリを作成してください")

    ITEM_LIST_URL = "/shop_admin/items/?page={page}"

    def find_items_by_title(self, title: str, max_pages: int = 3) -> list[str]:
        """商品一覧(先頭から max_pages ページ)から、商品名が一致する商品のIDを探す。"""
        p = self.page
        norm = lambda t: re.sub(r"\s+", " ", t or "").strip()
        want = norm(title)
        found: list[str] = []
        for page_no in range(1, max_pages + 1):
            p.goto(ADMIN_ORIGIN + self.ITEM_LIST_URL.format(page=page_no), wait_until="domcontentloaded")
            self._idle()
            try:
                p.wait_for_selector("a[href*='/items/edit/']", timeout=10_000)
            except PWTimeout:
                break  # 商品が1件も無い/最後のページ
            links = p.evaluate(
                """() => [...document.querySelectorAll('a[href]')].map(a => ({
                      href: a.getAttribute('href') || '', text: a.innerText || '',
                      row: ((a.closest('tr,li,article') || a.parentElement || {}).innerText) || '' }))
                   .filter(x => /\\/items\\/edit\\/\\d+/.test(x.href))"""
            )
            for l in links:
                m = re.search(r"/items/edit/(\d+)", l["href"])
                if m and (norm(l["text"]) == want or want in norm(l["row"])) and m.group(1) not in found:
                    found.append(m.group(1))
        return found

    def list_items(self, max_pages: int = 30) -> list[dict]:
        """管理画面の商品一覧から、商品ID と商品名の一覧を返す(読み取りのみ)。"""
        p = self.page
        out: list[dict] = []
        seen: set[str] = set()
        for page_no in range(1, max_pages + 1):
            p.goto(ADMIN_ORIGIN + self.ITEM_LIST_URL.format(page=page_no), wait_until="domcontentloaded")
            self._idle()
            try:
                p.wait_for_selector("a[href*='/items/edit/']", timeout=10_000)
            except PWTimeout:
                break
            links = p.evaluate(
                """() => [...document.querySelectorAll('a[href]')].map(a => ({
                      href: a.getAttribute('href') || '', text: (a.innerText || '').trim() }))
                   .filter(x => /\\/items\\/edit\\/\\d+/.test(x.href))"""
            )
            new = 0
            for l in links:
                m = re.search(r"/items/edit/(\d+)", l["href"])
                if m and m.group(1) not in seen and l["text"]:
                    seen.add(m.group(1))
                    out.append({"id": m.group(1), "title": re.sub(r"\s+", " ", l["text"])})
                    new += 1
            if not new:
                break
        return out

    def read_item(self, item_id: str) -> dict:
        """商品編集ページから、商品名・価格・説明文・チェック済みカテゴリ・公開状態・ファイル欄の表示を読む(読み取りのみ)。"""
        p = self.page
        p.goto(self.edit_url.format(item_id=item_id), wait_until="domcontentloaded")
        self._idle()
        if "/users/login" in p.url:
            raise LoginError("セッションが切れました")
        info = p.evaluate(
            """() => {
              const v = id => { const e = document.getElementById(id); return e ? e.value : ''; };
              const cats = [...document.querySelectorAll('input[type=checkbox]')].filter(el => el.checked && el.id !== 'orderfirst')
                .map(el => ((el.closest('label') || el.parentElement || {}).innerText || '').trim()).filter(Boolean);
              const dc = document.getElementById('digitalContents');
              const box = dc ? (dc.closest('section,dl,div[class*=block]') || dc.parentElement) : null;
              return {title: v('itemDetail_name'), price: v('itemDetail_price'), stock: v('itemDetail_stock'), description: v('itemDetail_detail'),
                      categories: cats,
                      public: (document.getElementById('displaytrue0') || {}).checked === true,
                      images: document.querySelectorAll('[class*="imageBlock_"] img').length,
                      file_area: box ? box.innerText.replace(/\\s+/g, ' ').trim().slice(0, 200) : ''};
            }"""
        )
        info["id"] = str(item_id)
        return info

    def create_digital_item(self, *, title: str, description: str, price: int, stock: int,
                            image_path: Path, file_path: Path, upload_name: str,
                            publish: bool = False, category: str = "") -> str:
        """デジタルコンテンツ商品を新規登録し、BASE の商品IDを返す。既定は非公開で登録する。"""
        p = self.page
        existing = self.find_items_by_title(title)
        if existing:  # 二重登録の防止
            raise ExistingItemError(existing)
        p.goto(ADMIN_ORIGIN + self.ADD_DIGITAL_PATH, wait_until="domcontentloaded")
        self._idle()
        if "/users/login" in p.url:
            raise LoginError("セッションが切れました")
        try:
            p.fill("#itemDetail_name", title)
            p.fill("#itemDetail_detail", description)
            p.fill("#itemDetail_price", str(price))
            p.fill("#itemDetail_stock", str(stock))

            # 画像: accept が image/* の入力欄 / CSV: それ以外の入力欄(どちらも1つずつのはず)
            img_in = p.locator("input[type=file][accept^='image']")
            file_in = p.locator("input[type=file]:not([accept^='image'])")
            if img_in.count() != 1 or file_in.count() != 1:
                raise BaseError(f"ファイル入力欄の数が想定と違います(画像 {img_in.count()} / ファイル {file_in.count()})")
            img_in.set_input_files(str(image_path))
            self._idle()
            file_in.set_input_files(str(file_path))
            try:
                p.get_by_text(upload_name, exact=False).first.wait_for(timeout=120_000)
            except PWTimeout:
                raise BaseError(f"CSV のアップロード後にファイル名 {upload_name} が画面に表示されませんでした") from None

            self._js_click("#displaytrue0" if publish else "#displayfalse1")
            if category:
                self._check_category(category)

            p.get_by_role("button", name="商品を登録", exact=True).click()
            # 登録後は商品一覧(/shop_admin/items/)へ移動するのが実画面の動作。編集ページへ移動する場合にも対応する
            p.wait_for_url(re.compile(r"/shop_admin/items/(edit/\d+|\?|$)"), timeout=300_000)  # 大きなファイル(数十MB)は保存に時間がかかる
        except (PWTimeout, BaseError):
            self.dump("create-item-failed")
            self._print_form_errors()
            raise
        m = re.search(r"/items/edit/(\d+)", p.url)
        if m:
            return m.group(1)
        created = self.find_items_by_title(title)  # 登録前に同名の商品が無いことは確認済みなので、見つかったものが新規分
        if len(created) != 1:
            self.dump("create-item-no-id")
            raise BaseError(
                f"登録後の商品IDを特定できません(同名の商品 {len(created)} 件)。BASE 管理画面の商品一覧で確認してください"
            )
        return created[0]

    # 商品画像(実画面で確認済み): 既存画像は `imageBlock_*` の中の <img> と削除ボタン `delete_*`、追加は input[type=file][accept^=image]。
    # クラス名の後ろの文字列は BASE のビルドごとに変わるため、前方一致で指定する。
    IMG_SELECTOR = '[class*="imageBlock_"] img'
    IMG_BLOCK_SELECTOR = '[class*="imageBlock_"]'
    IMG_DELETE_SELECTOR = '[class*="imageBlock_"] button[class*="delete_"]'
    IMG_INPUT_SELECTOR = "input[type=file][accept^='image']"

    def _image_names(self) -> list[str]:
        return self.page.evaluate(
            """(sel) => [...document.querySelectorAll(sel)].map(i => (i.getAttribute('src') || '').replace(/[?#].*$/, '').split('/').pop())""",
            self.IMG_SELECTOR,
        )

    def _replace_main_image(self, image_path: Path) -> str:
        """先頭(メイン)の商品画像を新しい画像に入れ替える(保存はしない)。差し替え前のメイン画像のファイル名を返す。

        先に新しい画像のアップロードが画面上で完了するのを確かめてから、古い画像を消す。途中で失敗しても、画面を保存しなければ商品は変わらない。
        """
        p = self.page
        before = self._image_names()
        if not before:
            raise BaseError("既存の商品画像が見つかりません(画面の作りが変わった可能性があります)。先に商品画像を登録してください")
        inp = p.locator(self.IMG_INPUT_SELECTOR)
        if inp.count() != 1:
            raise BaseError(f"画像の入力欄が {inp.count()} 件あります(1件のはず)")
        inp.set_input_files(str(image_path))
        try:
            p.wait_for_function(
                """([sel, n]) => document.querySelectorAll(sel).length >= n""", arg=[self.IMG_SELECTOR, len(before) + 1], timeout=60_000
            )
        except PWTimeout:
            raise BaseError("新しい商品画像のアップロードが画面に反映されませんでした") from None
        self._idle()
        # 先頭の古い画像を削除する(新しい画像は末尾に追加されるので、削除後は新しい画像がメインになる)
        first_block = p.locator(self.IMG_BLOCK_SELECTOR).first
        first_block.hover()
        first_block.locator('button[class*="delete_"]').first.click()
        p.wait_for_timeout(600)
        confirm = p.locator('[role=dialog] button:has-text("削除"), [class*="modal" i] button:has-text("削除")').locator("visible=true")
        if confirm.count():
            confirm.first.click()
        try:
            p.wait_for_function(
                """([sel, n]) => document.querySelectorAll(sel).length <= n""", arg=[self.IMG_SELECTOR, len(before)], timeout=30_000
            )
        except PWTimeout:
            raise BaseError("古い商品画像の削除が画面に反映されませんでした") from None
        return before[0]

    @retry_after_reauth
    def update_item(self, item_id: str, *, description: str, category: str = "", title: str | None = None,
                    price: int | None = None, publish: bool | None = None, image_path: Path | None = None) -> None:
        """登録済みの商品の説明文・カテゴリを更新する。title / price / publish / image_path は指定したときだけ変更する
        (publish=True で公開、False で非公開。None なら公開設定には触れない。image_path でメインの商品画像を入れ替える)。
        ファイルには触れない。"""
        p = self.page
        p.goto(self.edit_url.format(item_id=item_id), wait_until="domcontentloaded")
        self._idle()
        if "/users/login" in p.url:
            raise LoginError("セッションが切れました")
        try:
            if title is not None:
                p.fill("#itemDetail_name", title)
            if price is not None:
                p.fill("#itemDetail_price", str(price))
            p.fill("#itemDetail_detail", description)
            if publish is not None:
                self._js_click("#displaytrue0" if publish else "#displayfalse1")
            if category:
                self._check_category(category)
            old_main = self._replace_main_image(image_path) if image_path else None
            posts: list[str] = []  # 保存のときの通信(拒否されたかどうかの判定用)

            def _on_response(resp):
                try:
                    if resp.request.method != "GET":
                        posts.append(f"{resp.request.method} {resp.url.split('?')[0].split('thebase.com')[-1]} {resp.status}")
                except Exception:
                    pass

            p.on("response", _on_response)
            try:
                p.get_by_role("button", name="変更を保存", exact=True).click()
                self._idle()
                p.wait_for_timeout(2000)
            finally:
                p.remove_listener("response", _on_response)
            if _is_forbidden_write(posts, ("PUT ",)):  # 実際の保存(PUT)だけを見る
                raise WriteForbidden(f"商品 {item_id}: BASE が保存を拒否しました(HTTP 403)。ログインセッションの書き込み権限が切れています"
                                     f"(保存時の通信: {posts[:4]})")
            if image_path:
                # 開き直して、メイン画像が入れ替わっていること(古い画像のままではないこと)を確かめる
                p.goto(self.edit_url.format(item_id=item_id), wait_until="domcontentloaded")
                self._idle()
                now = self._image_names()
                if not now or now[0] == old_main:
                    raise BaseError(f"商品 {item_id}: 保存後もメイン画像が入れ替わっていません(画像: {now})")
        except (PWTimeout, BaseError):
            self.dump(f"item-{item_id}-update-failed")
            raise

    def _category_checked(self, label: str) -> bool:
        return bool(self.page.evaluate(
            """(label) => [...document.querySelectorAll('input[type=checkbox]')].some(el => {
                 if (el.id === 'orderfirst') return false;
                 const box = el.closest('label') || el.parentElement;
                 return !!box && box.innerText.trim() === label && el.checked; })""",
            label,
        ))

    def verify_item(self, item_id: str, *, title: str, price: int, upload_name: str,
                    description: str | None = None, category: str = "", public: bool | None = None) -> None:
        """登録した商品の編集ページを開き直し、商品名・価格・ファイル名が保存されていることを確認する。"""
        p = self.page
        p.goto(self.edit_url.format(item_id=item_id), wait_until="domcontentloaded")
        self._idle()
        got_title = p.locator("#itemDetail_name").input_value()
        got_price = p.locator("#itemDetail_price").input_value().replace(",", "")
        problems = []
        if got_title != title:
            problems.append(f"商品名が違います: {got_title!r}")
        if got_price != str(price):
            problems.append(f"価格が違います: {got_price!r}")
        if p.get_by_text(upload_name, exact=False).count() == 0:
            problems.append(f"ファイル名 {upload_name} が表示されていません")
        if description is not None:
            norm = lambda t: (t or "").replace("\r\n", "\n").strip()
            if norm(p.locator("#itemDetail_detail").input_value()) != norm(description):
                problems.append("説明文が一致しません")
        if category and not self._category_checked(category):
            problems.append(f"カテゴリ「{category}」が選択されていません")
        if public is not None:
            want = "#displaytrue0" if public else "#displayfalse1"
            if not p.locator(want).is_checked():
                problems.append(f"公開設定が「{'公開' if public else '非公開'}」になっていません")
        if problems:
            self.dump(f"item-{item_id}-verify-failed")
            raise BaseError(f"商品 {item_id} の登録内容を確認できません: " + " / ".join(problems))

    # ---- 画面調査用 ----
    def inspect_item(self, item_id: str = "", path: str = "", clicks: list[str] | None = None) -> None:
        """商品編集ページ(item_id)または任意の管理画面パス(例 /items/add)の構造を出力する。"""
        p = self.page
        url = ADMIN_ORIGIN + path if path else self.edit_url.format(item_id=item_id)
        p.goto(url, wait_until="domcontentloaded")
        self._idle()
        print("URL:", p.url, "/ title:", p.title())
        for text in clicks or []:
            # 画面上の表示文字でボタン/リンクを順にクリックして、遷移先を調べる(人が辿る操作の再現)
            target = p.get_by_text(text, exact=True).locator("visible=true").first
            target.click()
            self._idle()
            p.wait_for_timeout(1000)
            print(f"click {text!r} -> URL: {p.url} / title: {p.title()}")
        self.dump(f"inspect-{item_id or path.strip(chr(47)).replace(chr(47), chr(95))}")
        print("--- 見出し ---")
        for h in p.locator("h1, h2, h3, h4").all():
            try:
                t = (h.inner_text() or "").strip().replace("\n", " ")[:60]
            except Exception:
                continue
            if t:
                print(" ", t)
        print("--- 入力欄(値は出力しない) ---")
        for c in p.evaluate(_CONTROLS_JS):
            print(" ", c)
        print("--- input[type=file] ---")
        for c in p.evaluate(_FIND_FILE_INPUT_JS):
            print(" ", c)
        print("--- 画像まわりの部品 ---")
        for c in p.evaluate(_IMAGE_AREA_JS):
            print(" ", {k: v for k, v in c.items() if v not in ("", False)})
        print("--- リンク先(デジタル/登録/追加を含むもの) ---")
        lp = re.compile(r"デジタル|digital|登録|追加|add", re.I)
        seen = set()
        for el in p.locator("a[href]").all():
            try:
                t = (el.inner_text() or el.get_attribute("aria-label") or "").strip().replace("\n", " ")[:40]
                h = el.get_attribute("href") or ""
            except Exception:
                continue
            if (lp.search(t) or lp.search(h)) and (t, h) not in seen:
                seen.add((t, h))
                print(f"  {t!r} -> {h}")
        print("--- ボタン/リンク(保存・削除・ファイル・デジタル・アップロード等) ---")
        pat = re.compile(r"保存|更新|登録|削除|ファイル|デジタル|アップロード|画像|追加|公開|非公開")
        for el in p.locator("button, a, label").all():
            try:
                t = (el.inner_text() or "").strip().replace("\n", " ")[:60]
            except Exception:
                continue
            if t and pat.search(t):
                print(f"  {el.evaluate('e => e.tagName')}: {t!r} visible={el.is_visible()}")


# 画像入力欄まわりの部品(ボタン・画像・並べ替え用の要素など)を、値を出さずに一覧する(画像の差し替え処理の調整用)
_IMAGE_AREA_JS = r"""() => {
  const inp = document.querySelector('input[type=file][accept^="image"]');
  const out = [];
  const visible = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
  const cls = e => (typeof e.className === 'string' ? e.className : '').slice(0, 50);
  const fname = u => (u || '').replace(/[?#].*$/, '').split('/').slice(-1)[0].slice(0, 30);
  const skip = ['path', 'svg', 'g', 'circle', 'rect', 'use'];
  if (inp) {
    // 画像入力欄から、「商品画像」の見出しなどを含む大きな囲みまで上がり、その中の部品を並べる
    let box = inp;
    for (let i = 0; i < 8 && box.parentElement; i++) {
      box = box.parentElement;
      if (box.querySelector('h1,h2,h3,h4') && box.querySelectorAll('button').length > 1) break;
    }
    out.push({where: 'section', tag: box.tagName.toLowerCase(), cls: cls(box), descendants: box.querySelectorAll('*').length});
    for (const e of box.querySelectorAll('*')) {
      if (out.length >= 120) break;
      const tag = e.tagName.toLowerCase();
      if (skip.includes(tag)) continue;
      const text = ((e.children.length === 0 ? e.textContent : '') || '').trim().slice(0, 30);
      const bg = getComputedStyle(e).backgroundImage;
      out.push({tag, id: e.id || '', cls: cls(e), type: e.getAttribute('type') || '', aria: e.getAttribute('aria-label') || '',
        alt: e.getAttribute('alt') || '', role: e.getAttribute('role') || '', draggable: e.getAttribute('draggable') || '',
        text, src: tag === 'img' ? fname(e.getAttribute('src')) : '', bg: bg && bg !== 'none' ? fname(bg.replace(/^url\(["']?|["']?\)$/g, '')) : '',
        visible: visible(e)});
    }
  }
  // ページ全体の img(商品画像のサムネイルがどこに出ているかを調べる)
  for (const e of document.querySelectorAll('main img, form img, #root img, img')) {
    if (out.length >= 160) break;
    const w = e.naturalWidth || e.width;
    if (w && w < 24) continue;
    out.push({where: 'page-img', src: fname(e.currentSrc || e.getAttribute('src')), alt: e.getAttribute('alt') || '', cls: cls(e),
      parent: cls(e.parentElement || document.body), grand: cls((e.parentElement || {}).parentElement || document.body), visible: visible(e)});
  }
  return out;
}"""


@contextmanager
def browser_session(headless: bool = True, storage_state: str | None = None):
    with sync_playwright() as pw:
        # 通常は Playwright 管理のブラウザを使う。別の Chromium を使いたい場合のみ CHROMIUM_PATH を指定。
        exe = os.environ.get("CHROMIUM_PATH") or None
        browser = pw.chromium.launch(headless=headless, executable_path=exe)
        ctx_kwargs = {"locale": "ja-JP", "timezone_id": "Asia/Tokyo", "viewport": {"width": 1400, "height": 1000}}
        if storage_state and Path(storage_state).exists():
            ctx_kwargs["storage_state"] = storage_state
        context = browser.new_context(**ctx_kwargs)
        context.set_default_timeout(30_000)
        try:
            yield context.new_page()
        finally:
            context.close()
            browser.close()


def pause(seconds: float) -> None:
    time.sleep(seconds)

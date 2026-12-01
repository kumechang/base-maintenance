"""BASE 管理画面のブラウザ操作(Playwright)。

BASE の公式 API にはデジタルコンテンツのファイルを差し替える機能がないため、
管理画面を人間と同じように操作する。画面のログインフォームは確認済みだが、
ログイン後の商品編集画面(デジタルコンテンツ欄)は実店舗でしか確認できない。
画面の作りが想定と違う場合は `python -m base_sync inspect` の出力を見て、
環境変数 (BASE_FILE_INPUT_SELECTOR など)で合わせる。
"""
from __future__ import annotations

import os
import re
import time
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import Page, TimeoutError as PWTimeout, sync_playwright

# 接続先。本番は BASE の管理画面。テスト時のみモックサーバーに差し替える。
ADMIN_ORIGIN = os.environ.get("BASE_ADMIN_ORIGIN", "https://admin.thebase.com").rstrip("/")
LOGIN_URL = f"{ADMIN_ORIGIN}/users/login"
DEFAULT_EDIT_URL = ADMIN_ORIGIN + "/items/edit/{item_id}"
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


class BaseClient:
    def __init__(self, page: Page, debug_dir: Path):
        self.page = page
        self.debug_dir = debug_dir
        self.edit_url = os.environ.get("BASE_ITEM_EDIT_URL", DEFAULT_EDIT_URL)
        self.file_input_selector = os.environ.get("BASE_FILE_INPUT_SELECTOR", "").strip()
        self.delete_selector = os.environ.get("BASE_DELETE_FILE_SELECTOR", "").strip()
        self.save_selector = os.environ.get("BASE_SAVE_SELECTOR", "").strip()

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

    def ensure_session(self) -> None:
        p = self.page
        p.goto(ADMIN_ORIGIN + "/", wait_until="domcontentloaded")
        p.wait_for_load_state("networkidle")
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

    def replace_file(self, item_id: str, file_path: Path, upload_name: str) -> None:
        p = self.page
        url = self.edit_url.format(item_id=item_id)
        p.goto(url, wait_until="domcontentloaded")
        p.wait_for_load_state("networkidle")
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
            raise BaseError(f"商品 {item_id}: アップロード後にファイル名 {upload_name} が画面に表示されませんでした") from None

        self._click_save()
        p.wait_for_load_state("networkidle")
        p.wait_for_timeout(1500)

        # 検証: 再読み込みして、保存済みファイル名が表示されていること
        p.goto(url, wait_until="domcontentloaded")
        p.wait_for_load_state("networkidle")
        if p.get_by_text(upload_name, exact=False).count() == 0:
            self.dump(f"item-{item_id}-verify-failed")
            raise BaseError(f"商品 {item_id}: 保存後の再読み込みでファイル名 {upload_name} を確認できませんでした")

    # ---- 画面調査用 ----
    def inspect_item(self, item_id: str = "", path: str = "") -> None:
        """商品編集ページ(item_id)または任意の管理画面パス(例 /items/add)の構造を出力する。"""
        p = self.page
        url = ADMIN_ORIGIN + path if path else self.edit_url.format(item_id=item_id)
        p.goto(url, wait_until="domcontentloaded")
        p.wait_for_load_state("networkidle")
        print("URL:", p.url, "/ title:", p.title())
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
        print("--- ボタン/リンク(保存・削除・ファイル・デジタル・アップロード等) ---")
        pat = re.compile(r"保存|更新|登録|削除|ファイル|デジタル|アップロード|画像|追加|公開|非公開")
        for el in p.locator("button, a, label").all():
            try:
                t = (el.inner_text() or "").strip().replace("\n", " ")[:60]
            except Exception:
                continue
            if t and pat.search(t):
                print(f"  {el.evaluate('e => e.tagName')}: {t!r} visible={el.is_visible()}")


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

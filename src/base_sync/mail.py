"""BASE のログインで届く認証メールを Gmail API(読み取り専用)で取得し、認証コード/リンクを取り出す。

使う権限は `gmail.readonly` だけ(メールを読むことしかできない。送信・削除・変更はできない)。
認証情報は環境変数(Actions のシークレット)から読む:
  GMAIL_CLIENT_ID / GMAIL_CLIENT_SECRET / GMAIL_REFRESH_TOKEN
メールの本文・コード・リンクはログに出さない(このリポジトリは public でログが誰にでも見える)。
"""
from __future__ import annotations

import base64
import html
import json
import os
import re
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

TOKEN_URL = "https://oauth2.googleapis.com/token"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"

# BASE からのメールかどうかの目印(差出人・件名・本文のどこかに含まれる。大文字小文字は区別しない)
SENDER_HINTS = ("thebase", "base.ec", "base,inc", "base inc", "ベース")
CODE_WORDS = r"(?:認証コード|確認コード|ワンタイム(?:パスワード|コード)|セキュリティコード|認証番号|確認番号|verification code|code|コード)"


class MailError(RuntimeError):
    pass


@dataclass
class Mail:
    subject: str = ""
    sender: str = ""
    text: str = ""
    received_ms: int = 0
    links: list[str] = field(default_factory=list)


def _http_json(url: str, *, data: dict | None = None, headers: dict | None = None, timeout: int = 30) -> dict:
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (固定の https URL)
        return json.loads(resp.read().decode("utf-8"))


def strip_html(s: str) -> str:
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"[ \t　]+", " ", re.sub(r"\n\s*\n+", "\n", s)).strip()


def extract_code(text: str) -> str | None:
    """本文から認証コード(4〜8桁の数字)を探す。「認証コード」などの語の近くを優先し、無ければ単独の6桁の数字。"""
    m = re.search(CODE_WORDS + r"[^\d]{0,30}(\d{4,8})(?!\d)", text, re.I)
    if m:
        return m.group(1)
    m = re.search(r"(?<![\d.])(\d{6})(?![\d.])", text)
    return m.group(1) if m else None


def extract_links(text: str) -> list[str]:
    """本文のリンクのうち、BASE のもの(認証用の確認リンク候補)。"""
    urls = re.findall(r"https?://[^\s<>\"'）)」]+", text)
    out = []
    for u in urls:
        host = urllib.parse.urlparse(u).netloc.lower()
        if any(h in host for h in ("thebase.com", "thebase.in", "base.shop", "base.ec")) and u not in out:
            out.append(u)
    return out


def _walk_parts(payload: dict):
    yield payload
    for p in payload.get("parts") or []:
        yield from _walk_parts(p)


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")


def parse_message(msg: dict) -> Mail:
    """Gmail API の message(format=full)から、件名・差出人・本文テキスト・リンクを取り出す。"""
    payload = msg.get("payload") or {}
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers") or []}
    plain, htmls = [], []
    for part in _walk_parts(payload):
        data = (part.get("body") or {}).get("data")
        if not data:
            continue
        mt = part.get("mimeType", "")
        if mt == "text/plain":
            plain.append(_decode(data))
        elif mt == "text/html":
            htmls.append(_decode(data))
    raw_html = "\n".join(htmls)
    text = "\n".join(plain) if plain else strip_html(raw_html)
    links = extract_links(text + "\n" + raw_html.replace("&amp;", "&"))
    return Mail(headers.get("subject", ""), headers.get("from", ""), text, int(msg.get("internalDate") or 0), links)


def is_from_base(m: Mail) -> bool:
    hay = f"{m.sender}\n{m.subject}\n{m.text[:400]}".lower()
    return any(h in hay for h in SENDER_HINTS)


class GmailReader:
    def __init__(self, client_id: str, client_secret: str, refresh_token: str, *, fetch=_http_json, sleep=time.sleep, clock=time.time):
        self.client_id, self.client_secret, self.refresh_token = client_id, client_secret, refresh_token
        self._fetch, self._sleep, self._clock = fetch, sleep, clock
        self._token = ""

    @classmethod
    def from_env(cls) -> "GmailReader | None":
        cid, sec, tok = (os.environ.get(k, "").strip() for k in ("GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN"))
        return cls(cid, sec, tok) if cid and sec and tok else None

    def _access_token(self) -> str:
        if not self._token:
            try:
                r = self._fetch(TOKEN_URL, data={"client_id": self.client_id, "client_secret": self.client_secret,
                                                 "refresh_token": self.refresh_token, "grant_type": "refresh_token"})
            except Exception as e:
                raise MailError(f"Gmail のアクセストークンを取得できませんでした(リフレッシュトークンの期限切れ/取り消しの可能性): {e}") from None
            self._token = r.get("access_token", "")
            if not self._token:
                raise MailError("Gmail のアクセストークンが空です")
        return self._token

    def _api(self, path: str, params: dict | None = None) -> dict:
        url = f"{API}/{path}" + (("?" + urllib.parse.urlencode(params)) if params else "")
        try:
            return self._fetch(url, headers={"Authorization": f"Bearer {self._access_token()}"})
        except MailError:
            raise
        except Exception as e:
            raise MailError(f"Gmail API の呼び出しに失敗しました: {e}") from None

    def recent_mails(self, since_ms: int, limit: int = 10) -> list[Mail]:
        """since_ms(エポックミリ秒)以降に届いたメール(新しい順)。"""
        r = self._api("messages", {"q": "newer_than:1d", "maxResults": limit})
        out = []
        for ref in r.get("messages") or []:
            m = parse_message(self._api(f"messages/{ref['id']}", {"format": "full"}))
            if m.received_ms >= since_ms:
                out.append(m)
        return out

    def wait_for_login_mail(self, since: float, timeout: float = 150, interval: float = 6) -> Mail:
        """since(エポック秒)以降に届いた BASE からのメールを待って返す。時間内に届かなければ MailError。"""
        since_ms = int((since - 5) * 1000)  # 時計のずれの余裕
        deadline = self._clock() + timeout
        while True:
            for m in self.recent_mails(since_ms):
                if is_from_base(m) and (extract_code(m.text) or m.links):
                    return m
            if self._clock() >= deadline:
                raise MailError(f"{int(timeout)}秒待っても BASE からの認証メールが届きませんでした")
            self._sleep(interval)


def authorize_locally(client_id: str, client_secret: str, port: int = 8765) -> str:
    """手元PCで1回だけ実行する。ブラウザで Google の許可画面を開き、リフレッシュトークンを返す(画面に表示するだけで保存はしない)。"""
    import http.server
    import threading
    import webbrowser

    redirect = f"http://127.0.0.1:{port}"
    got: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            got.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("<p>許可を受け取りました。このタブは閉じて、ターミナルに戻ってください。</p>".encode())

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.handle_request, daemon=True).start()
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": redirect, "response_type": "code", "scope": SCOPE,
        "access_type": "offline", "prompt": "consent",
    })
    print("次の URL をブラウザで開いて、Gmail の「読み取り」を許可してください(自動で開こうとします):\n" + url)
    try:
        webbrowser.open(url)
    except Exception:
        pass
    for _ in range(600):
        if got:
            break
        time.sleep(1)
    srv.server_close()
    if "code" not in got:
        raise MailError(f"許可のコードを受け取れませんでした: {got.get('error', 'タイムアウト')}")
    r = _http_json(TOKEN_URL, data={"code": got["code"], "client_id": client_id, "client_secret": client_secret,
                                    "redirect_uri": redirect, "grant_type": "authorization_code"})
    if not r.get("refresh_token"):
        raise MailError("リフレッシュトークンが返りませんでした(Google アカウントの「サードパーティのアクセス」で過去の許可を削除して、やり直してください)")
    return r["refresh_token"]


class FileCodeReader:
    """認証コードをファイルで受け取る読み取り役(手元PCの `login-local --code-file` 用)。

    別の手段(たとえば人や Claude が Chrome で Gmail を開いて読んだコード)をファイルに書いてもらい、
    届いたらそれを読んで、ファイルを消す。コードはログに出さない。
    """

    def __init__(self, path: str, timeout: float = 300, interval: float = 1):
        self.path, self.timeout, self.interval = path, timeout, interval

    def clear(self) -> None:
        """古いコードを使わないよう、開始前に消しておく。"""
        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass

    def wait_for_login_mail(self, since: float, timeout: float | None = None, interval: float | None = None) -> Mail:
        deadline = time.time() + (self.timeout if timeout is None else timeout)
        step = self.interval if interval is None else interval
        while time.time() < deadline:
            try:
                with open(self.path, encoding="utf-8") as f:
                    code = f.read().strip()
            except FileNotFoundError:
                code = ""
            if code:
                os.remove(self.path)
                return Mail(subject="認証コード(ファイル)", sender="file", text=f"認証コード {code}", received_ms=int(time.time() * 1000))
            time.sleep(step)
        raise MailError(f"認証コードのファイル({self.path})が時間内に届きませんでした")

import base64

import pytest

from base_sync.mail import (GmailReader, Mail, MailError, extract_code, extract_links, is_from_base, parse_message, strip_html)


def _b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def _msg(body: str, *, subject="【BASE】ログイン認証コードのお知らせ", sender="BASE <no-reply@thebase.in>", ms=2_000_000, html=False):
    part = {"mimeType": "text/html" if html else "text/plain", "body": {"data": _b64(body)}}
    return {"internalDate": str(ms), "payload": {"headers": [{"name": "Subject", "value": subject}, {"name": "From", "value": sender}],
                                                 "mimeType": "multipart/alternative", "parts": [part]}}


def test_extract_code_prefers_word_neighbours():
    assert extract_code("お客様の認証コードは 482913 です。有効期限は10分") == "482913"
    assert extract_code("認証コード:\n  7731\nご利用ありがとうございます 2026") == "7731"
    assert extract_code("Your verification code is 120045.") == "120045"
    assert extract_code("コードはありません") is None


def test_extract_code_falls_back_to_lonely_six_digits_but_not_decimals():
    assert extract_code("ログインしてください 345678 以上") == "345678"
    assert extract_code("金額は 1234567.89 円") is None


def test_extract_links_only_base_hosts():
    t = "確認: https://admin.thebase.com/users/verify?token=abc&x=1 その他 https://example.com/x 以上"
    assert extract_links(t) == ["https://admin.thebase.com/users/verify?token=abc&x=1"]


def test_strip_html_and_parse_html_message():
    assert "認証コード" in strip_html("<p>認証コード<br><b>123456</b></p><script>x()</script>")
    m = parse_message(_msg('<html><body><p>認証コード</p><b>123456</b><a href="https://admin.thebase.com/v?t=1&amp;u=2">確認</a></body></html>', html=True))
    assert m.subject.startswith("【BASE】") and extract_code(m.text) == "123456"
    assert m.links == ["https://admin.thebase.com/v?t=1&u=2"]
    assert is_from_base(m)


def test_is_from_base_rejects_other_senders():
    assert not is_from_base(Mail(subject="請求書", sender="a@example.com", text="今月のご請求"))


class FakeFetch:
    """Gmail API の代わり。messages 一覧と各メッセージを返す。"""

    def __init__(self, batches):
        self.batches, self.calls = batches, 0
        self.token_calls = 0

    def __call__(self, url, *, data=None, headers=None, timeout=30):
        if "oauth2" in url:
            self.token_calls += 1
            assert data["grant_type"] == "refresh_token"
            return {"access_token": "T"}
        assert headers["Authorization"] == "Bearer T"
        batch = self.batches[min(self.calls, len(self.batches) - 1)]
        if url.split("?")[0].endswith("/messages"):
            self.calls += 1
            return {"messages": [{"id": str(i)} for i in range(len(batch))]}
        return batch[int(url.split("/messages/")[1].split("?")[0])]


def test_wait_returns_new_base_mail_and_skips_old_and_foreign():
    old = _msg("認証コード 111111", ms=1_000)  # 開始前のメール
    foreign = _msg("認証コード 222222", subject="お知らせ", sender="x@example.com", ms=9_000_000)
    new = _msg("認証コードは 333333 です", ms=9_000_000)
    f = FakeFetch([[old, foreign, new]])
    r = GmailReader("id", "sec", "rt", fetch=f, sleep=lambda s: None, clock=lambda: 0)
    m = r.wait_for_login_mail(since=1_000)
    assert extract_code(m.text) == "333333" and f.token_calls == 1


def test_wait_polls_until_mail_arrives_then_times_out():
    t = {"now": 0.0}
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        t["now"] += s

    arrive = _msg("認証コード 444444", ms=9_000_000)
    f = FakeFetch([[], [], [arrive]])
    r = GmailReader("id", "sec", "rt", fetch=f, sleep=sleep, clock=lambda: t["now"])
    assert extract_code(r.wait_for_login_mail(since=1_000, timeout=60).text) == "444444"
    assert len(sleeps) == 2
    r2 = GmailReader("id", "sec", "rt", fetch=FakeFetch([[]]), sleep=sleep, clock=lambda: t["now"])
    t["now"] = 0
    with pytest.raises(MailError, match="届きませんでした"):
        r2.wait_for_login_mail(since=1_000, timeout=20)


def test_token_failure_is_reported_without_secrets():
    def boom(url, **k):
        raise RuntimeError("invalid_grant")
    r = GmailReader("id", "sec", "rt", fetch=boom)
    with pytest.raises(MailError) as e:
        r.wait_for_login_mail(since=0)
    assert "期限切れ" in str(e.value) and "sec" not in str(e.value)


def test_from_env(monkeypatch):
    for k in ("GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    assert GmailReader.from_env() is None
    monkeypatch.setenv("GMAIL_CLIENT_ID", "a"); monkeypatch.setenv("GMAIL_CLIENT_SECRET", "b")
    assert GmailReader.from_env() is None  # 1つでも欠けたら未設定
    monkeypatch.setenv("GMAIL_REFRESH_TOKEN", "c")
    assert GmailReader.from_env() is not None

import pytest

from base_sync.sample import inspect_csv, mask_cell, render


@pytest.mark.parametrize("raw,masked", [
    ("090-1234-5678", "999-9999-9999"),
    ("taro@example.com", "xxxx@xxxxxxx.xxx"),
    ("山田太郎", "●●●●"),
    ("Tokyo ABC-12", "Xxxxx XXX-99"),
    ("１２３", "●●●"),  # 全角数字も伏せる
    ("", ""),
])
def test_mask_cell(raw, masked):
    assert mask_cell(raw) == masked


def test_long_cell_is_truncated():
    assert mask_cell("あ" * 100) == "●" * 40 + "…"


def test_no_raw_value_ever_appears_in_output(tmp_path):
    """見本には、元の個人情報(氏名・電話・メール・住所・会社名・URL)が1文字も出ないこと。"""
    f = tmp_path / "a.csv"
    rows = [
        "URL,会社名（商号）,郵便番号,住所,代表者,お問い合わせ電話番号,お問い合わせメールアドレス,未知の新しい列,カテゴリー",
        "https://shop.example.jp/hanako,株式会社花子商店,150-0001,東京都渋谷区神宮前1-2-3,山田花子,03-1234-5678,hanako@secret-mail.jp,秘密のメモ,食品",
        "https://shop.example.jp/taro,,,大阪府大阪市北区1-1,佐藤太郎,090-9999-0000,,,雑貨",
    ]
    f.write_text("\n".join(rows) + "\n", encoding="utf-8")
    text = render(inspect_csv(f, 5), "test")
    for secret in ["hanako", "株式会社花子商店", "150-0001", "渋谷区", "山田花子", "03-1234-5678", "secret-mail", "秘密のメモ",
                   "大阪市", "佐藤太郎", "090-9999-0000", "shop.example.jp", "神宮前"]:
        assert secret not in text, f"{secret!r} が出力に含まれています"
    assert "食品" in text and "雑貨" in text  # カテゴリーだけはそのまま
    assert "データ行: 2" in text and "文字コード: UTF-8" in text


def test_shift_jis_and_crlf_detected(tmp_path):
    f = tmp_path / "s.csv"
    f.write_bytes("会社名,電話\r\n山田商店,03-1111-2222\r\n".encode("cp932"))
    info = inspect_csv(f)
    assert info["encoding"].startswith("Shift_JIS") and info["newline"] == "CRLF" and info["rows"] == 1
    assert "山田" not in render(info, "t") and "03-1111" not in render(info, "t")


def test_fill_rate(tmp_path):
    f = tmp_path / "f.csv"
    f.write_text("a,b\n1,\n2,x\n3,\n4,\n", encoding="utf-8")
    assert inspect_csv(f)["fill_rate"] == [100, 25]


def test_analyze_csv_shows_only_low_cardinality_non_sensitive_columns(tmp_path):
    from base_sync.sample import analyze_csv

    f = tmp_path / "y.csv"
    rows = ["会社名,電話番号,カテゴリー,店舗URL"]
    for i in range(1000):
        rows.append(f"会社{i},03-1234-{i:04d},{'食品' if i % 3 else '家電'},https://x/{i}")
    f.write_text("\n".join(rows) + "\n", encoding="utf-8")
    text = "\n".join(analyze_csv(f))
    assert "データ行数: 1,000" in text
    assert "食品=666" in text and "家電=334" in text  # カテゴリの内訳
    assert "03-1234" not in text and "会社1" not in text and "https://x" not in text  # 個人情報・種類の多い列は中身を出さない
    assert "電話番号: 入力あり 1,000" in text


def test_analyze_focus_column_shows_details_but_never_sensitive_columns(tmp_path):
    from base_sync.sample import analyze_csv

    f = tmp_path / "y.csv"
    rows = ["会社名,電話番号,カテゴリー"]
    for i in range(500):
        rows.append(f"会社{i},03-1234-{i:04d},食品>サブ{i}")  # 値の種類が多い
    f.write_text("\n".join(rows) + "\n", encoding="utf-8")
    plain = "\n".join(analyze_csv(f, max_distinct=50))
    assert "[詳細]" not in plain and "サブ1" not in plain
    text = "\n".join(analyze_csv(f, max_distinct=50, focus=["カテゴリー", "電話番号"]))
    assert "値の種類 500" in text and "'>'=500" in text and "食品>サブ1=1" in text
    assert "03-1234" not in text  # 個人情報の列は focus に指定しても出さない


def test_analyze_unique_and_first_level(tmp_path):
    from base_sync.sample import analyze_csv

    f = tmp_path / "y.csv"
    rows = ["URL,会社名,カテゴリー"]
    for i in range(30):
        rows.append(f"https://s/{i % 10},会社{i % 10},{'食品/米' if i % 2 else '家電/冷蔵庫'}")
    f.write_text("\n".join(rows) + "\n", encoding="utf-8")
    text = "\n".join(analyze_csv(f, focus=["カテゴリー"], unique=["URL", "会社名"]))
    assert "[ユニーク] URL: 10 種類" in text and "[ユニーク] 会社名: 10 種類" in text
    assert "第1階層) 2 種" in text and "食品=15" in text and "家電=15" in text
    assert "https://s/1" not in text and "会社1" not in text

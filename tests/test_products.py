import json

import pytest

from base_sync.products import ProductError, compute_price, count_records, prepare_all
from tests.fakes import FakeS3


@pytest.mark.parametrize("count,price", [
    (123_456, 86_400),   # 86,419.2 → 86,400
    (10_000, 7_000),     # ちょうど
    (1_000, 700),
    (1_429, 1_000),      # 1,000.3 → 1,000
    (1_428, 900),        # 999.6 → 900(切り捨て)
    (142, 0),            # 99.4 → 0
])
def test_compute_price(count, price):
    assert compute_price(count) == price


def test_count_records_utf8_bom_and_blank_lines(tmp_path):
    f = tmp_path / "a.csv"
    f.write_bytes("﻿id,name\n1,\"a\nb\"\n2,c\n\n3,d\n".encode("utf-8"))  # 引用符内の改行は1件
    assert count_records(f) == 3
    assert count_records(f, has_header=False) == 4


def test_count_records_shift_jis(tmp_path):
    f = tmp_path / "s.csv"
    f.write_bytes("氏名,電話\n山田,090\n鈴木,080\n".encode("cp932"))
    assert count_records(f) == 2


def test_prepare_all(tmp_path):
    s3 = FakeS3()
    rows = "".join(f"{i},x\n" for i in range(2000))
    s3.put("csv/au.csv", ("id,v\n" + rows).encode())
    spec = tmp_path / "p.csv"
    spec.write_text("s3_key,source,name,format,slug\ncsv/au.csv,au,法人名簿全件データ,CSV,au\n", encoding="utf-8")
    [info] = prepare_all(s3, "b", str(spec), tmp_path / "out")
    assert (info["count"], info["price"]) == (2000, 1400)
    assert (tmp_path / "out/au/image.png").exists()
    saved = json.loads((tmp_path / "out/au/product.json").read_text(encoding="utf-8"))
    assert saved["title"] == "au法人名簿全件データ(CSVデータ/約2,000件)" and saved["columns"] == ["id", "v"]
    assert "id\nv" in saved["description"] and "約2,000件" in saved["description"]


def test_too_few_rows_is_error(tmp_path):
    s3 = FakeS3(); s3.put("csv/au.csv", b"id\n1\n2\n")
    spec = tmp_path / "p.csv"
    spec.write_text("s3_key,source,name\ncsv/au.csv,au,データリスト\n", encoding="utf-8")
    with pytest.raises(ProductError):
        prepare_all(s3, "b", str(spec), tmp_path / "out")


@pytest.mark.parametrize("n,expected", [(5185, 5200), (5149, 5100), (5150, 5200), (3000, 3000), (49, 0), (11300, 11300)])
def test_approx_count(n, expected):
    from base_sync.products import approx_count
    assert approx_count(n) == expected


def test_title_matches_existing_store_style():
    from base_sync.products import ProductSpec, build_title
    p = ProductSpec("k", "au PAY マーケット", "法人名簿全件データ", "CSV", "au")
    assert build_title(p, 5185) == "au PAY マーケット法人名簿全件データ(CSVデータ/約5,200件)"


def test_header_only_never_reads_rows(tmp_path):
    from base_sync.products import read_header
    f = tmp_path / "h.csv"
    f.write_bytes("会社名,住所,電話番号\n山田商店,東京,03\n".encode("cp932"))
    assert read_header(f) == ["会社名", "住所", "電話番号"]


def test_acquired_date_uses_jst():
    from datetime import datetime, timezone
    from base_sync.products import acquired_date, jp_date
    # UTC 2026-11-30 20:00 = JST 2026-12-01 05:00
    d = acquired_date(datetime(2026, 11, 30, 20, 0, tzinfo=timezone.utc))
    assert d.isoformat() == "2026-12-01" and jp_date(d) == "2026年12月1日"


def test_description_and_product_json_include_acquired_date(tmp_path):
    from datetime import datetime, timezone
    s3 = FakeS3()
    s3.put("csv/au.csv", b"id\n1\n" * 3000, when=datetime(2026, 11, 30, 20, 0, tzinfo=timezone.utc))
    spec = tmp_path / "p.csv"
    spec.write_text("s3_key,source,name,format,slug\ncsv/au.csv,au,法人名簿全件データ,CSV,au\n", encoding="utf-8")
    [info] = prepare_all(s3, "b", str(spec), tmp_path / "out")
    assert info["acquired_on"] == "2026-12-01"
    first_two = info["description"].split("\n")[:2]
    assert first_two[0].endswith("CSVファイルです。")
    assert first_two[1] == "（データ取得日 2026.12.01）"  # 概要の直後の行
    assert "■データ取得日" not in info["description"]


def _pii_csv(tmp_path, enc="utf-8-sig", newline="\r\n"):
    f = tmp_path / "au.csv"
    rows = ["URL,会社名（商号）,郵便番号,住所,代表者,ストア名,お問い合わせ電話番号,カテゴリー"] + \
           [f"https://x.example/{i},会社{i},,東京都{i},,店{i},03-0000-000{i}," for i in range(8)]
    f.write_bytes(newline.join(rows).encode(enc) + newline.encode())
    return f


def test_filled_columns_excludes_all_empty_columns(tmp_path):
    from base_sync.products import filled_columns
    assert filled_columns(_pii_csv(tmp_path)) == ["URL", "会社名（商号）", "住所", "ストア名", "お問い合わせ電話番号"]


def test_make_sample_csv_keeps_top5_and_format(tmp_path):
    from base_sync.products import make_sample_csv
    src = _pii_csv(tmp_path)
    dest = tmp_path / "sample.csv"
    assert make_sample_csv(src, dest, 5) == 5
    raw = dest.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and b"\r\n" in raw          # 元と同じ BOM・改行
    lines = raw.decode("utf-8-sig").split("\r\n")
    assert lines[0].startswith("URL,") and lines[1].startswith("https://x.example/0,") and lines[5].startswith("https://x.example/4,")
    assert lines[6] == ""  # 6件目以降は含まない(末尾の改行のみ)


def test_make_sample_csv_shift_jis(tmp_path):
    from base_sync.products import make_sample_csv
    src = _pii_csv(tmp_path, enc="cp932", newline="\n")
    dest = tmp_path / "s.csv"
    make_sample_csv(src, dest, 3)
    assert dest.read_bytes().decode("cp932").count("\n") == 4  # ヘッダー+3件


def test_description_has_sample_link_between_columns_and_delivery():
    from base_sync.products import ProductSpec, build_description
    p = ProductSpec("k", "au PAY マーケット", "法人名簿全件データ", "CSV", "au")
    d = build_description(p, 5185, ["URL", "住所"], None, "https://b.s3.ap-northeast-1.amazonaws.com/sample_aupay.csv")
    assert d.index("■データに含まれている項目") < d.index("■サンプルデータ") < d.index("■商品送付方法")
    assert "https://b.s3.ap-northeast-1.amazonaws.com/sample_aupay.csv" in d


def test_prepare_excludes_empty_columns_and_creates_sample(tmp_path):
    s3 = FakeS3()
    s3.put("csv/au.csv", _pii_csv(tmp_path).read_bytes())
    # 件数が少なすぎて 0 円にならないよう、行を増やす
    body = _pii_csv(tmp_path).read_bytes() + b"".join(f"https://x/{i},c,,t,,s,03-1,\r\n".encode() for i in range(200, 1700))
    s3.put("csv/au.csv", body)
    spec = tmp_path / "p.csv"
    spec.write_text("s3_key,source,name,format,slug\ncsv/au.csv,au,法人名簿全件データ,CSV,au\n", encoding="utf-8")
    [info] = prepare_all(s3, "b", str(spec), tmp_path / "out", "listshop-sample", "ap-northeast-1")
    assert info["columns"] == ["URL", "会社名（商号）", "住所", "ストア名", "お問い合わせ電話番号"]
    assert info["empty_columns"] == ["郵便番号", "代表者", "カテゴリー"]
    assert info["sample_url"] == "https://listshop-sample.s3.ap-northeast-1.amazonaws.com/sample_au.csv"
    assert "代表者" not in info["description"] and info["sample_url"] in info["description"]
    assert (tmp_path / "out/au/sample_au.csv").exists() and info["sample_rows"] == 5
    import json
    pub = json.loads((tmp_path / "out/au/product.json").read_text(encoding="utf-8"))
    assert "sample_path" not in pub and "csv_path" not in pub


def test_publish_sample_verifies_public_url(tmp_path, monkeypatch):
    import io, urllib.request
    from base_sync.products import publish_sample
    s3 = FakeS3()
    f = tmp_path / "s.csv"; f.write_bytes(b"a,b\n1,2\n")

    class R(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): pass
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout=0: R(b"a,b\n1,2\n"))
    publish_sample(s3, "pub", "s.csv", f, "https://pub.s3/s.csv")
    assert s3.objs["s.csv"][0] == b"a,b\n1,2\n"

    def forbidden(url, timeout=0): raise OSError("HTTP Error 403: Forbidden")
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    with pytest.raises(ProductError, match="公開URLから取得できません"):
        publish_sample(s3, "pub", "s.csv", f, "https://pub.s3/s.csv")


def test_products_theme_column_and_validation(tmp_path):
    import pytest
    from base_sync.products import ProductError, load_products

    f = tmp_path / "p.csv"
    f.write_text("s3_key,source,name,format,slug,theme\nshops/ana/ana_latest.csv,ANA Mall,法人名簿全件データ,CSV,ana,ana\n"
                 "shops/a/a_latest.csv,au,法人名簿,CSV,a,\n", encoding="utf-8")
    ps = load_products(str(f))
    assert [p.theme for p in ps] == ["ana", "orange"]
    f.write_text("s3_key,source,name,theme\nk,s,n,pink\n", encoding="utf-8")
    with pytest.raises(ProductError, match="theme"):
        load_products(str(f))


def test_fixed_price_overrides_formula_and_repo_config_is_valid(tmp_path):
    from pathlib import Path

    from base_sync.products import ProductError, load_products

    s3 = FakeS3()
    s3.put("csv/c.csv", ("id,v\n" + "".join(f"{i},x\n" for i in range(2000))).encode())
    spec = tmp_path / "p.csv"
    spec.write_text("s3_key,source,name,format,slug,price\ncsv/c.csv,カラーミーショップ,法人名簿全件データ,CSV,c,11000\n", encoding="utf-8")
    [info] = prepare_all(s3, "b", str(spec), tmp_path / "out")
    assert info["price"] == 11000 and info["count"] == 2000  # 件数×0.7 なら 1,400円だが、固定価格を使う
    spec.write_text("s3_key,source,name,price\nk,s,n,abc\n", encoding="utf-8")
    with pytest.raises(ProductError, match="price"):
        load_products(str(spec))
    root = Path(__file__).parent.parent / "config"
    ps = {p.slug: p for p in load_products(str(root / "products.csv"))}
    assert ps["colorme"].price == 11000 and ps["colorme"].upload_name == "colorme.csv" and ps["au"].price == 0
    assert "shops/colorme/colorme_latest.csv,65002994,colorme.csv" in (root / "mapping.csv").read_text(encoding="utf-8")


def test_unit_price_and_note_in_description_and_price(tmp_path):
    from base_sync.products import ProductSpec, build_description, coverage_text, fill_rates, load_products, unit_rate
    assert unit_rate("0.45") == (9, 20)
    with pytest.raises(Exception):
        unit_rate("abc")
    f = tmp_path / "s.csv"
    f.write_bytes("URL,会社名（商号）,住所,代表者\r\nhttps://a,A社,東京,\r\nhttps://b,,,\r\nhttps://c,C社,,\r\nhttps://d,,,\r\n".encode("utf-8-sig"))
    rows, rates = fill_rates(f)
    assert rows == 4 and rates["会社名（商号）"] == 2 and rates["住所"] == 1 and rates["代表者"] == 0
    cov = coverage_text(rows, rates)
    assert cov == "会社名（商号） 50% / 住所 25%"
    p = ProductSpec("k", "Shopify", "法人名簿全件データ", "CSV", "shopify", note="網羅性が低いです。")
    d = build_description(p, 8859, ["URL"], None, "", cov)
    assert "■ご注意(情報の網羅性について)\n網羅性が低いです。\n主な項目の入力率(全8,900件中): 会社名（商号） 50% / 住所 25%" in d
    assert d.index("■ご注意") < d.index("■データに含まれている項目")
    assert "■ご注意" not in build_description(ProductSpec("k", "au", "x", "CSV", "au"), 8859, ["URL"])
    spec = tmp_path / "p.csv"
    spec.write_text('s3_key,source,name,unit_price,note\nk,Shopify,x,0.45,"a,b"\n', encoding="utf-8")
    [lp] = load_products(str(spec))
    assert lp.unit_price == "0.45" and lp.note == "a,b" and lp.price == 0


def test_prepare_prices_by_unit_price_on_displayed_count(tmp_path):
    s3 = FakeS3()
    body = ("URL,会社名（商号）,住所\r\n" + "".join(f"https://x/{i},c,t\r\n" for i in range(8859))).encode("utf-8-sig")
    s3.put("csv/sh.csv", body)
    spec = tmp_path / "p.csv"
    spec.write_text("s3_key,source,name,format,slug,unit_price,note\ncsv/sh.csv,Shopify,法人名簿全件データ,CSV,sh,0.45,注意\n", encoding="utf-8")
    [info] = prepare_all(s3, "b", str(spec), tmp_path / "out", "listshop-sample", "ap-northeast-1")
    assert info["count_display"] == 8900 and info["price"] == 4000  # 8,900 × 0.45 = 4,005 → 4,000
    assert "■ご注意" in info["description"] and "会社名（商号） 100%" in info["description"]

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

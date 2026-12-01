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
    spec.write_text("s3_key,source,name,format,slug\ncsv/au.csv,au,データリスト,CSV,au\n", encoding="utf-8")
    [info] = prepare_all(s3, "b", str(spec), tmp_path / "out")
    assert (info["count"], info["price"]) == (2000, 1400)
    assert (tmp_path / "out/au/image.png").exists()
    saved = json.loads((tmp_path / "out/au/product.json").read_text(encoding="utf-8"))
    assert "2,000件" in saved["title"] and "1,400円" in saved["description"]


def test_too_few_rows_is_error(tmp_path):
    s3 = FakeS3(); s3.put("csv/au.csv", b"id\n1\n2\n")
    spec = tmp_path / "p.csv"
    spec.write_text("s3_key,source,name\ncsv/au.csv,au,データリスト\n", encoding="utf-8")
    with pytest.raises(ProductError):
        prepare_all(s3, "b", str(spec), tmp_path / "out")

import csv
from pathlib import Path

import pytest

from base_sync.products import ProductError
from base_sync.regions import (PREF_REGION, REGIONS, build_description, build_regions, load_region_products, load_sources,
                               prefecture_of, region_title, title_count)

HEAD = "URL,会社名（商号）,郵便番号,住所,代表者,ストア名,ストア名（フリガナ）,運営責任者,お問い合わせ電話番号,お問い合わせメールアドレス,カテゴリー"


def _csv(path: Path, rows: list[str]) -> Path:
    path.write_text("﻿" + "\r\n".join([HEAD, *rows]) + "\r\n", encoding="utf-8")
    return path


def test_all_47_prefectures_belong_to_exactly_one_region():
    prefs = [p for ps in REGIONS.values() for p in ps]
    assert len(prefs) == 47 == len(set(prefs)) == len(PREF_REGION)
    # 既存の商品の説明文のとおり: 新潟は中部、三重は近畿
    assert PREF_REGION["新潟県"] == "中部" and PREF_REGION["三重県"] == "近畿" and PREF_REGION["沖縄県"] == "九州・沖縄"


@pytest.mark.parametrize("addr,pref", [
    ("東京都千代田区1-1", "東京都"), ("〒100-0001 東京都千代田区", "東京都"), ("  京都府京都市中京区", "京都府"),
    ("北海道札幌市", "北海道"), ("神奈川県横浜市", "神奈川県"), ("鹿児島県鹿児島市", "鹿児島県"), ("100-0001 大阪府大阪市", "大阪府"),
    ("", None), ("海外 USA", None), (None, None),
])
def test_prefecture_of(addr, pref):
    assert prefecture_of(addr) == pref


def test_title_helpers():
    assert region_title("北海道・東北", 4400) == "北海道・東北地方　法人名簿データ(CSVデータ/約4,400件)"
    assert title_count("中部地方　法人名簿データ(CSVデータ/約10,000件)") == 10000
    assert title_count("北海道・東北地方　法人名簿データ(CSVデータ/約4400件)") == 4400
    assert title_count("件数なし") is None


def test_build_regions_merges_malls_dedupes_and_drops_empty_columns(tmp_path):
    y = _csv(tmp_path / "y.csv", [
        "https://y/1,A社,〒1,東京都港区,代表,店A,テンエー,責任,03-1,a@x.jp,ファッション/服",
        "https://y/1,A社,〒1,東京都港区,代表,店A,テンエー,責任,03-1,a@x.jp,食品/米",  # 同じ店舗の別カテゴリー
        "https://y/2,B社,〒1,新潟県新潟市,代表,店B,テンビー,責任,025-1,b@x.jp,食品/米",
        "https://y/3,C社,〒1,海外,代表,店C,テンシー,責任,0-1,c@x.jp,食品/米",  # 都道府県が分からない
    ])
    c = _csv(tmp_path / "c.csv", [
        "https://c/1,D社,,東京都新宿区,,店D,,責任D,03-2,d@x.jp,",
        "https://c/1,D社,,東京都新宿区,,店D,,責任D,03-2,d@x.jp,",  # 完全に同じ行
        "https://c/2,E社,〒2,三重県津市,,店E,,責任E,059-1,e@x.jp,",
    ])
    out = build_regions([("Y", y), ("C", c)], tmp_path / "out")
    assert out.pop("_unmapped") == {"Y": 1}
    assert set(out) == {"関東", "中部", "近畿"}
    kanto = out["関東"]
    assert kanto["rows"] == 2 and kanto["malls"] == {"Y": 1, "C": 1} and kanto["prefs"] == {"東京都": 2}
    assert out["中部"]["prefs"] == {"新潟県": 1} and out["近畿"]["prefs"] == {"三重県": 1}
    raw = kanto["path"].read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and b"\r\n" in raw
    rows = list(csv.DictReader(kanto["path"].read_text(encoding="utf-8-sig").splitlines()))
    assert [r["取得元"] for r in rows] == ["Y", "C"] and all(r["都道府県"] == "東京都" for r in rows)
    assert rows[0]["カテゴリー"] == "ファッション | 食品" and rows[1]["カテゴリー"] == ""  # 店舗×カテゴリーの行は1店舗1行にまとめる
    # 近畿は Yahoo の行がない(カラーミーのみ)でも、全行が空欄の列(代表者・フリガナ・カテゴリー)は載せない
    assert out["近畿"]["columns"] == ["取得元", "都道府県", "URL", "会社名（商号）", "郵便番号", "住所", "ストア名", "運営責任者", "お問い合わせ電話番号", "お問い合わせメールアドレス"]


def test_build_regions_orders_rows_north_to_south_then_by_source(tmp_path):
    y = _csv(tmp_path / "y.csv", ["https://y/1,A,,神奈川県横浜市,,a,,r,1,a@x,", "https://y/2,B,,東京都港区,,b,,r,1,b@x,", "https://y/3,C,,茨城県水戸市,,c,,r,1,c@x,"])
    c = _csv(tmp_path / "c.csv", ["https://c/1,D,,東京都新宿区,,d,,r,1,d@x,"])
    out = build_regions([("Y", y), ("C", c)], tmp_path / "out")
    rows = list(csv.DictReader(out["関東"]["path"].read_text(encoding="utf-8-sig").splitlines()))
    assert [r["都道府県"] for r in rows] == ["茨城県", "東京都", "東京都", "神奈川県"] and [r["取得元"] for r in rows][1:3] == ["Y", "C"]


def test_build_regions_requires_url_and_address_columns(tmp_path):
    bad = tmp_path / "bad.csv"
    bad.write_text("名前,所在地\nA,東京都\n", encoding="utf-8")
    with pytest.raises(ProductError):
        build_regions([("X", bad)], tmp_path / "out")


def test_load_sources_and_products_validate(tmp_path):
    s = tmp_path / "s.csv"
    s.write_text("# c\nlabel,s3_key\nA,a.csv\nB,b.csv\n", encoding="utf-8")
    assert [x.label for x in load_sources(str(s))] == ["A", "B"]
    s.write_text("label,s3_key\nA,a.csv\nA,b.csv\n", encoding="utf-8")
    with pytest.raises(ProductError):
        load_sources(str(s))
    p = tmp_path / "p.csv"
    p.write_text("region,base_item_id,file_stem,slug,price\n関東,1,,kanto,rate:0.7/100\n", encoding="utf-8")
    got = load_region_products(str(p))
    assert got[0].file_stem == "法人名簿_関東地方" and got[0].price == "rate:0.7/100"
    for bad in ["九州,1,,k,auto", "関東,,,k,auto", "関東,1,,K!,auto", "関東,1,,k,auto\n関東,2,,k2,auto"]:
        p.write_text("region,base_item_id,file_stem,slug,price\n" + bad + "\n", encoding="utf-8")
        with pytest.raises(ProductError):
            load_region_products(str(p))


def test_real_config_files_are_valid_and_cover_all_regions():
    root = Path(__file__).resolve().parent.parent / "config"
    products = load_region_products(str(root / "regions.csv"))
    assert {p.region for p in products} == set(REGIONS) and all(p.price == "rate:0.7/100" for p in products)
    assert [s.label for s in load_sources(str(root / "region_sources.csv"))] == ["Yahoo!ショッピング", "カラーミーショップ", "au PAY マーケット", "楽天市場"]


def test_build_description_has_counts_dates_malls_prefectures_and_link():
    d = build_description("中部", 10000, [("Yahoo!ショッピング", "2026.12.02"), ("カラーミーショップ", "2026.12.06")],
                          ["Yahoo!ショッピング", "カラーミーショップ"], ["取得元", "都道府県", "URL"], ["新潟県", "富山県"], "https://x/s.csv")
    assert "約10,000件" in d and "新潟県、富山県のデータを含んでいます" in d and "Yahoo!ショッピング 2026.12.02 / カラーミーショップ 2026.12.06" in d
    assert "Yahoo!ショッピング、カラーミーショップのデータを、1つのCSVファイル" in d and "https://x/s.csv" in d and "取得元\n都道府県\nURL" in d

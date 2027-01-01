from pathlib import Path

from base_sync.yahoo import group_stats, load_groups


def test_load_groups_and_stats(tmp_path):
    g = tmp_path / "g.csv"
    g.write_text("# c\nname,group,check\nメンズファッション,ファッション,\n腕時計、アクセサリー,ファッション,\n米、雑穀、粉類,食品,\n", encoding="utf-8-sig")
    groups = load_groups(str(g))
    f = tmp_path / "y.csv"
    f.write_text("URL,会社名（商号）,カテゴリー\nhttps://a,A,メンズファッション/その他\nhttps://a,A,腕時計、アクセサリー/腕時計\n"
                 "https://b,B,米、雑穀、粉類/雑穀\nhttps://c,C,未知/x\n", encoding="utf-8")
    st = group_stats(f, groups)
    assert st["total"] == 4 and st["rows"] == {"ファッション": 2, "食品": 1}
    assert st["stores"] == {"ファッション": 1, "食品": 1} and st["unmapped"] == {"未知": 1}


def test_repo_groups_file_is_valid_and_has_23_groups():
    groups = load_groups(str(Path(__file__).parent.parent / "config" / "yahoo_groups.csv"))
    assert len(set(groups.values())) == 23 and len(groups) >= 340
    assert groups["アルコール用品"] == groups["喫煙具、ライター"] == "嗜好品"
    assert groups["業務用エアコン"] == "家電" and groups["ゲーム"] == "ゲーム、おもちゃ"


def test_repo_products_file_matches_groups():
    from base_sync.yahoo import FULL_GROUP, load_yahoo_products

    root = Path(__file__).parent.parent / "config"
    groups = set(load_groups(str(root / "yahoo_groups.csv")).values())
    prods = load_yahoo_products(str(root / "yahoo_products.csv"))
    assert {p.group for p in prods} - {FULL_GROUP} == groups
    full = [p for p in prods if p.is_full][0]
    assert full.base_item_id == "64555571" and not full.image_only and full.price is None and full.rate == (9, 20, 1000)
    new = [p for p in prods if not p.base_item_id]
    assert [p.group for p in new] == ["嗜好品"] and new[0].slug == "shikohin" and new[0].price is None


def test_group_of_prefers_second_level_key():
    from base_sync.yahoo import group_of, sub_name

    g = {"ドリンク、水、お酒": "食品", "ドリンク、水、お酒/お酒": "嗜好品", "アルコール用品": "嗜好品"}
    assert group_of("ドリンク、水、お酒/お酒/日本酒", g) == "嗜好品" and sub_name("ドリンク、水、お酒/お酒/日本酒", g) == "お酒"
    assert group_of("ドリンク、水、お酒/水", g) == "食品" and sub_name("ドリンク、水、お酒/水", g) == "ドリンク、水、お酒"
    assert group_of("アルコール用品/グラス", g) == "嗜好品" and group_of("未知/x", g) is None


def test_detail_stats_counts_second_level_without_store_info(tmp_path):
    from base_sync.yahoo import detail_stats

    f = tmp_path / "y.csv"
    f.write_text("URL,カテゴリー\nhttps://a,A/x/1\nhttps://a,A/x/2\nhttps://b,A/y\nhttps://c,B/z\n", encoding="utf-8")
    d = detail_stats(f, ["A"])
    assert d == {"A": {"x": [2, {"https://a"}], "y": [1, {"https://b"}]}}


def test_price_rate_rule_parses(tmp_path):
    from base_sync.yahoo import load_yahoo_products

    p = tmp_path / "p.csv"
    p.write_text("group,base_item_id,file_stem,theme,price,slug,mode,count\nX,12,X,crimson,rate:0.45/1000,,,\nY,13,Y,crimson,auto,,,\n", encoding="utf-8")
    x, y = load_yahoo_products(str(p))
    assert x.price is None and x.rate == (9, 20, 1000) and y.rate == (7, 10, 100)
    n = 35500
    assert n * x.rate[0] // x.rate[1] // x.rate[2] * x.rate[2] == 15000  # 35,500件 × 0.45 = 15,975円 → 1000円未満切り捨て


def test_load_yahoo_products_validates(tmp_path):
    import pytest

    from base_sync.products import ProductError
    from base_sync.yahoo import load_yahoo_products

    p = tmp_path / "p.csv"
    p.write_text("group,base_item_id,file_stem,theme,price,slug\nX,,X,crimson,auto,\n", encoding="utf-8")
    with pytest.raises(ProductError, match="slug"):
        load_yahoo_products(str(p))
    p.write_text("group,base_item_id,file_stem,theme,price,slug\nX,12,X,crimson,abc,\n", encoding="utf-8")
    with pytest.raises(ProductError, match="price"):
        load_yahoo_products(str(p))


def test_split_groups_dedupes_by_store_and_joins_first_levels(tmp_path):
    from base_sync.yahoo import make_zip, split_groups

    g = tmp_path / "g.csv"
    g.write_text("name,group\nメンズファッション,ファッション\n腕時計、アクセサリー,ファッション\n米,食品\n", encoding="utf-8-sig")
    groups = load_groups(str(g))
    f = tmp_path / "y.csv"
    f.write_bytes("﻿URL,会社名（商号）,カテゴリー\r\nhttps://a,A,メンズファッション/x\r\nhttps://a,A,メンズファッション/y\r\nhttps://a,A,腕時計、アクセサリー/z\r\n"
                  "https://b,B,メンズファッション/x\r\nhttps://c,C,米/x\r\n".encode("utf-8"))
    res = split_groups(f, groups, tmp_path / "out")
    assert res["ファッション"]["stores"] == 2 and res["食品"]["stores"] == 1
    assert res["ファッション"]["subcategories"] == ["メンズファッション", "腕時計、アクセサリー"]
    raw = res["ファッション"]["path"].read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and b"\r\n" in raw
    text = raw.decode("utf-8-sig")
    assert "メンズファッション | 腕時計、アクセサリー" in text and text.count("https://a") == 1
    make_zip(res["ファッション"]["path"], tmp_path / "x.zip", "ファッション.csv")
    import zipfile
    assert zipfile.ZipFile(tmp_path / "x.zip").namelist() == ["ファッション.csv"]


def test_split_groups_rejects_unmapped_category(tmp_path):
    import pytest
    from base_sync.products import ProductError
    from base_sync.yahoo import split_groups

    f = tmp_path / "y.csv"
    f.write_text("URL,カテゴリー\nhttps://a,未知/x\n", encoding="utf-8")
    with pytest.raises(ProductError, match="対応表にない"):
        split_groups(f, {"食品": "食品"}, tmp_path / "o")


def test_new_title_and_description_keep_existing_format():
    import pytest
    from base_sync.products import ProductError
    from base_sync.yahoo import new_description, new_title

    assert new_title("Yahoo!ショッピング　ファッションカテゴリ法人名簿データ(CSVデータ/約5600件)", 8360) == \
        "Yahoo!ショッピング　ファッションカテゴリ法人名簿データ(CSVデータ/約8360件)"
    assert new_title("X(CSVデータ/約5,600件)", 8360) == "X(CSVデータ/約8,360件)"
    old = ("Yahoo!ショッピング「ファッション」カテゴリに出品している企業のリストです。約5600件のデータが入っているCSVファイルです。\n\n\n"
           "■データに含まれている項目\nURL\n\n\n■サンプルデータ\nサンプルデータはこちらをクリックしてください。\nhttps://x/sample.csv\n\n\n"
           "■データに含まれるサブカテゴリー\nメンズファッション、腕時計\n\n■商品送付方法\n商品購入後、データをダウンロードいただけます。")
    new = new_description(old, 8360, "2026.12.02", ["レディースファッション", "メンズファッション"])
    assert "約8360件のデータ" in new and "（データ取得日 2026.12.02）" in new
    assert "https://x/sample.csv" in new and "■商品送付方法\n商品購入後" in new  # 他の文章は変えない
    assert "■データに含まれるサブカテゴリー\nレディースファッション、メンズファッション\n\n■商品送付方法" in new
    assert new_description(new, 9000, "2026.12.03", ["A"]).count("データ取得日") == 1  # 2回目は日付を置き換える
    with pytest.raises(ProductError):
        new_description("件数なし", 1, "2026.12.02", [])


def test_refresh_columns_updates_column_list_and_gbiz_rates():
    from base_sync.yahoo import GBIZ_HEADING, gbiz_block, refresh_columns

    old = ("Yahoo!ショッピング「ファッション」カテゴリに出品している企業のリストです。約5600件のデータが入っているCSVファイルです。\n\n\n"
           "■データに含まれている項目\nURL\n会社名（商号）\n\n\n■サンプルデータ\nサンプルデータはこちらをクリックしてください。\nhttps://x/sample.csv\n\n\n"
           "■商品送付方法\n商品購入後、データをダウンロードいただけます。")
    rates = {"URL": 1000, "会社名（商号）": 1000, "法人番号": 700, "従業員数": 140, "商標件数": 5, "処分歴": 3, "表彰": 0}
    cols = [c for c, n in rates.items() if n]
    new = refresh_columns(old, cols, 1000, rates)
    assert "■データに含まれている項目\nURL\n会社名（商号）\n法人番号\n従業員数\n商標件数\n処分歴\n\n\n" + GBIZ_HEADING in new
    assert "法人番号 70% / 従業員数 14% / 商標件数 1%未満 / 処分歴 1%未満" in new
    assert "全1,000件中" in new and "/ 表彰" not in new  # 0件の項目は載せない
    assert "■サンプルデータ\nサンプルデータはこちらをクリックしてください。\nhttps://x/sample.csv\n\n\n■商品送付方法" in new  # 他の文章は変えない
    assert refresh_columns(new, cols, 1000, rates) == new  # 2回かけても同じ(入力率の段落は置き換わる)
    # 項目の段落がない書式は変えない
    assert refresh_columns("項目なし", cols, 1000, rates) == "項目なし"
    # gBizINFO の列がなければ段落は付かない
    assert gbiz_block(1000, {"URL": 1000}) == ""


def test_joined_categories_one_row_per_store_like_rakuten(tmp_path):
    """楽天は1店舗1行で、カテゴリーが「 | 」でつながっている。店舗は、出ているグループそれぞれに入る。"""
    from base_sync.yahoo import split_groups

    g = tmp_path / "g.csv"
    g.write_text("name,group\n食品,食品\nファッション,ファッション\n本,本\n", encoding="utf-8-sig")
    groups = load_groups(str(g))
    f = tmp_path / "r.csv"
    f.write_bytes("﻿URL,会社名（商号）,カテゴリー\r\nhttps://a,A,食品/米 | ファッション/靴\r\nhttps://b,B,食品/麺\r\nhttps://c,C,\r\nhttps://d,D,本/漫画\r\n".encode("utf-8"))
    st = group_stats(f, groups)
    assert st["stores"]["食品"] == 2 and st["stores"]["ファッション"] == 1
    assert st["unmapped"] == {"(カテゴリーなし)": 1} and st["total"] == 4
    res = split_groups(f, groups, tmp_path / "out", skip_unlabeled=True)
    assert res["食品"]["stores"] == 2 and res["ファッション"]["stores"] == 1 and res["本"]["stores"] == 1
    assert res["食品"]["subcategories"] == ["食品"]


def test_repo_rakuten_groups_and_products_match():
    from base_sync.yahoo import load_yahoo_products

    groups = load_groups("config/rakuten_groups.csv")
    products = load_yahoo_products("config/rakuten_products.csv")
    assert len(groups) == 38 and len(products) == 13
    assert set(groups.values()) == {p.group for p in products}
    assert all(p.base_item_id.isdigit() and p.slug.startswith("rakuten_") for p in products)

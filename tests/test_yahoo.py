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


def test_repo_groups_file_is_valid_and_has_22_groups():
    groups = load_groups(str(Path(__file__).parent.parent / "config" / "yahoo_groups.csv"))
    assert len(set(groups.values())) == 22 and len(groups) >= 340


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

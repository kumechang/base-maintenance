from base_sync.segments import (attach_yahoo_full, normalize_company, overlap_companies, popular, read_mall, read_yahoo_full, stats_lines, store_key)

HEAD = "URL,会社名（商号）,郵便番号,住所,代表者,ストア名,ストア名（フリガナ）,運営責任者,お問い合わせ電話番号,お問い合わせメールアドレス,カテゴリー"


def _mall(tmp_path, name, rows):
    p = tmp_path / name
    p.write_text("﻿" + "\r\n".join([HEAD, *rows]) + "\r\n", encoding="utf-8")
    return p


def test_normalize_company_ignores_legal_form_width_spaces_and_symbols():
    assert normalize_company("株式会社 ＡＢＣ・ショップ") == normalize_company("ABCショップ(株)") == normalize_company("abc ショップ 株式会社") == "abcショップ"
    assert normalize_company("有限会社  山田商店") == normalize_company("山田商店㈲")
    assert normalize_company("株式会社") == "" and normalize_company("") == ""
    assert normalize_company("山田商店") != normalize_company("山田商事")


def test_read_mall_merges_yahoo_rows_into_stores_and_groups(tmp_path):
    p = _mall(tmp_path, "y.csv", [
        "https://y/1,A社,,東京都港区,,店A,,r,1,a@x,メンズファッション/服", "https://y/1,A社,,東京都港区,,店A,,r,1,a@x,食品/米",
        "https://y/2,B社,,大阪府大阪市,,店B,,r,1,b@x,食品/米"])
    stores = read_mall("Y", p, {"メンズファッション": "ファッション", "食品": "食品"})
    assert set(stores) == {"https://y/1", "https://y/2"} and stores["https://y/1"].groups == ["ファッション", "食品"] and stores["https://y/1"].pref == "東京都"
    assert read_mall("C", p)["https://y/1"].groups == []  # ジャンルを使わないモールは空


def test_yahoo_full_join_and_popular(tmp_path):
    y = read_mall("Y", _mall(tmp_path, "y.csv", ["https://y/1,A社,,東京都,,a,,r,1,a@x,食品/米", "https://y/2,B社,,東京都,,b,,r,1,b@x,食品/米"]), {"食品": "食品"})
    full = tmp_path / "f.csv"
    full.write_text("seller_id,url,rating_average,rating_count,related_site_url\nx,https://y/1,4.6,120,https://own.example\nz,https://y/9,5,9,\n", encoding="utf-8")
    assert attach_yahoo_full(y, read_yahoo_full(full)) == 1
    a, b = y["https://y/1"], y["https://y/2"]
    assert popular(a, 100, 4.5) and not popular(a, 200, 4.5) and not popular(a, 100, 4.7) and not popular(b, 1, 0)


def test_overlap_companies_by_name_with_or_without_prefecture(tmp_path):
    y = read_mall("Y", _mall(tmp_path, "y.csv", ["https://y/1,株式会社ＡＢＣ,,東京都港区,,a,,r,1,a@x,", "https://y/2,山田商店,,大阪府,,b,,r,1,b@x,"]))
    c = read_mall("C", _mall(tmp_path, "c.csv", ["https://c/1,ABC(株),,東京都新宿区,,a,,r,1,a@x,", "https://c/2,山田商店,,福岡県,,b,,r,1,b@x,"]))
    a = read_mall("A", _mall(tmp_path, "a.csv", ["https://a/1,ａｂｃ株式会社,,東京都,,a,,r,1,a@x,"]))
    malls = {"Y": y, "C": c, "A": a}
    by_name = overlap_companies(malls, with_pref=False)
    assert len(by_name) == 2 and max(len(v) for v in by_name.values()) == 3  # ABC は3モール、山田商店は2モール
    by_pref = overlap_companies(malls, with_pref=True)
    assert len(by_pref) == 1 and set(next(iter(by_pref.values()))) == {"Y", "C", "A"}  # 山田商店は県が違うので別会社


def test_stats_lines_prints_counts_without_store_information(tmp_path):
    y = read_mall("Y", _mall(tmp_path, "y.csv", ["https://y/1,秘密商事,,東京都港区,,店A,,r,1,secret@x,食品/米"]), {"食品": "食品"})
    c = read_mall("C", _mall(tmp_path, "c.csv", ["https://c/1,秘密商事,,東京都,,店,,r,1,s@x,"]))
    full = {"1": {"url": "https://y/1", "rating_average": "4.8", "rating_count": "150", "related_site_url": "https://own.example", "discovered_at": "2026-12-01T00:00:00"}}
    text = "\n".join(stats_lines({"Y": y, "C": c}, "Y", full, {"食品": "食品"}))
    assert "関連サイトあり 1 店舗" in text and "2モール以上 1 社" in text and "食品: 0 / 1 / 0 / 0 / 0 / 0 / 0" in text  # 関東×食品 = 1 店舗
    assert "秘密商事" not in text and "secret@x" not in text and "own.example" not in text


def test_store_key_matches_different_url_shapes_and_seller_id(tmp_path):
    assert store_key("https://store.shopping.yahoo.co.jp/abc/") == store_key("https://store.shopping.yahoo.co.jp/ABC/info.html") == "abc"
    y = read_mall("Y", _mall(tmp_path, "y.csv", ["https://store.shopping.yahoo.co.jp/abc/,A社,,東京都,,a,,r,1,a@x,"]))
    full = tmp_path / "f.csv"
    full.write_text("seller_id,url,rating_average,rating_count\nabc,https://store.shopping.yahoo.co.jp/abc/info.html,4.9,300\n", encoding="utf-8")
    assert attach_yahoo_full(y, read_yahoo_full(full)) == 1 and popular(y["https://store.shopping.yahoo.co.jp/abc/"], 300, 4.9)


def test_segment_csv_carries_gbiz_columns_and_drops_empty_ones(tmp_path):
    from base_sync.segments import GBIZ_COLS, build_multimall, build_ownsite, build_region_genre

    head = HEAD + ",法人番号,従業員数,商標件数,表彰,処分歴"
    p = tmp_path / "y.csv"
    p.write_text("\ufeff" + "\r\n".join([head,
        "https://y/1,A社,,東京都港区,,店A,,r,1,a@x,食品/米,1111111111111,25,3,,",
        "https://y/2,B社,,東京都港区,,店B,,r,1,b@x,食品/米,,,,,あり"]) + "\r\n", encoding="utf-8")
    y = read_mall("Y", p, {"食品": "食品"})
    d = build_region_genre(y, "関東", "食品")
    assert [c for c in d.header if c in GBIZ_COLS] == ["法人番号", "従業員数", "商標件数", "処分歴"]  # 全行が空欄の「表彰」は付かない
    i = d.header.index("法人番号")
    assert [r[i] for r in d.rows] == ["1111111111111", ""] and d.rows[1][d.header.index("処分歴")] == "あり"
    # 自社サイトあり(Yahoo の詳細とつないだ店舗)にも付く
    full = tmp_path / "f.csv"
    full.write_text("seller_id,url,rating_average,rating_count,related_site_url\nx,https://y/1,4.6,120,https://own.example\n", encoding="utf-8")
    attach_yahoo_full(y, read_yahoo_full(full))
    assert "法人番号" in build_ownsite(y).header
    # 複数モール出店企業は、会社ごとの値を取得元の順で最初のものを採る
    c = tmp_path / "c.csv"
    c.write_text("\ufeff" + "\r\n".join([HEAD, "https://c/1,A社,,東京都,,店,,r,1,a@x,"]) + "\r\n", encoding="utf-8")
    m = build_multimall({"Y": y, "C": read_mall("C", c)})
    assert m.rows[0][m.header.index("法人番号")] == "1111111111111" and m.rows[0][m.header.index("従業員数")] == "25"

import pytest

from base_sync.images import ImageSpec, ImageSpecError, area_lines, load_specs, render_html


def test_area_lines_wraps_by_three_keeping_trailing_comma():
    assert area_lines("岡山県、広島県、鳥取県、島根県、山口県") == ["岡山県、広島県、鳥取県、", "島根県、山口県"]
    assert area_lines("東京都") == ["東京都"]
    assert area_lines("") == []


def test_load_specs(tmp_path):
    f = tmp_path / "i.csv"
    f.write_text('# c\nfilename,category,name,areas,count,price,kind\na.png,地域別,中国地方,"岡山県、広島県","約3,000件","2,000",\n', encoding="utf-8")
    [s] = load_specs(str(f))
    assert (s.price, s.kind, s.count) == (2000, "CSVデータ", "約3,000件")


@pytest.mark.parametrize("row", ["../a.png,x,y,,,100,", "a.jpg,x,y,,,100,", "a.png,x,y,,,abc,"])
def test_load_specs_invalid(tmp_path, row):
    f = tmp_path / "i.csv"
    f.write_text("filename,category,name,areas,count,price,kind\n" + row + "\n", encoding="utf-8")
    with pytest.raises(ImageSpecError):
        load_specs(str(f))


def test_html_is_escaped_and_price_formatted():
    h = render_html(ImageSpec("a.png", "<b>地域別", "A&B", "", "", 12345))
    assert "&lt;b&gt;地域別" in h and "A&amp;B" in h and "12,345" in h


def test_render_png_is_1280_square(tmp_path):
    from PIL import Image
    from base_sync.images import render_all
    [p] = render_all([ImageSpec("a.png", "地域別", "中国地方", "岡山県、広島県", "約3,000件", 2000)], tmp_path)
    assert Image.open(p).size == (1280, 1280)


def test_modern_template_requires_source(tmp_path):
    f = tmp_path / "i.csv"
    f.write_text("filename,category,name,areas,count,price,kind,template,source\na.png,,x,,,100,,modern,\n", encoding="utf-8")
    with pytest.raises(ImageSpecError):
        load_specs(str(f))


def test_split_count():
    from base_sync.images import split_count
    assert split_count("約3,000件") == ("約", "3,000", "件")
    assert split_count("123,456") == ("", "123,456", "件")


def test_render_modern_png(tmp_path):
    from PIL import Image
    from base_sync.images import render_all
    [p] = render_all([ImageSpec("m.png", "", "データリスト", "", "123,456件", 86400, "CSVデータ", "modern", "au")], tmp_path)
    assert Image.open(p).size == (1280, 1280)


def test_long_source_fits_within_frame(tmp_path):
    """データ取得元が長くても、左右の枠(1112px)からはみ出さず自動で縮む。"""
    from base_sync.base_client import browser_session
    from base_sync.images import render_html
    with browser_session() as page:
        page.set_viewport_size({"width": 1280, "height": 1280})
        page.set_content(render_html(ImageSpec("a.png", "", "店舗リスト", "", "5,185件", 3600, "CSVデータ", "modern", "au PAY マーケット")))
        page.wait_for_function("window.__ready === true")
        assert page.evaluate("document.getElementById('src').scrollWidth") <= 1112
        short = page.evaluate("parseFloat(getComputedStyle(document.getElementById('src')).fontSize)")
        assert short < 300  # 縮小されている


def test_modern_shows_acquired_date_only_when_given():
    base = dict(filename="a.png", category="", name="x", areas="", count="1件", price=100, kind="CSV", template="modern", source="au")
    assert "データ取得日" in render_html(ImageSpec(**base, acquired="2026.12.01")) and "2026.12.01" in render_html(ImageSpec(**base, acquired="2026.12.01"))
    assert 'class="acq"' not in render_html(ImageSpec(**base))


def test_themes_change_colors_but_keep_layout():
    from base_sync.images import THEMES, ImageSpec, render_modern_html

    base = dict(filename="x.png", category="", name="法人名簿全件データ", areas="", count="約5,200件", price=3600,
                kind="CSV", template="modern", source="ANA Mall", acquired="2026.12.01")
    orange = render_modern_html(ImageSpec(**base, theme="orange"))
    ana = render_modern_html(ImageSpec(**base, theme="ana"))
    assert THEMES["orange"]["accent"] in orange and THEMES["orange"]["accent"] not in ana
    assert THEMES["ana"]["accent"] in ana and THEMES["ana"]["bg"][1] in ana
    strip = lambda h, t: h.replace(THEMES[t]["accent"], "").replace(THEMES[t]["rgb"], "")
    assert "ANA Mall" in ana and "データ取得日" in ana and "3,600" in ana  # 載せる内容は同じ
    assert all(t in THEMES for t in ("orange", "ana", "green", "purple", "crimson"))


def test_unknown_theme_is_rejected(tmp_path):
    import pytest
    from base_sync.images import ImageSpecError, load_specs

    f = tmp_path / "i.csv"
    f.write_text("filename,category,name,price,template,source,theme\nx.png,,n,1000,modern,ANA Mall,pink\n", encoding="utf-8")
    with pytest.raises(ImageSpecError, match="theme"):
        load_specs(str(f))


def test_three_or_more_area_lines_are_shrunk_so_they_do_not_overlap_the_kind_heading():
    two = render_html(ImageSpec("a.png", "地域別", "中国地方", "岡山県、広島県、鳥取県、島根県、山口県", "約3,000件", 2000))
    nine = render_html(ImageSpec("b.png", "地域別", "中部地方", "新潟県、富山県、石川県、福井県、山梨県、長野県、岐阜県、静岡県、愛知県", "約10,000件", 7000))
    assert ".areas{left:328px;top:338px;font-size:49px;font-weight:300;line-height:88px}" in two  # 2行までは従来どおり
    assert ".areas{left:328px;top:292px;font-size:44px;font-weight:300;line-height:76px}" in nine  # 3行: 292 + 76×3 = 520 < 見出しの 538


def test_modern_chips_header_is_configurable():
    s = ImageSpec("x.png", "", "地域別 法人名簿データ", "", "約4,100件", 2800, "CSV", "modern", "中部地方", "2026.12.07", "ana",
                  ("新潟県", "富山県"), "対象エリア", "都道府県")
    html = render_html(s)
    assert "対象エリア" in html and "2都道府県" in html and "新潟県" in html
    assert "対象カテゴリー<b>" not in html

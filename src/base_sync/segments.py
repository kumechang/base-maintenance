"""新しい括り(複数モール出店企業・人気ストア・自社サイトあり・地方×ジャンル)の元になる、店舗データの読み込みと突き合わせ。

- Yahoo!ショッピング: yahoo_latest.csv(店舗×カテゴリーの行)と yahoo_full_latest.csv(店舗ごとの詳細: 評価・関連サイトなど)を URL で結ぶ
- カラーミーショップ・au PAY マーケット: 共通の11列(URL・会社名（商号）・郵便番号・住所…)
"""
from __future__ import annotations

import csv
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from .products import ProductError
from .regions import PREF_ORDER, PREF_REGION, prefecture_of
from .sample import _detect_encoding
from .yahoo import CATEGORY_COL, group_of, sub_name

NAME_COL, ADDRESS_COL, URL_COL = "会社名（商号）", "住所", "URL"

_LEGAL = re.compile(r"株式会社|有限会社|合同会社|合資会社|合名会社|\(株\)|\(有\)|\(同\)|㈱|㈲|一般社団法人|一般財団法人|特定非営利活動法人|NPO法人")
_JUNK = re.compile(r"[\s　・･\-ー‐－—–_.,、。()\[\]（）「」『』【】/／&＆'’\"]+")


def normalize_company(name: str) -> str:
    """会社名の表記ゆれをそろえる(全角/半角・空白・記号・「株式会社」「(株)」など法人格の有無を無視)。空になる名前は空文字。"""
    s = unicodedata.normalize("NFKC", name or "").lower()
    s = _LEGAL.sub("", s)
    return _JUNK.sub("", s)


@dataclass
class Store:
    mall: str
    url: str
    name: str  # 会社名(原文)
    address: str
    row: dict = field(default_factory=dict)  # 元の CSV の列(列名 → 値)
    groups: list = field(default_factory=list)  # Yahoo のジャンル(グループ名)。ほかのモールは空
    subs: dict = field(default_factory=dict)  # ジャンル → そのジャンルの中で店舗が出ているカテゴリー名(第1階層)
    extra: dict = field(default_factory=dict)  # Yahoo の詳細(評価・関連サイトなど)

    @property
    def pref(self) -> str | None:
        return prefecture_of(self.address)


def read_mall(label: str, path: Path, groups: dict[str, str] | None = None) -> dict[str, Store]:
    """共通の11列の CSV を、店舗 URL ごとに読む(Yahoo は店舗×カテゴリーの行なので、ジャンルをまとめる)。"""
    enc = _detect_encoding(path)
    stores: dict[str, Store] = {}
    with open(path, encoding=enc, newline="") as f:
        reader = csv.reader(f)
        cols = [c.strip() for c in next(reader, [])]
        for need in (URL_COL, NAME_COL, ADDRESS_COL):
            if need not in cols:
                raise ProductError(f"{label}: 列 {need!r} が見つかりません: {cols}")
        ui, ci = cols.index(URL_COL), (cols.index(CATEGORY_COL) if CATEGORY_COL in cols else -1)
        for row in reader:
            if len(row) <= ui or not any(c.strip() for c in row):
                continue
            d = dict(zip(cols, (v.strip() for v in row)))
            url = d[URL_COL]
            st = stores.get(url)
            if st is None:
                st = stores[url] = Store(label, url, d.get(NAME_COL, ""), d.get(ADDRESS_COL, ""), d)
            if groups is not None and ci >= 0:
                g = group_of(row[ci], groups)
                if g and g not in st.groups:
                    st.groups.append(g)
                if g:
                    sub = sub_name(row[ci], groups)
                    if sub not in st.subs.setdefault(g, []):
                        st.subs[g].append(sub)
    return stores


def store_key(url: str) -> str:
    """店舗URLから店舗ID(URL の最初のパス部分。例 https://store.shopping.yahoo.co.jp/abc/info.html → abc)。小文字にそろえる。"""
    from urllib.parse import urlparse

    u = urlparse((url or "").strip())
    path = u.path.strip("/")
    return (path.split("/")[0] if path else u.netloc).lower()


def read_yahoo_full(path: Path) -> dict[str, dict]:
    """yahoo_full の店舗ごとの詳細(店舗ID → 列)。評価・関連サイト・発見日など。店舗ID は seller_id と url の両方から引けるようにする。"""
    enc = _detect_encoding(path)
    out: dict[str, dict] = {}
    with open(path, encoding=enc, newline="") as f:
        reader = csv.DictReader(f)
        for r in reader:
            r = {(k or "").strip(): (v or "").strip() for k, v in r.items()}
            for key in (r.get("seller_id", "").lower(), store_key(r.get("url", ""))):
                if key:
                    out.setdefault(key, r)
    return out


def attach_yahoo_full(stores: dict[str, Store], full: dict[str, dict]) -> int:
    """Yahoo の店舗に yahoo_full の詳細をつなぐ(店舗IDで)。つながった店舗数を返す。"""
    n = 0
    for url, st in stores.items():
        r = full.get(store_key(url))
        if r is not None:
            st.extra = r
            n += 1
    return n


def to_float(v: str) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def to_int(v: str) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def popular(st: Store, min_count: int, min_avg: float) -> bool:
    return to_int(st.extra.get("rating_count", "")) >= min_count and to_float(st.extra.get("rating_average", "")) >= min_avg


def overlap_companies(malls: dict[str, dict[str, Store]], with_pref: bool) -> dict[str, dict[str, list[Store]]]:
    """正規化した会社名(+都道府県)ごとに、モール別の店舗をまとめる。2つ以上のモールに出ている会社だけを返す。"""
    by_key: dict[str, dict[str, list[Store]]] = {}
    for label, stores in malls.items():
        for st in stores.values():
            n = normalize_company(st.name)
            if len(n) < 2:
                continue
            key = n + ("|" + (st.pref or "") if with_pref else "")
            by_key.setdefault(key, {}).setdefault(label, []).append(st)
    return {k: v for k, v in by_key.items() if len(v) >= 2}


def stats_lines(malls: dict[str, dict[str, Store]], yahoo_label: str, full: dict[str, dict], groups: dict[str, str]) -> list[str]:
    """括りごとの件数(店舗数・会社数)だけを出す。店舗の情報は出さない。"""
    out: list[str] = []
    yahoo = malls[yahoo_label]
    joined = attach_yahoo_full(yahoo, full)
    out.append(f"■ Yahoo 店舗 {len(yahoo):,}(詳細版 {len(full):,} 件のうち店舗IDでつながった店舗 {joined:,})")
    if joined < len(yahoo) * 0.9:  # つながらないときの原因調べ用: 公開されている店舗URL・店舗IDの形だけ
        out.append(f"  (確認用)yahoo_latest の URL 例: {[u for u in list(yahoo)[:2]]} / 詳細版の店舗ID 例: {list(full)[:2]}")
    for label, stores in malls.items():
        nopref = sum(1 for s in stores.values() if s.pref is None)
        out.append(f"  {label}: 店舗 {len(stores):,} / 会社名の種類 {len({normalize_company(s.name) for s in stores.values()}):,} / 都道府県を判定できない {nopref:,}")

    out.append("■ 人気ストア(Yahoo。評価件数 × 評価平均)")
    rows = ["評価件数\\評価平均"] + [f"≥{a}" for a in (0, 4.0, 4.5)]
    out.append("  " + " / ".join(rows))
    for c in (1, 10, 30, 50, 100, 300, 1000):
        out.append(f"  ≥{c}件: " + " / ".join(f"{sum(1 for s in yahoo.values() if popular(s, c, a)):,}" for a in (0, 4.0, 4.5)))

    out.append("■ 自社サイトあり(Yahoo の関連サイト)")
    withsite = [s for s in yahoo.values() if s.extra.get("related_site_url")]
    out.append(f"  関連サイトあり {len(withsite):,} 店舗 / うち評価件数≥10 {sum(1 for s in withsite if to_int(s.extra.get('rating_count', '')) >= 10):,}")

    out.append("■ 新規出店(Yahoo。発見日が新しい店舗)")
    days = sorted((s.extra.get("discovered_at", "")[:10] for s in yahoo.values() if s.extra.get("discovered_at")), reverse=True)
    if days:
        from collections import Counter

        cnt = Counter(days)
        out.append(f"  発見日の範囲 {days[-1]} 〜 {days[0]} / 日別(新しい順 上位10日): " + ", ".join(f"{d}={c:,}" for d, c in sorted(cnt.items(), reverse=True)[:10]))

    out.append("■ 複数モール出店企業")
    for with_pref in (False, True):
        ov = overlap_companies(malls, with_pref)
        pair: dict[tuple, int] = {}
        for v in ov.values():
            pair[tuple(sorted(v))] = pair.get(tuple(sorted(v)), 0) + 1
        three = sum(1 for v in ov.values() if len(v) >= 3)
        stores_n = sum(len(l) for v in ov.values() for l in v.values())
        out.append(f"  判定={'会社名+都道府県' if with_pref else '会社名のみ'}: 2モール以上 {len(ov):,} 社(店舗 {stores_n:,}) / 3モール {three:,} 社 / 内訳 "
                   + ", ".join(f"{'+'.join(k)}={c:,}" for k, c in sorted(pair.items(), key=lambda kv: -kv[1])))

    out.append("■ 地方×ジャンル(Yahoo の店舗数。1店舗が複数ジャンルに出る場合はそれぞれ数える)")
    regions = list(dict.fromkeys(PREF_REGION.values()))
    grp_names = sorted({g for s in yahoo.values() for g in s.groups})
    matrix: dict[tuple, int] = {}
    for s in yahoo.values():
        p = s.pref
        if not p:
            continue
        for g in s.groups:
            matrix[(PREF_REGION[p], g)] = matrix.get((PREF_REGION[p], g), 0) + 1
    out.append("  ジャンル\\地方: " + " / ".join(regions))
    for g in sorted(grp_names, key=lambda g: -sum(matrix.get((r, g), 0) for r in regions)):
        out.append(f"  {g}: " + " / ".join(f"{matrix.get((r, g), 0):,}" for r in regions))
    return out


# ---- 商品用のデータ(CSV)の組み立て ----
SEP = " | "
STD_COLS = ["URL", "会社名（商号）", "郵便番号", "住所", "代表者", "ストア名", "ストア名（フリガナ）", "運営責任者",
            "お問い合わせ電話番号", "お問い合わせメールアドレス"]
# 法人情報(gBizINFO)と処分歴の列。元のCSV(shoplist-crawler が付ける)にあれば、商品のCSVにも付ける。全行が空欄の列は _finish が除く
GBIZ_COLS = ["法人番号", "従業員数", "社会保険被保険者数", "事業所数", "企業ホームページ", "業種", "設立年月日", "資本金", "代表者（登記）",
             "財務_事業年度", "売上高", "経常利益", "当期純利益", "純資産額", "総資産額", "従業員数（財務情報）",
             "平均年齢", "月平均所定外労働時間", "女性労働者の割合", "平均継続勤務年数",
             "届出・認定", "表彰", "補助金件数", "補助金合計額", "調達件数", "調達合計額", "特許件数", "意匠件数", "商標件数",
             "処分歴", "処分歴の根拠法令"]
YAHOO_EXTRA = [("評価平均", "rating_average"), ("評価件数", "rating_count"), ("関連サイト名", "related_site_name"), ("関連サイトURL", "related_site_url")]
REGION_SLUGS = {"北海道・東北": "hokkaido_tohoku", "関東": "kanto", "中部": "chubu", "近畿": "kinki", "中国": "chugoku", "四国": "shikoku", "九州・沖縄": "kyushu_okinawa"}


@dataclass
class SegmentData:
    header: list
    rows: list  # 各行は header と同じ順の値のリスト
    detail: dict = field(default_factory=dict)  # 説明文・画像に使う補足(例: 出店モール別の数)

    @property
    def n(self) -> int:
        return len(self.rows)


def _std(st: Store, genre: str = "") -> list:
    r = st.row
    vals = [r.get(c, "") for c in STD_COLS]
    cats = SEP.join(st.subs.get(genre, [])) if genre else SEP.join(g for g in st.groups)
    return vals + [cats]


def _gbiz(st: Store) -> list:
    return [st.row.get(c, "") for c in GBIZ_COLS]


def _finish(header: list, rows: list, detail: dict | None = None) -> SegmentData:
    """全行が空欄の列は除く。"""
    keep = [i for i in range(len(header)) if any(r[i] for r in rows)]
    return SegmentData([header[i] for i in keep], [[r[i] for i in keep] for r in rows], detail or {})


def build_popular(yahoo: dict[str, Store], min_count: int, min_avg: float) -> SegmentData:
    """評価件数が min_count 以上で、評価平均が min_avg 以上の Yahoo 店舗(評価件数の多い順)。"""
    hits = sorted((s for s in yahoo.values() if popular(s, min_count, min_avg)),
                  key=lambda s: (-to_int(s.extra.get("rating_count", "")), -to_float(s.extra.get("rating_average", "")), s.url))
    header = STD_COLS + [CATEGORY_COL] + [h for h, _ in YAHOO_EXTRA] + GBIZ_COLS
    return _finish(header, [_std(s) + [s.extra.get(k, "") for _, k in YAHOO_EXTRA] + _gbiz(s) for s in hits])


def build_ownsite(yahoo: dict[str, Store]) -> SegmentData:
    """Yahoo の関連サイト(自社サイト)がある店舗(評価件数の多い順)。"""
    hits = sorted((s for s in yahoo.values() if s.extra.get("related_site_url")),
                  key=lambda s: (-to_int(s.extra.get("rating_count", "")), s.url))
    header = STD_COLS + [CATEGORY_COL] + [h for h, _ in YAHOO_EXTRA] + GBIZ_COLS
    return _finish(header, [_std(s) + [s.extra.get(k, "") for _, k in YAHOO_EXTRA] + _gbiz(s) for s in hits])


def region_genre_counts(yahoo: dict[str, Store]) -> dict[tuple, int]:
    """(地方, ジャンル) → 店舗数。1店舗が複数のジャンルに出ていれば、それぞれ数える。"""
    out: dict[tuple, int] = {}
    for s in yahoo.values():
        p = s.pref
        if not p:
            continue
        for g in s.groups:
            k = (PREF_REGION[p], g)
            out[k] = out.get(k, 0) + 1
    return out


def build_region_genre(yahoo: dict[str, Store], region: str, genre: str) -> SegmentData:
    """その地方にあり、そのジャンルに出ている Yahoo 店舗(都道府県の北から順)。カテゴリー列はそのジャンルの中のカテゴリー。"""
    hits = sorted((s for s in yahoo.values() if genre in s.groups and s.pref and PREF_REGION[s.pref] == region),
                  key=lambda s: (PREF_ORDER[s.pref], s.url))
    prefs = []
    for s in hits:
        if s.pref not in prefs:
            prefs.append(s.pref)
    subs: dict[str, int] = {}
    for s in hits:
        for n in s.subs.get(genre, []):
            subs[n] = subs.get(n, 0) + 1
    return _finish(STD_COLS + [CATEGORY_COL] + GBIZ_COLS, [_std(s, genre) + _gbiz(s) for s in hits],
                   {"prefs": prefs, "subs": [n for n, _ in sorted(subs.items(), key=lambda kv: (-kv[1], kv[0]))]})


def build_multimall(malls: dict[str, dict[str, Store]]) -> SegmentData:
    """2つ以上のモールに出店している会社(会社名+都道府県が一致するもの)を、1社1行にする。連絡先などは、取得元の順で最初に入っているものを採る。"""
    ov = overlap_companies(malls, with_pref=True)
    labels = list(malls)
    header = ["会社名（商号）", "都道府県", "出店モール", "出店モール数", "郵便番号", "住所", "代表者", "運営責任者", "お問い合わせ電話番号", "お問い合わせメールアドレス"]
    for lb in labels:
        header += [f"{lb} 店舗URL", f"{lb} ストア名"]
    header += GBIZ_COLS
    rows = []
    def order(item):
        key, by_mall = item
        any_store = next(iter(next(iter(by_mall.values()))))
        return (PREF_ORDER.get(any_store.pref or "", 99), key)

    for key, by_mall in sorted(ov.items(), key=order):
        first = [st for lb in labels for st in by_mall.get(lb, [])]

        def pick(col: str) -> str:
            return next((st.row.get(col, "") for st in first if st.row.get(col, "")), "")

        row = [first[0].name, first[0].pref or "", SEP.join(lb for lb in labels if lb in by_mall), str(len(by_mall)),
               pick("郵便番号"), pick("住所"), pick("代表者"), pick("運営責任者"), pick("お問い合わせ電話番号"), pick("お問い合わせメールアドレス")]
        for lb in labels:
            sts = by_mall.get(lb, [])
            row += [SEP.join(st.url for st in sts), SEP.join(st.row.get("ストア名", "") for st in sts if st.row.get("ストア名", ""))]
        row += [pick(c) for c in GBIZ_COLS]  # 法人情報は会社ごとの値なので、取得元の順で最初に入っているものを採る
        rows.append(row)
    pairs: dict[str, int] = {}
    for by_mall in ov.values():
        k = "+".join(lb for lb in labels if lb in by_mall)
        pairs[k] = pairs.get(k, 0) + 1
    return _finish(header, rows, {"pairs": pairs})


def write_segment_csv(path: Path, data: SegmentData) -> None:
    with open(path, "w", encoding="utf-8-sig", newline="") as w:
        writer = csv.writer(w, lineterminator="\r\n")
        writer.writerow(data.header)
        writer.writerows(data.rows)


# ---- 商品の定義(config/segments.csv)・商品名・説明文 ----
KINDS = ("multimall", "popular", "ownsite", "region_genre")
YAHOO_LABEL_DEFAULT = "Yahoo!ショッピング"


@dataclass(frozen=True)
class SegmentSpec:
    slug: str  # 識別子(状態ファイルの登録記録に使う)
    kind: str  # multimall / popular / ownsite / region_genre
    params: dict  # 例: {"min_count": "300", "min_avg": "4.0"} / {"min_stores": "2000"}
    price: str  # auto / rate:単価/単位 / 数字
    theme: str
    category: str  # BASE の既存カテゴリ名(空欄ならカテゴリなし)
    base_item_id: str = ""  # 既に BASE にある商品に当てるとき(region_genre 以外)


def load_segment_specs(path: str) -> list[SegmentSpec]:
    from .images import DEFAULT_THEME, THEMES

    with open(path, encoding="utf-8-sig") as f:
        lines = [ln for ln in f.read().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    out: list[SegmentSpec] = []
    for n, rec in enumerate(csv.DictReader(lines), start=2):
        rec = {(k or "").strip(): (v or "").strip() for k, v in rec.items()}
        slug, kind = rec.get("slug", ""), rec.get("kind", "")
        if kind not in KINDS:
            raise ProductError(f"{path} {n} 行目: kind は {list(KINDS)} のいずれか: {kind!r}")
        if not re.fullmatch(r"[a-z0-9_]+", slug) or any(o.slug == slug for o in out):
            raise ProductError(f"{path} {n} 行目: slug は英小文字・数字・_ で、重複しないこと: {slug!r}")
        params = {}
        for kv in filter(None, (x.strip() for x in rec.get("params", "").split(";"))):
            k, _, v = kv.partition("=")
            params[k.strip()] = v.strip()
        theme = rec.get("theme") or DEFAULT_THEME
        if theme not in THEMES:
            raise ProductError(f"{path} {n} 行目: theme は {sorted(THEMES)} のいずれか: {theme!r}")
        item_id = rec.get("base_item_id", "")
        if item_id and (not item_id.isdigit() or kind == "region_genre"):
            raise ProductError(f"{path} {n} 行目: base_item_id は数字で、region_genre には書けません: {item_id!r}")
        out.append(SegmentSpec(slug, kind, params, rec.get("price") or "auto", theme, rec.get("category", ""), item_id))
    return out


def genre_slug(region: str, genre: str) -> str:
    """地方×ジャンルの商品の識別子(ジャンル名は日本語なので、名前のハッシュで英数字にする)。"""
    import hashlib

    return f"rg_{REGION_SLUGS[region]}_{hashlib.sha1(genre.encode()).hexdigest()[:6]}"


def product_title(kind: str, n: int, region: str = "", genre: str = "") -> str:
    head = {"multimall": "複数モール出店企業　", "popular": "Yahoo!ショッピング　人気ストア", "ownsite": "Yahoo!ショッピング　自社サイトあり",
            "region_genre": f"Yahoo!ショッピング　{region}×{genre}カテゴリ"}[kind]
    return f"{head}法人名簿データ(CSVデータ/約{n:,}件)"


def title_prefix(kind: str, region: str = "", genre: str = "") -> str:
    """既存商品の取り違え防止用: 件数より前の商品名。"""
    return product_title(kind, 0, region, genre).split("(CSV")[0]


def file_stem(kind: str, region: str = "", genre: str = "") -> str:
    return {"multimall": "複数モール出店企業", "popular": "Yahoo!ショッピング人気ストア", "ownsite": "Yahoo!ショッピング自社サイトあり",
            "region_genre": f"Yahoo!ショッピング_{region}_{genre}"}[kind]


def product_description(kind: str, n: int, dates: list[tuple[str, str]], data: SegmentData, sample_link: str, params: dict,
                        region: str = "", genre: str = "", mall_labels: list[str] | None = None) -> str:
    dates_text = " / ".join(f"{m} {d}" for m, d in dates)
    cols = "\n".join(data.header)
    mc, ma = params.get("min_count", "300"), params.get("min_avg", "4.0")
    if kind == "multimall":
        malls = "、".join(mall_labels or [])
        intro = f"{malls}のうち、2つ以上のモールに出店している企業のリストです。約{n:,}件のデータが入っているCSVファイルです。"
        notes = ("会社名と都道府県が一致するものを同じ会社とみなし、1社を1行にまとめています(「株式会社」「(株)」の違いや全角/半角などの表記ゆれは同じ会社として扱います)。"
                 "出店先のモール、各モールの店舗URL・ストア名が分かります。\n出店モールの組み合わせ: "
                 + "、".join(f"{k.replace('+', '・')}={v:,}社" for k, v in sorted(data.detail.get("pairs", {}).items(), key=lambda kv: -kv[1])))
        blocks = ""
    elif kind == "popular":
        intro = f"Yahoo!ショッピングで、お客様からの評価が高い人気ストアのリストです。約{n:,}件のデータが入っているCSVファイルです。"
        notes = f"評価件数{int(mc):,}件以上かつ評価平均{ma}以上のストアを、評価件数の多い順に並べています。評価平均・評価件数も入っています。"
        blocks = ""
    elif kind == "ownsite":
        intro = f"Yahoo!ショッピングに出店していて、自社サイト(関連サイト)も持っている企業のリストです。約{n:,}件のデータが入っているCSVファイルです。"
        notes = "ストア情報に関連サイトが載っている店舗です。関連サイトの名前とURL、評価平均・評価件数も入っています。"
        blocks = ""
    else:
        intro = f"Yahoo!ショッピング「{genre}」カテゴリに出品している、{region}地方の企業のリストです。約{n:,}件のデータが入っているCSVファイルです。"
        notes = f"{'、'.join(data.detail.get('prefs', []))}のデータを含んでいます。"
        blocks = f"■データに含まれるサブカテゴリー\n{'、'.join(data.detail.get('subs', []))}\n\n\n"
    return (f"{intro}\n（データ取得日 {dates_text}）\n{notes}\n\n\n"
            f"■データに含まれている項目\n{cols}\n\n\n"
            f"■サンプルデータ\nサンプルデータはこちらをクリックしてください。\n{sample_link}\n\n\n"
            f"{blocks}"
            f"■商品送付方法\n商品購入後、データをダウンロードいただけます。\n\n"
            f"※データはすべてインターネットに公開されているものを弊社が独自に集めたものです。そのため違法性はありません。")

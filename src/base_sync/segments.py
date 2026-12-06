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
from .regions import PREF_REGION, prefecture_of
from .sample import _detect_encoding
from .yahoo import CATEGORY_COL, group_of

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

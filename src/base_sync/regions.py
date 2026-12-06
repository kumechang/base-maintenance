"""地方別の商品: Yahoo!ショッピング・カラーミーショップ・au PAY マーケットなど複数モールの CSV を、住所の都道府県で地方ごとに1つにまとめる。

どのモールの CSV も同じ列(URL, 会社名（商号）, 郵便番号, 住所, …)なので、列名でそろえて「取得元」「都道府県」の列を足して1つの CSV にする。
1行 = 1店舗(モールと URL で重複を除く。Yahoo は店舗×カテゴリーの行なので、カテゴリーは「 | 」でつなぐ)。
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from pathlib import Path

from .products import ProductError
from .sample import _detect_encoding

# 地方名 → 都道府県(北から順)。商品名の「○○地方」の○○と同じ
REGIONS: dict[str, list[str]] = {
    "北海道・東北": ["北海道", "青森県", "岩手県", "宮城県", "秋田県", "山形県", "福島県"],
    "関東": ["茨城県", "栃木県", "群馬県", "埼玉県", "千葉県", "東京都", "神奈川県"],
    "中部": ["新潟県", "富山県", "石川県", "福井県", "山梨県", "長野県", "岐阜県", "静岡県", "愛知県"],
    "近畿": ["三重県", "滋賀県", "京都府", "大阪府", "兵庫県", "奈良県", "和歌山県"],
    "中国": ["鳥取県", "島根県", "岡山県", "広島県", "山口県"],
    "四国": ["徳島県", "香川県", "愛媛県", "高知県"],
    "九州・沖縄": ["福岡県", "佐賀県", "長崎県", "熊本県", "大分県", "宮崎県", "鹿児島県", "沖縄県"],
}
PREF_REGION = {p: r for r, ps in REGIONS.items() for p in ps}
PREF_ORDER = {p: i for i, p in enumerate(p for ps in REGIONS.values() for p in ps)}
_PREF_RE = re.compile("|".join(sorted(PREF_REGION, key=len, reverse=True)))

MALL_COL, PREF_COL = "取得元", "都道府県"
URL_COL, ADDRESS_COL, CATEGORY_COL = "URL", "住所", "カテゴリー"
SEP = " | "


def prefecture_of(address: str) -> str | None:
    """住所から都道府県を取り出す。先頭(郵便番号などが付いていても先頭の近く)にある都道府県を採る。"""
    m = _PREF_RE.search((address or "").strip()[:20])
    return m.group(0) if m else None


def region_title(region: str, n: int) -> str:
    return f"{region}地方　法人名簿データ(CSVデータ/約{n:,}件)"


def title_count(title: str) -> int | None:
    """商品名の「約N件」の N(無ければ None)。"""
    m = re.search(r"約([\d,]+)件", title)
    return int(m.group(1).replace(",", "")) if m else None


@dataclass(frozen=True)
class RegionSource:
    label: str  # 取得元の表示名(例: Yahoo!ショッピング)
    s3_key: str


def load_sources(path: str) -> list[RegionSource]:
    with open(path, encoding="utf-8-sig") as f:
        lines = [ln for ln in f.read().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    out: list[RegionSource] = []
    for n, rec in enumerate(csv.DictReader(lines), start=2):
        rec = {(k or "").strip(): (v or "").strip() for k, v in rec.items()}
        label, key = rec.get("label", ""), rec.get("s3_key", "")
        if not label or not key:
            raise ProductError(f"{path} {n} 行目: label と s3_key は必須です")
        if any(s.label == label for s in out):
            raise ProductError(f"{path} {n} 行目: label が重複しています: {label!r}")
        out.append(RegionSource(label, key))
    if not out:
        raise ProductError(f"{path}: 取得元が1つもありません")
    return out


@dataclass(frozen=True)
class RegionProduct:
    region: str
    base_item_id: str
    file_stem: str
    slug: str  # サンプルのファイル名に使う英数字(sample_region_<slug>.csv)
    price: str  # auto(= 件数×0.7円を100円単位で切り捨て) / rate:単価/単位 / 数字(固定)


def load_region_products(path: str) -> list[RegionProduct]:
    with open(path, encoding="utf-8-sig") as f:
        lines = [ln for ln in f.read().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    out: list[RegionProduct] = []
    for n, rec in enumerate(csv.DictReader(lines), start=2):
        rec = {(k or "").strip(): (v or "").strip() for k, v in rec.items()}
        region, item_id = rec.get("region", ""), rec.get("base_item_id", "")
        if region not in REGIONS:
            raise ProductError(f"{path} {n} 行目: region は {list(REGIONS)} のいずれか: {region!r}")
        if not item_id.isdigit():
            raise ProductError(f"{path} {n} 行目: base_item_id は数字で必須です: {item_id!r}")
        if any(p.region == region or p.base_item_id == item_id for p in out):
            raise ProductError(f"{path} {n} 行目: 地方・商品IDが重複しています: {region!r} / {item_id}")
        slug = rec.get("slug", "")
        if not re.fullmatch(r"[a-z0-9_]+", slug):
            raise ProductError(f"{path} {n} 行目: slug(英小文字・数字・_)が必要です: {slug!r}")
        out.append(RegionProduct(region, item_id, rec.get("file_stem") or f"法人名簿_{region}地方", slug, rec.get("price") or "auto"))
    return out


def price_rule(raw: str) -> tuple[int | None, tuple]:
    """price 列 → (固定の価格 or None, (単価の分子, 分母, 切り捨ての単位))。yahoo_products.csv と同じ書き方。"""
    from .yahoo import parse_price

    return parse_price(raw)


def build_regions(sources: list[tuple[str, Path]], out_dir: Path) -> dict[str, dict]:
    """取得元ごとの CSV を、地方ごとの CSV(1店舗 = 1行)にまとめる。

    出力の列: 取得元, 都道府県, 元の CSV の列(全行が空欄の列は除く)。UTF-8(BOM つき)・CRLF。
    返り値: 地方名 → {path, rows, malls: {取得元: 店舗数}, prefs: {都道府県: 店舗数}(北から順), columns}。
    都道府県を判定できない行は載せない(取得元ごとの数を result["_unmapped"] に入れる)。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    header: list[str] = []
    # 地方 → (取得元, URL) → [行(列名→値), カテゴリー(順序つき集合), 都道府県]
    regions: dict[str, dict[tuple[str, str], list]] = {r: {} for r in REGIONS}
    unmapped: dict[str, int] = {}
    for label, path in sources:
        enc = _detect_encoding(path)
        with open(path, encoding=enc, newline="") as f:
            reader = csv.reader(f)
            cols = [c.strip() for c in next(reader, [])]
            if URL_COL not in cols or ADDRESS_COL not in cols:
                raise ProductError(f"{label}: 列 {URL_COL!r} / {ADDRESS_COL!r} が見つかりません: {cols}")
            for c in cols:
                if c not in header:
                    header.append(c)
            ui, ai = cols.index(URL_COL), cols.index(ADDRESS_COL)
            ci = cols.index(CATEGORY_COL) if CATEGORY_COL in cols else -1
            for row in reader:
                if len(row) <= max(ui, ai) or not any(c.strip() for c in row):
                    continue
                pref = prefecture_of(row[ai])
                if pref is None:
                    unmapped[label] = unmapped.get(label, 0) + 1
                    continue
                key = (label, row[ui].strip())
                bucket = regions[PREF_REGION[pref]]
                cat = row[ci].split("/", 1)[0].strip() if ci >= 0 else ""
                ent = bucket.get(key)
                if ent is None:
                    bucket[key] = [dict(zip(cols, (v.strip() for v in row))), {cat: None} if cat else {}, pref]
                elif cat:
                    ent[1][cat] = None
    result: dict[str, dict] = {}
    for region, bucket in regions.items():
        if not bucket:
            continue
        for ent in bucket.values():
            if CATEGORY_COL in header:
                ent[0][CATEGORY_COL] = SEP.join(ent[1])
        used = [c for c in header if any(e[0].get(c) for e in bucket.values())]
        labels = {label: i for i, (label, _) in enumerate(sources)}
        ordered = sorted(bucket.items(), key=lambda kv: (PREF_ORDER[kv[1][2]], labels[kv[0][0]]))  # 北から順、同じ県の中では取得元の順(安定)
        path = out_dir / f"{region}.csv"
        malls: dict[str, int] = {}
        prefs: dict[str, int] = {}
        with open(path, "w", encoding="utf-8-sig", newline="") as w:
            writer = csv.writer(w, lineterminator="\r\n")
            writer.writerow([MALL_COL, PREF_COL, *used])
            for (label, _url), (row, _cats, pref) in ordered:
                writer.writerow([label, pref, *(row.get(c, "") for c in used)])
                malls[label] = malls.get(label, 0) + 1
                prefs[pref] = prefs.get(pref, 0) + 1
        result[region] = {"path": path, "rows": len(bucket), "malls": malls, "prefs": prefs, "columns": [MALL_COL, PREF_COL, *used]}
    result["_unmapped"] = unmapped  # type: ignore[assignment]
    return result


def build_description(region: str, n: int, dates: list[tuple[str, str]], mall_labels: list[str], columns: list[str], prefectures: list[str], sample_link: str) -> str:
    """地方別商品の説明文(既存の書式: 概要 → 対象の都道府県 → 含まれるモール → 項目 → サンプル → 送付方法 → 注記)。

    dates: [(取得元, 「2026.12.02」形式のデータ取得日)]。prefectures: 載せる都道府県(北から順)。
    """
    dates_text = " / ".join(f"{m} {d}" for m, d in dates)
    return (
        f"{region}地方にある企業のリストです。約{n:,}件のデータが入っているCSVファイルです。\n"
        f"（データ取得日 {dates_text}）\n"
        f"{'、'.join(prefectures)}のデータを含んでいます。\n\n"
        f"{'、'.join(mall_labels)}のデータを、1つのCSVファイルにまとめています。「{MALL_COL}」列でどのモールのデータか分かります。\n\n\n"
        f"■データに含まれている項目\n" + "\n".join(columns) + "\n\n\n"
        f"■サンプルデータ\nサンプルデータはこちらをクリックしてください。\n{sample_link}\n\n\n"
        f"■商品送付方法\n商品購入後、データをダウンロードいただけます。\n\n"
        f"※データはすべてインターネットに公開されているものを弊社が独自に集めたものです。そのため違法性はありません。"
    )

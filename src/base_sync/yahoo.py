"""Yahoo!ショッピングのカテゴリー別商品: 大きな CSV(店舗×カテゴリーの行)を、BASE 商品のグループごとに切り分ける。

CSV の「カテゴリー」列は「第1階層/その下の分類」の形(例: メンズファッション/その他メンズファッション)。
第1階層を config/yahoo_groups.csv でグループ(= BASE の商品)に割り当てる。
"""
from __future__ import annotations

import csv
from pathlib import Path

from .products import ProductError
from .sample import _detect_encoding

CATEGORY_COL = "カテゴリー"
STORE_COL = "URL"


def load_groups(path: str) -> dict[str, str]:
    """第1階層の名前 → グループ名。"""
    with open(path, encoding="utf-8-sig") as f:
        lines = [ln for ln in f.read().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    out: dict[str, str] = {}
    for n, rec in enumerate(csv.DictReader(lines), start=2):
        name, group = (rec.get("name") or "").strip(), (rec.get("group") or "").strip()
        if not name or not group:
            raise ProductError(f"{path} {n} 行目: name と group は必須です")
        if name in out and out[name] != group:
            raise ProductError(f"{path} {n} 行目: {name!r} が複数のグループに割り当てられています({out[name]} / {group})")
        out[name] = group
    return out


def first_level(category: str) -> str:
    return category.split("/", 1)[0].strip()


def group_stats(path: Path, groups: dict[str, str]) -> dict:
    """グループごとの行数・店舗数(URL の種類)と、どのグループにも割り当たっていない第1階層を数える(値は店舗の情報を出さない)。"""
    enc = _detect_encoding(path)
    rows_by: dict[str, int] = {}
    stores_by: dict[str, set] = {}
    unmapped: dict[str, int] = {}
    total = 0
    with open(path, encoding=enc, newline="") as f:
        reader = csv.reader(f)
        header = [c.strip() for c in next(reader, [])]
        try:
            ci, ui = header.index(CATEGORY_COL), header.index(STORE_COL)
        except ValueError:
            raise ProductError(f"列 {CATEGORY_COL!r} / {STORE_COL!r} が見つかりません: {header}") from None
        for row in reader:
            if len(row) <= max(ci, ui) or not any(c.strip() for c in row):
                continue
            total += 1
            name = first_level(row[ci])
            g = groups.get(name)
            if g is None:
                unmapped[name] = unmapped.get(name, 0) + 1
                continue
            rows_by[g] = rows_by.get(g, 0) + 1
            stores_by.setdefault(g, set()).add(row[ui].strip())
    return {"total": total, "rows": rows_by, "stores": {g: len(s) for g, s in stores_by.items()}, "unmapped": unmapped}


# ---- グループ(= BASE の商品)ごとのファイル作成 ----
import io  # noqa: E402
import re  # noqa: E402
import zipfile  # noqa: E402

SUBCATEGORY_SEP = " | "  # 1店舗が複数の第1階層に出ているときの区切り(カテゴリー名自体に「、」が含まれるため「、」は使わない)


def split_groups(src: Path, groups: dict[str, str], out_dir: Path) -> dict[str, dict]:
    """大きな CSV を、グループごとの CSV に切り分ける。

    1店舗 = 1行(URL で重複を除く)。「カテゴリー」列は、その店舗がそのグループの中で属する第1階層の名前を ` | ` でつないだもの。
    元の文字コード・BOM・改行をそのまま使う。返り値: グループ名 → {path, stores, subcategories(店舗数の多い順)}。
    """
    enc = _detect_encoding(src)
    head = src.open("rb").read(65536)
    newline = "\r\n" if b"\r\n" in head else "\n"
    bom = head.startswith(b"\xef\xbb\xbf")
    out_dir.mkdir(parents=True, exist_ok=True)
    stores: dict[str, dict[str, list]] = {}  # group -> url -> [row, {first_level: None}]
    with open(src, encoding=enc, newline="") as f:
        reader = csv.reader(f)
        header = [c.strip() for c in next(reader, [])]
        try:
            ci, ui = header.index(CATEGORY_COL), header.index(STORE_COL)
        except ValueError:
            raise ProductError(f"列 {CATEGORY_COL!r} / {STORE_COL!r} が見つかりません: {header}") from None
        for row in reader:
            if len(row) <= max(ci, ui) or not any(c.strip() for c in row):
                continue
            name = first_level(row[ci])
            g = groups.get(name)
            if g is None:
                raise ProductError(f"対応表にないカテゴリーがあります: {name!r}(config/yahoo_groups.csv に追加してください)")
            url = row[ui].strip()
            ent = stores.setdefault(g, {}).get(url)
            if ent is None:
                stores[g][url] = [row, {name: None}]
            else:
                ent[1][name] = None
    result: dict[str, dict] = {}
    for g, by_url in stores.items():
        counts: dict[str, int] = {}
        path = out_dir / f"{g}.csv"
        with open(path, "w", encoding="utf-8-sig" if bom or enc == "utf-8-sig" else enc, newline="") as w:
            writer = csv.writer(w, lineterminator=newline)
            writer.writerow(header)
            for url, (row, names) in by_url.items():
                row = list(row)
                row[ci] = SUBCATEGORY_SEP.join(names)
                writer.writerow(row)
                for n in names:
                    counts[n] = counts.get(n, 0) + 1
        subs = [n for n, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
        result[g] = {"path": path, "stores": len(by_url), "subcategories": subs}
    return result


def make_zip(csv_path: Path, zip_path: Path, inner_name: str) -> None:
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(csv_path, arcname=inner_name)


# ---- 既存商品の商品名・説明文の更新(書式は既存のものを保つ) ----
_COUNT_RE = re.compile(r"約([\d,]+)件")


def format_count(old: str, n: int) -> str:
    """既存の書式(カンマの有無)に合わせて「約N件」の N を作る。"""
    return f"{n:,}" if "," in old else str(n)


def new_title(old_title: str, n: int) -> str:
    m = _COUNT_RE.search(old_title)
    if not m:
        raise ProductError(f"商品名に「約N件」が見つかりません: {old_title!r}")
    return old_title[: m.start(1)] + format_count(m.group(1), n) + old_title[m.end(1):]


def new_description(old: str, n: int, acquired: str, subcategories: list[str]) -> str:
    """既存の説明文のうち、件数・データ取得日・サブカテゴリー一覧だけを更新する(それ以外の文章はそのまま)。

    acquired は「2026.12.02」の形。見つからない部分があれば例外にする(想定外の書式を壊さないため)。
    """
    m = _COUNT_RE.search(old)
    if not m:
        raise ProductError("説明文に「約N件」が見つかりません")
    text = old[: m.start(1)] + format_count(m.group(1), n) + old[m.end(1):]
    line = f"（データ取得日 {acquired}）"
    if "（データ取得日" in text:
        text = re.sub(r"（データ取得日[^）]*）", line, text, count=1)
    else:  # 概要の行(最初の行)の直後に入れる
        first, sep, rest = text.partition("\n")
        text = first + "\n" + line + (sep + rest if sep else "")
    block = re.compile(r"(■データに含まれるサブカテゴリー\n)(.*?)(\n\n|\Z)", re.S)
    if block.search(text):
        text = block.sub(lambda mm: mm.group(1) + "、".join(subcategories) + mm.group(3), text, count=1)
    return text


from dataclasses import dataclass  # noqa: E402


@dataclass(frozen=True)
class YahooProduct:
    group: str
    base_item_id: str
    file_stem: str
    theme: str
    price: int  # 現在の BASE の価格(変更しない)


def load_yahoo_products(path: str) -> list[YahooProduct]:
    from .images import DEFAULT_THEME, THEMES

    with open(path, encoding="utf-8-sig") as f:
        lines = [ln for ln in f.read().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    out: list[YahooProduct] = []
    seen: set[str] = set()
    for n, rec in enumerate(csv.DictReader(lines), start=2):
        rec = {(k or "").strip(): (v or "").strip() for k, v in rec.items()}
        try:
            item_id, price = rec["base_item_id"], int(rec["price"].replace(",", ""))
            group = rec["group"]
        except (KeyError, ValueError):
            raise ProductError(f"{path} {n} 行目: group, base_item_id, price は必須です(price は数字)") from None
        if not item_id.isdigit() or item_id in seen:
            raise ProductError(f"{path} {n} 行目: base_item_id が不正か重複しています: {item_id!r}")
        seen.add(item_id)
        theme = rec.get("theme") or DEFAULT_THEME
        if theme not in THEMES:
            raise ProductError(f"{path} {n} 行目: theme は {sorted(THEMES)} のいずれか: {theme!r}")
        out.append(YahooProduct(group, item_id, rec.get("file_stem") or group, theme, price))
    return out

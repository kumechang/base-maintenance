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

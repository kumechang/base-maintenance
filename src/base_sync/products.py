"""新規商品の準備: S3 の CSV から 件数 → 金額 → 商品画像 → 商品情報(JSON) を作る。

金額 = 件数 × 0.7 円を 100 円単位で切り捨て。
"""
from __future__ import annotations

import csv
import json
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .images import ImageSpec, render_all
from .mapping import MappingRow
from .s3 import download, find_latest

UNIT_PRICE_NUM, UNIT_PRICE_DEN = 7, 10  # 0.7 円/件(浮動小数の誤差を避けるため整数の分数で持つ)
PRICE_STEP = 100


class ProductError(ValueError):
    pass


def compute_price(count: int) -> int:
    """件数×0.7円 を 100円単位で切り捨てる。例: 123,456件 → 86,419.2円 → 86,400円"""
    return (count * UNIT_PRICE_NUM // UNIT_PRICE_DEN) // PRICE_STEP * PRICE_STEP


def count_records(path: Path, has_header: bool = True) -> int:
    """CSV のデータ行数(ヘッダー行と空行を除く)。UTF-8(BOM可)で読めなければ Shift_JIS(cp932)で読む。"""
    for enc in ("utf-8-sig", "cp932"):
        try:
            with open(path, encoding=enc, newline="") as f:
                n = sum(1 for row in csv.reader(f) if any(c.strip() for c in row))
            return max(n - (1 if has_header else 0), 0)
        except UnicodeDecodeError:
            continue
    raise ProductError(f"{path.name}: 文字コードを判別できません(UTF-8 / Shift_JIS 以外)")


@dataclass(frozen=True)
class ProductSpec:
    s3_key: str  # 完全一致、または * ? を含むパターン(最新を採用)
    source: str  # データ取得元(例: au)
    name: str  # 商品名の後半(例: データリスト)
    fmt: str = "CSV"
    slug: str = ""  # 出力フォルダ名。省略時は S3 キーのファイル名から作る


def load_products(path: str) -> list[ProductSpec]:
    with open(path, encoding="utf-8-sig") as f:
        lines = [ln for ln in f.read().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    out = []
    for n, rec in enumerate(csv.DictReader(lines), start=2):
        rec = {(k or "").strip(): (v or "").strip() for k, v in rec.items()}
        if not (rec.get("s3_key") and rec.get("source") and rec.get("name")):
            raise ProductError(f"{path} {n} 行目: s3_key, source, name は必須です")
        slug = rec.get("slug") or re.sub(r"[^\w-]+", "-", PurePosixPath(rec["s3_key"]).stem.replace("*", "")).strip("-") or f"product{n}"
        out.append(ProductSpec(rec["s3_key"], rec["source"], rec["name"], rec.get("format") or "CSV", slug))
    return out


def build_description(p: ProductSpec, count: int, price: int) -> str:
    return (
        f"{p.source}のデータリスト({p.fmt}形式)です。\n"
        f"・データ取得元: {p.source}\n・データ形式: {p.fmt}\n・データ件数: {count:,}件\n・販売価格: {price:,}円\n"
        "購入後、ダウンロードしてご利用いただけます。"
    )


def prepare_all(s3, bucket: str, spec_path: str, out_dir: Path) -> list[dict]:
    results = []
    with tempfile.TemporaryDirectory(prefix="base-prepare-") as tmp:
        for p in load_products(spec_path):
            obj = find_latest(s3, bucket, MappingRow(p.s3_key, "0", PurePosixPath(p.s3_key).name))
            if obj is None:
                raise ProductError(f"S3 に見つかりません: s3://{bucket}/{p.s3_key}")
            local = Path(tmp) / PurePosixPath(obj.key).name
            download(s3, bucket, obj, str(local))
            count = count_records(local)
            price = compute_price(count)
            if price <= 0:
                raise ProductError(f"{obj.key}: 件数 {count} では金額が 0 円になります(143件未満)")
            dest = out_dir / p.slug
            dest.mkdir(parents=True, exist_ok=True)
            render_all(
                [ImageSpec("image.png", "", p.name, "", f"{count:,}件", price, p.fmt, "modern", p.source)], dest
            )
            info = {
                "title": f"{p.source} {p.name}｜{count:,}件｜{p.fmt}",
                "source": p.source, "name": p.name, "format": p.fmt,
                "count": count, "price": price,
                "description": build_description(p, count, price),
                "s3_key": obj.key, "s3_etag": obj.etag,
                "csv_filename": local.name,
                "image": "image.png",
            }
            (dest / "product.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"OK    {info['title']} → ¥{price:,}  ({dest}/)")
            results.append(info)
    return results

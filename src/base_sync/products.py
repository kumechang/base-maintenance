"""新規商品の準備: S3 の CSV から 件数 → 金額 → 商品画像 → 商品情報(JSON) を作る。

金額 = 件数 × 0.7 円を 100 円単位で切り捨て。
"""
from __future__ import annotations

import csv
import json
import re
import shutil
import tempfile
from dataclasses import dataclass
from fractions import Fraction
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from .images import DEFAULT_THEME, THEMES, ImageSpec, render_all
from .mapping import MappingRow
from .s3 import download, find_latest

JST = timezone(timedelta(hours=9))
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


def approx_count(count: int) -> int:
    """表示用の件数。100件単位に四捨五入(既存商品の「約3,000件」「約11,300件」の書き方に合わせる)。"""
    return (count + 50) // 100 * 100


def read_header(path: Path) -> list[str]:
    """CSV の1行目(列名)だけを読む。データ行は読まない。"""
    for enc in ("utf-8-sig", "cp932"):
        try:
            with open(path, encoding=enc, newline="") as f:
                return [c.strip() for c in next(csv.reader(f), []) if c.strip()]
        except UnicodeDecodeError:
            continue
    return []


def _detect(path: Path) -> tuple[str, bool, str]:
    """(文字コード, BOM の有無, 改行) を返す。"""
    raw = path.read_bytes()
    head = raw[:65536]
    newline = "\r\n" if b"\r\n" in head else "\n"
    for enc in ("utf-8-sig", "cp932"):
        try:
            raw.decode(enc)
            return enc, head.startswith(b"\xef\xbb\xbf"), newline
        except UnicodeDecodeError:
            continue
    raise ProductError(f"{path.name}: 文字コードを判別できません(UTF-8 / Shift_JIS 以外)")


def filled_columns(path: Path) -> list[str]:
    """1行でも値が入っている列の名前(CSV の並び順)。全行が空欄の列は含めない。"""
    enc, _, _ = _detect(path)
    with open(path, encoding=enc, newline="") as f:
        reader = csv.reader(f)
        header = [c.strip() for c in next(reader, [])]
        seen = [False] * len(header)
        for row in reader:
            for i, c in enumerate(row[: len(header)]):
                if c.strip():
                    seen[i] = True
    return [h for h, ok in zip(header, seen) if ok and h]


def fill_rates(path: Path) -> tuple[int, dict[str, int]]:
    """(データ行数, 列名 → 値が入っている行数)。全行を1回だけ読む。"""
    enc, _, _ = _detect(path)
    with open(path, encoding=enc, newline="") as f:
        reader = csv.reader(f)
        header = [c.strip() for c in next(reader, [])]
        filled = [0] * len(header)
        rows = 0
        for row in reader:
            if not any(c.strip() for c in row):
                continue
            rows += 1
            for i, c in enumerate(row[: len(header)]):
                if c.strip():
                    filled[i] += 1
    return rows, {h: n for h, n in zip(header, filled) if h}


def unit_rate(text: str) -> tuple[int, int]:
    """「0.45」のような単価(円/件)を、誤差の出ない整数の分数 (分子, 分母) にする。"""
    try:
        fr = Fraction(text.strip())
    except (ValueError, ZeroDivisionError):
        raise ProductError(f"unit_price は 0.45 のような数字で指定してください: {text!r}") from None
    if fr <= 0:
        raise ProductError(f"unit_price は0より大きい数字で指定してください: {text!r}")
    return fr.numerator, fr.denominator


def make_sample_csv(src: Path, dest: Path, n_rows: int = 5) -> int:
    """CSV の先頭 n_rows 件(ヘッダー行+データ行)を、元と同じ文字コード・BOM・改行で書き出す。"""
    enc, bom, newline = _detect(src)
    out_enc = "utf-8-sig" if (enc == "utf-8-sig" and bom) else ("utf-8" if enc == "utf-8-sig" else enc)
    written = 0
    with open(src, encoding=enc, newline="") as f, open(dest, "w", encoding=out_enc, newline="") as g:
        reader = csv.reader(f)
        writer = csv.writer(g, lineterminator=newline)
        writer.writerow(next(reader, []))
        for row in reader:
            if not any(c.strip() for c in row):
                continue
            writer.writerow(row)
            written += 1
            if written >= n_rows:
                break
    return written


def publish_sample(s3, bucket: str, name: str, path: Path, url: str) -> None:
    """サンプルを公開用バケットに保存し、公開URLから同じ内容を取得できることを確認する(リンク切れの防止)。"""
    import urllib.request

    data = path.read_bytes()
    s3.put_object(Bucket=bucket, Key=name, Body=data, ContentType="text/csv")
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            got = r.read()
    except Exception as e:
        raise ProductError(
            f"サンプルを保存しましたが、公開URLから取得できません({e})。バケット {bucket} の公開設定を確認してください: {url}"
        ) from None
    if got != data:
        raise ProductError(f"公開URLの内容が保存したサンプルと一致しません: {url}")


def sample_url(bucket: str, region: str, name: str) -> str:
    return f"https://{bucket}.s3.{region}.amazonaws.com/{name}"


@dataclass(frozen=True)
class ProductSpec:
    s3_key: str  # 完全一致、または * ? を含むパターン(最新を採用)
    source: str  # データ取得元(例: au)
    name: str  # 商品名の後半(例: データリスト)
    fmt: str = "CSV"
    slug: str = ""  # 出力フォルダ名/登録済みの識別子。省略時は S3 キーのファイル名から作る
    upload_name: str = ""  # BASE に載せる(購入者がダウンロードする)ファイル名。省略時は S3 のファイル名から「_latest」を除いたもの
    stock: int = 9999  # BASE の在庫数
    sample_name: str = ""  # サンプルデータ(上から5件)のファイル名。省略時は sample_<ファイル名>.csv
    category: str = ""  # BASE の既存カテゴリ名(任意。画面上のカテゴリ名と完全一致。未作成のカテゴリは作れません)
    theme: str = DEFAULT_THEME  # 商品画像の配色(images.THEMES のキー)。データ取得元ごとに変えると取得元の違いが伝わる
    price: int = 0  # 0 = 件数×0.7円(100円単位で切り捨て)。1以上ならその金額で固定(件数が大きく変わらない間は価格を動かさない商品用)
    unit_price: str = ""  # 例: 0.45。price が 0 のとき、表示する件数(約N件)×この単価を 100円単位で切り捨てる。空欄なら 件数×0.7円
    note: str = ""  # 説明文の「■ご注意」に載せる文章(例: 情報の網羅性が他のリストより低いこと)。載せると主な項目の入力率も自動で付く


def load_products(path: str) -> list[ProductSpec]:
    with open(path, encoding="utf-8-sig") as f:
        lines = [ln for ln in f.read().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    out = []
    for n, rec in enumerate(csv.DictReader(lines), start=2):
        rec = {(k or "").strip(): (v or "").strip() for k, v in rec.items()}
        if not (rec.get("s3_key") and rec.get("source") and rec.get("name")):
            raise ProductError(f"{path} {n} 行目: s3_key, source, name は必須です")
        slug = rec.get("slug") or re.sub(r"[^\w-]+", "-", PurePosixPath(rec["s3_key"]).stem.replace("*", "")).strip("-") or f"product{n}"
        stem = PurePosixPath(rec["s3_key"]).name
        upload_name = rec.get("upload_name") or stem.replace("_latest", "")
        if "*" in upload_name or "/" in upload_name:
            raise ProductError(f"{path} {n} 行目: upload_name を指定してください(ワイルドカード/パス区切りは使えません)")
        try:
            stock = int(rec.get("stock") or 9999)
        except ValueError:
            raise ProductError(f"{path} {n} 行目: stock は数字で指定してください") from None
        sample_name = rec.get("sample_name") or f"sample_{PurePosixPath(upload_name).stem}.csv"
        if "/" in sample_name or "*" in sample_name:
            raise ProductError(f"{path} {n} 行目: sample_name が不正です: {sample_name!r}")
        theme = rec.get("theme") or DEFAULT_THEME
        if theme not in THEMES:
            raise ProductError(f"{path} {n} 行目: theme は {sorted(THEMES)} のいずれか: {theme!r}")
        try:
            fixed_price = int((rec.get("price") or "0").replace(",", ""))
        except ValueError:
            raise ProductError(f"{path} {n} 行目: price は数字で指定してください") from None
        if fixed_price < 0:
            raise ProductError(f"{path} {n} 行目: price は0以上で指定してください")
        unit = rec.get("unit_price", "")
        if unit:
            try:
                unit_rate(unit)
            except ProductError as e:
                raise ProductError(f"{path} {n} 行目: {e}") from None
        out.append(ProductSpec(rec["s3_key"], rec["source"], rec["name"], rec.get("format") or "CSV", slug,
                               upload_name, stock, sample_name, rec.get("category", ""), theme, fixed_price, unit, rec.get("note", "")))
    return out


def build_title(p: ProductSpec, count: int) -> str:
    """既存商品に合わせた商品名。例: au PAY マーケット法人名簿全件データ(CSVデータ/約5,200件)"""
    return f"{p.source}{p.name}({p.fmt}データ/約{approx_count(count):,}件)"


def acquired_date(last_modified: datetime):
    """データ取得日 = S3 上の CSV の最終更新日(日本時間)。クローラーが CSV をアップロードした日。"""
    return last_modified.astimezone(JST).date()


def jp_date(d) -> str:
    return f"{d.year}年{d.month}月{d.day}日"


COVERAGE_COLUMNS = ("会社名（商号）", "住所", "お問い合わせ電話番号", "お問い合わせメールアドレス", "お問い合わせフォームURL")  # 入力率を載せる主な項目


def coverage_text(rows: int, rates: dict[str, int]) -> str:
    """主な項目の入力率(例: 会社名（商号）31% / 住所 29%)。説明文の「■ご注意」に載せる。"""
    items = [f"{c} {rates[c] * 100 // rows}%" for c in COVERAGE_COLUMNS if c in rates and rows]
    return " / ".join(items)


def build_description(p: ProductSpec, count: int, columns: list[str], acquired=None, sample_link: str = "",
                      coverage: str = "") -> str:
    """既存商品(中国地方など)の説明文の構成に合わせる: 概要 → 含まれている項目 → 商品送付方法 → 注記。

    データ取得日は、概要の直後の行に「（データ取得日 2026.12.01）」の形で入れる。
    """
    intro = f"{p.source}に出店している企業のリストです。約{approx_count(count):,}件のデータが入っている{p.fmt}ファイルです。"
    if acquired:
        intro += f"\n（データ取得日 {acquired.strftime('%Y.%m.%d')}）"
    parts = [intro]
    if p.note:
        note = p.note + (f"\n主な項目の入力率(全{approx_count(count):,}件中): {coverage}" if coverage else "")
        parts.append("■ご注意(情報の網羅性について)\n" + note)
    if columns:
        parts.append("■データに含まれている項目\n" + "\n".join(columns))
    if sample_link:
        parts.append(f"■サンプルデータ\nサンプルデータ(上から5件)はこちらをクリックしてください。\n{sample_link}")
    parts.append(f"■商品送付方法\n決済完了後、{p.fmt}ファイルをダウンロードすることができます。")
    parts.append("※データはすべてインターネットに公開されているものを弊社が独自に集めたものです。")
    return "\n\n".join(parts)


def build_info(p: ProductSpec, local: Path, obj, out_dir: Path, sample_bucket: str = "",
               sample_region: str = "ap-northeast-1", with_image: bool = True) -> dict:
    """ダウンロード済みの CSV(local)と S3 オブジェクト(obj)から、BASE に載せる内容(商品名・金額・説明文・画像・サンプル)を作る。"""
    count = count_records(local)
    header_cols = read_header(local)
    columns = filled_columns(local)  # 全行が空欄の列は説明文に載せない
    empty_cols = [c for c in header_cols if c not in columns]
    if p.price:
        price = p.price
    elif p.unit_price:
        num, den = unit_rate(p.unit_price)
        price = approx_count(count) * num // den // PRICE_STEP * PRICE_STEP  # 画像・商品名に出る「約N件」×単価
    else:
        price = compute_price(count)
    coverage = ""
    if p.note:
        rows, rates = fill_rates(local)
        coverage = coverage_text(rows, rates)
    acquired = acquired_date(obj.last_modified)
    if price <= 0:
        raise ProductError(f"{obj.key}: 件数 {count} では金額が 0 円になります(143件未満)")
    dest = out_dir / p.slug
    dest.mkdir(parents=True, exist_ok=True)
    if with_image:
        render_all(
            [ImageSpec("image.png", "", p.name, "", f"約{approx_count(count):,}件", price, p.fmt, "modern", p.source,
                       acquired.strftime("%Y.%m.%d"), p.theme)], dest
        )
    sample_rows = make_sample_csv(local, dest / p.sample_name)
    link = sample_url(sample_bucket, sample_region, p.sample_name) if sample_bucket else ""
    info = {
        "title": build_title(p, count),
        "source": p.source, "name": p.name, "format": p.fmt,
        "count": count, "count_display": approx_count(count), "price": price,
        "columns": columns,
        "acquired_on": acquired.isoformat(),
        "description": build_description(p, count, columns, acquired, link, coverage),
        "s3_key": obj.key, "s3_etag": obj.etag,
        "csv_filename": p.upload_name,
        "image": "image.png",
        "empty_columns": empty_cols,
        "sample_name": p.sample_name, "sample_rows": sample_rows, "sample_url": link,
        "sample_path": str(dest / p.sample_name),
    }
    if local != dest / p.upload_name:
        shutil.copyfile(local, dest / p.upload_name)  # BASE へのアップロード用(Actions の成果物には含めない)
    info.update(slug=p.slug, upload_name=p.upload_name, stock=p.stock, category=p.category,
                csv_path=str(dest / p.upload_name), image_path=str(dest / "image.png"))
    info_public = {k: v for k, v in info.items() if k not in ("csv_path", "image_path", "sample_path")}
    (dest / "product.json").write_text(json.dumps(info_public, ensure_ascii=False, indent=2), encoding="utf-8")
    return info


def prepare_all(s3, bucket: str, spec_path: str, out_dir: Path, sample_bucket: str = "", sample_region: str = "ap-northeast-1") -> list[dict]:
    results = []
    with tempfile.TemporaryDirectory(prefix="base-prepare-") as tmp:
        for p in load_products(spec_path):
            obj = find_latest(s3, bucket, MappingRow(p.s3_key, "0", PurePosixPath(p.s3_key).name))
            if obj is None:
                raise ProductError(f"S3 に見つかりません: s3://{bucket}/{p.s3_key}")
            local = Path(tmp) / PurePosixPath(obj.key).name
            download(s3, bucket, obj, str(local))
            info = build_info(p, local, obj, out_dir, sample_bucket, sample_region)
            print(f"OK    {info['title']} → ¥{info['price']:,}  ({out_dir / p.slug}/)")
            results.append(info)
    return results

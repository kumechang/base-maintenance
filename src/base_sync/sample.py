"""CSV の「個人情報を伏せた見本」を作る。

ログは public リポジトリでは誰でも読めるため、元の値は一切出力しない。
列名に頼らず、すべてのセルを文字の種類で置き換える(列が増えても個人情報が漏れない):
  数字 → 9 / 英字 → x(大文字は X) / 漢字・かな・全角などの非ASCII → ● / ASCII の記号・空白 → そのまま
例: 090-1234-5678 → 999-9999-9999 / taro@example.com → xxxx@xxxxxxx.xxx / 山田太郎 → ●●●●
例外として、個人情報ではない「カテゴリー」列だけは、そのまま表示する。
"""
from __future__ import annotations

import csv
import tempfile
from pathlib import Path, PurePosixPath

from .mapping import MappingRow
from .products import load_products
from .s3 import download, find_latest

PLAIN_COLUMNS = {"カテゴリー"}  # 店舗の商品カテゴリ。個人情報ではない
MAX_CELL = 40  # 長いセルは先頭だけ(置き換え後の長さの目安にする)


def mask_cell(value: str) -> str:
    out = []
    for ch in value[:MAX_CELL]:
        if ch.isascii():
            if ch.isdigit():
                out.append("9")
            elif ch.isalpha():
                out.append("X" if ch.isupper() else "x")
            else:
                out.append(ch)  # ASCII の記号・空白
        elif ch.isspace():
            out.append(ch)
        else:
            out.append("●")  # 漢字・かな・全角数字/英字・全角記号など
    return "".join(out) + ("…" if len(value) > MAX_CELL else "")


def inspect_csv(path: Path, n_rows: int = 5) -> dict:
    """形式(文字コード・改行・BOM)と、伏せ字にした先頭 n_rows 行、列ごとの記入率を返す。"""
    head = path.read_bytes()[:65536]
    info = {
        "bom": head.startswith(b"\xef\xbb\xbf"),
        "newline": "CRLF" if b"\r\n" in head else "LF",
    }
    encoding = None
    for enc in ("utf-8-sig", "cp932"):
        try:
            path.read_bytes().decode(enc)
            encoding = enc
            break
        except UnicodeDecodeError:
            continue
    info["encoding"] = {"utf-8-sig": "UTF-8", "cp932": "Shift_JIS(cp932)"}.get(encoding, "不明")

    with open(path, encoding=encoding or "utf-8", errors="replace", newline="") as f:
        reader = csv.reader(f)
        header = next(reader, [])
        filled = [0] * len(header)
        samples, total = [], 0
        for row in reader:
            if not any(c.strip() for c in row):
                continue
            total += 1
            for i, c in enumerate(row[: len(header)]):
                if c.strip():
                    filled[i] += 1
            if len(samples) < n_rows:
                samples.append(
                    [c if (i < len(header) and header[i].strip() in PLAIN_COLUMNS) else mask_cell(c)
                     for i, c in enumerate(row)]
                )
    info.update(
        header=[h.strip() for h in header],
        rows=total,
        fill_rate=[round(100 * x / total) if total else 0 for x in filled],
        samples=samples,
    )
    return info


def render(info: dict, title: str) -> str:
    lines = [f"=== {title} ===",
             f"文字コード: {info['encoding']}{'(BOM付き)' if info['bom'] else ''} / 改行: {info['newline']} / データ行: {info['rows']:,} / 列数: {len(info['header'])}",
             "--- 列と記入率(空欄でない行の割合) ---"]
    for h, r in zip(info["header"], info["fill_rate"]):
        lines.append(f"  {h}: {r}%")
    lines.append("--- 先頭の行(伏せ字: 数字=9 英字=x 漢字かな=● 記号はそのまま) ---")
    for n, row in enumerate(info["samples"], 1):
        lines.append(f"[行{n}]")
        for h, v in zip(info["header"], row):
            lines.append(f"  {h}: {v}")
    return "\n".join(lines)


def sample_products(s3, bucket: str, spec_path: str, n_rows: int = 5) -> list[str]:
    outs = []
    with tempfile.TemporaryDirectory(prefix="base-sample-") as tmp:
        for p in load_products(spec_path):
            obj = find_latest(s3, bucket, MappingRow(p.s3_key, "0", PurePosixPath(p.s3_key).name))
            if obj is None:
                raise FileNotFoundError(f"S3 に見つかりません: s3://{bucket}/{p.s3_key}")
            local = Path(tmp) / PurePosixPath(obj.key).name
            download(s3, bucket, obj, str(local))
            outs.append(render(inspect_csv(local, n_rows), f"{p.slug}({obj.key})"))
    return outs

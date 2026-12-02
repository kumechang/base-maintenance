"""CSV の「個人情報を伏せた見本」を作る。

ログは public リポジトリでは誰でも読めるため、元の値は一切出力しない。
列名に頼らず、すべてのセルを文字の種類で置き換える(列が増えても個人情報が漏れない):
  数字 → 9 / 英字 → x(大文字は X) / 漢字・かな・全角などの非ASCII → ● / ASCII の記号・空白 → そのまま
例: 090-1234-5678 → 999-9999-9999 / taro@example.com → xxxx@xxxxxxx.xxx / 山田太郎 → ●●●●
例外として、個人情報ではない「カテゴリー」列だけは、そのまま表示する。
"""
from __future__ import annotations

import re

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


_SENSITIVE_COL = re.compile(r"電話|tel|fax|メール|mail|氏名|代表者|責任者|担当|名前|住所|郵便|会社|商号|社名|ストア名|店名|店舗名|url|サイト|seller|company|contact|store_name", re.I)


def _detect_encoding(path: Path) -> str:
    """先頭だけで文字コードを判別する(大きなファイルを丸ごと読まない)。UTF-8(BOM可)でなければ Shift_JIS。"""
    import codecs

    head = path.open("rb").read(4 * 1024 * 1024)
    dec = codecs.getincrementaldecoder("utf-8-sig")()
    try:
        dec.decode(head, final=False)  # 末尾で多バイト文字が途切れていても失敗にしない
        return "utf-8-sig"
    except UnicodeDecodeError:
        return "cp932"


def analyze_csv(path: Path, max_distinct: int = 300, top: int = 60, focus: list[str] | None = None,
                unique: list[str] | None = None) -> list[str]:
    """大きな CSV の構造を調べる。列名・行数・列ごとの入力率と、値の種類が少ない列(カテゴリなど)の件数の内訳だけを出す。

    個人情報になり得る列(氏名・連絡先・住所など)と、値の種類が多い列は、中身を出さない。
    focus に列名を指定すると、その列だけは値の種類が多くても詳しく調べる(値の種類・区切り文字・上位の値)。個人情報の列は指定しても出さない。
    """
    focus = [f.strip() for f in (focus or []) if f.strip()]
    unique = [u.strip() for u in (unique or []) if u.strip()]
    enc = _detect_encoding(path)
    with open(path, encoding=enc, newline="") as f:
        reader = csv.reader(f)
        header = [c.strip() for c in next(reader, [])]
        n = len(header)
        rows = 0
        filled = [0] * n
        counters: list[dict | None] = [None if _SENSITIVE_COL.search(h) else {} for h in header]
        focus_idx = {i for i, h in enumerate(header) if h in focus and not _SENSITIVE_COL.search(h)}
        unique_sets = {i: set() for i, h in enumerate(header) if h in unique}  # 種類の数だけを数える(値は出さない)
        for row in reader:
            if not any(c.strip() for c in row):
                continue
            rows += 1
            for i in range(min(n, len(row))):
                v = row[i].strip()
                if not v:
                    continue
                filled[i] += 1
                if i in unique_sets:
                    unique_sets[i].add(v)
                d = counters[i]
                if d is not None:
                    d[v] = d.get(v, 0) + 1
                    if i not in focus_idx and (len(d) > max_distinct or len(v) > 40):
                        counters[i] = None  # 値の種類が多い/長い列は内訳を出さない
    out = [f"文字コード: {enc} / 列数: {n} / データ行数: {rows:,}"]
    for i, st in unique_sets.items():
        out.append(f"[ユニーク] {header[i]}: {len(st):,} 種類(値は表示しません)")
    for i, h in enumerate(header):
        out.append(f"[{i + 1}] {h}: 入力あり {filled[i]:,} / {rows:,}")
        d = counters[i]
        if d and i in focus_idx:
            items = sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))
            seps = {sep: sum(c for k, c in d.items() if sep in k) for sep in (">", "/", "|", "、", ",", "＞", " ")}
            out.append(f"    [詳細] 値の種類 {len(d):,} / 最長 {max(len(k) for k in d)} 文字 / 区切り文字を含む行数: "
                       + ", ".join(f"{sp!r}={c:,}" for sp, c in seps.items() if c))
            out.append("    [詳細] 上位 80 値: " + " / ".join(f"{k}={c:,}" for k, c in items[:80]))
            first: dict[str, int] = {}
            for k, c in d.items():
                head = k.split("/", 1)[0]
                first[head] = first.get(head, 0) + c
            fitems = sorted(first.items(), key=lambda kv: (-kv[1], kv[0]))
            out.append(f"    [詳細] 最初の「/」より前(第1階層) {len(first):,} 種: " + " / ".join(f"{k}={c:,}" for k, c in fitems[:600]))
        elif d:
            items = sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))
            out.append(f"    値の種類 {len(d)}: " + " / ".join(f"{k}={c:,}" for k, c in items[:top])
                       + (f" …他 {len(d) - top} 種" if len(d) > top else ""))
    return out

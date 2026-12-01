"""対応表(mapping.csv)の読み込み。ローカルファイルまたは s3://bucket/key を指定できる。"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from pathlib import PurePosixPath


class MappingError(ValueError):
    pass


@dataclass(frozen=True)
class MappingRow:
    s3_key: str  # 完全一致のキー、または * ? を含むパターン
    base_item_id: str
    upload_name: str  # BASE にアップロードするときのファイル名

    @property
    def is_pattern(self) -> bool:
        return any(c in self.s3_key for c in "*?[")

    @property
    def list_prefix(self) -> str:
        """ListObjectsV2 に渡す Prefix(最初のワイルドカードより前)。"""
        for i, c in enumerate(self.s3_key):
            if c in "*?[":
                return self.s3_key[:i]
        return self.s3_key


def parse_mapping(text: str) -> list[MappingRow]:
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if not lines:
        return []
    reader = csv.DictReader(io.StringIO("\n".join(lines)))
    required = {"s3_key", "base_item_id"}
    if not reader.fieldnames or not required <= {f.strip() for f in reader.fieldnames}:
        raise MappingError(f"対応表のヘッダーに {sorted(required)} が必要です: {reader.fieldnames}")

    rows: list[MappingRow] = []
    seen_items: dict[str, str] = {}
    for n, raw in enumerate(reader, start=2):
        rec = {(k or "").strip(): (v or "").strip() for k, v in raw.items()}
        key, item_id = rec.get("s3_key", ""), rec.get("base_item_id", "")
        if not key or not item_id:
            raise MappingError(f"対応表 {n} 行目: s3_key と base_item_id は必須です")
        if not item_id.isdigit():
            raise MappingError(f"対応表 {n} 行目: base_item_id は数字のみ: {item_id!r}")
        if item_id in seen_items:
            raise MappingError(
                f"対応表 {n} 行目: 商品 {item_id} が重複しています(他: {seen_items[item_id]})"
            )
        seen_items[item_id] = key
        name = rec.get("upload_name") or PurePosixPath(key).name
        if "*" in name or "?" in name:
            raise MappingError(f"対応表 {n} 行目: ファイル名にワイルドカードは使えません。upload_name を指定してください")
        if "/" in name or "\\" in name or name in {".", ".."}:
            raise MappingError(f"対応表 {n} 行目: upload_name が不正です: {name!r}")
        rows.append(MappingRow(s3_key=key, base_item_id=item_id, upload_name=name))
    return rows


def load_mapping(source: str, s3_client=None) -> list[MappingRow]:
    if source.startswith("s3://"):
        from .s3 import parse_s3_uri

        bucket, key = parse_s3_uri(source)
        body = s3_client.get_object(Bucket=bucket, Key=key)["Body"].read()
        return parse_mapping(body.decode("utf-8-sig"))
    with open(source, encoding="utf-8-sig") as f:
        return parse_mapping(f.read())

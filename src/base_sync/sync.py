"""計画(何を差し替えるか)と実行。"""
from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .mapping import MappingRow
from .s3 import S3Object, StateStore, download, find_latest


@dataclass
class Plan:
    pending: list[tuple[MappingRow, S3Object]] = field(default_factory=list)
    up_to_date: list[MappingRow] = field(default_factory=list)
    missing: list[MappingRow] = field(default_factory=list)  # S3 に該当ファイルなし
    never_synced_missing: list[MappingRow] = field(default_factory=list)  # 一度も反映できておらず S3 にもない = 設定ミスの疑い


def build_plan(s3, bucket: str, rows: list[MappingRow], state: StateStore) -> Plan:
    plan = Plan()
    for row in rows:
        obj = find_latest(s3, bucket, row)
        if obj is None:
            plan.missing.append(row)
            if row.base_item_id not in state.items:
                plan.never_synced_missing.append(row)
        elif state.is_current(row.base_item_id, obj):
            plan.up_to_date.append(row)
        else:
            plan.pending.append((row, obj))
    return plan


def validate_csv_file(path: Path) -> None:
    """明らかな不良(空ファイル)だけ弾く。中身は加工せずそのまま BASE に渡す。"""
    if path.stat().st_size == 0:
        raise ValueError("ファイルサイズが 0 バイトです")
    head = path.read_bytes()[:4096]
    if b"\x00" in head:
        raise ValueError("バイナリファイルのようです(CSVではない可能性)")


def execute(
    s3,
    bucket: str,
    plan: Plan,
    state: StateStore,
    replace: Callable[[str, Path, str], None],
) -> list[str]:
    """pending を順に反映する。失敗した分のメッセージのリストを返す。"""
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="base-sync-") as tmp:
        for row, obj in plan.pending:
            label = f"商品 {row.base_item_id} <- s3://{bucket}/{obj.key}"
            try:
                dest = Path(tmp) / row.base_item_id / row.upload_name
                dest.parent.mkdir(parents=True)
                download(s3, bucket, obj, str(dest))
                validate_csv_file(dest)
                replace(row.base_item_id, dest, row.upload_name)
                state.mark_done(row.base_item_id, obj)
                print(f"OK    {label}")
            except Exception as e:  # 1件の失敗で他の商品を止めない
                errors.append(f"{label}: {e}")
                print(f"FAIL  {label}: {e}")
    return errors

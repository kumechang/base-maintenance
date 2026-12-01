"""コマンドライン。

  python -m base_sync plan              # 差し替え対象を表示(ブラウザ不要)。GitHub Actions 用に pending= を出力
  python -m base_sync run [--dry-run]   # 差し替えを実行
  python -m base_sync inspect --item ID # 商品編集画面の構造を調べる(初回の調整用)
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import boto3

from .base_client import BaseClient, LoginError, browser_session, pause
from .mapping import MappingError, load_mapping
from .s3 import StateStore, parse_s3_uri
from .sync import Plan, build_plan, execute

DEFAULT_STATE_KEY = ".base-sync/state.json"


def env(name: str, default: str | None = None, required: bool = False) -> str:
    v = os.environ.get(name, default)
    if required and not v:
        sys.exit(f"環境変数 {name} が未設定です")
    return v or ""


def gh_output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")


def gh_summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text + "\n")


def setup():
    bucket = env("S3_BUCKET", required=True)
    s3 = boto3.client("s3")
    state_uri = env("STATE_S3_URI")
    if state_uri:
        state_bucket, state_key = parse_s3_uri(state_uri)
    else:
        state_bucket, state_key = bucket, env("STATE_KEY", DEFAULT_STATE_KEY)
    state = StateStore(s3, state_bucket, state_key)
    state.load()
    rows = load_mapping(env("MAPPING_SOURCE", "config/mapping.csv"), s3)
    return s3, bucket, rows, state


def print_plan(plan: Plan, bucket: str) -> None:
    for row, obj in plan.pending:
        print(f"PENDING  商品 {row.base_item_id} <- s3://{bucket}/{obj.key} ({obj.size:,} bytes, {obj.last_modified:%Y-%m-%d %H:%M} UTC)")
    for row in plan.up_to_date:
        print(f"最新      商品 {row.base_item_id} ({row.s3_key})")
    for row in plan.missing:
        print(f"WARN     S3 に該当なし: {row.s3_key} (商品 {row.base_item_id})")


def cmd_plan(_args) -> int:
    s3, bucket, rows, state = setup()
    plan = build_plan(s3, bucket, rows, state)
    print_plan(plan, bucket)
    gh_output("pending", str(len(plan.pending)))
    return 1 if plan.never_synced_missing else 0


def cmd_run(args) -> int:
    s3, bucket, rows, state = setup()
    plan = build_plan(s3, bucket, rows, state)
    print_plan(plan, bucket)
    errors: list[str] = []
    for row in plan.never_synced_missing:
        errors.append(f"S3 に該当ファイルがありません(未反映のまま): {row.s3_key}。対応表のキーを確認してください")

    if plan.pending and args.dry_run:
        print("dry-run: BASE には何も変更しません")
    elif plan.pending:
        debug_dir = Path(env("DEBUG_DIR", "debug"))
        with browser_session(
            headless=env("HEADLESS", "1") != "0", storage_state=env("BASE_STORAGE_STATE") or None
        ) as page:
            client = BaseClient(page, debug_dir)
            try:
                client.ensure_login(env("BASE_EMAIL", required=True), env("BASE_PASSWORD", required=True))
            except LoginError as e:
                print(f"FAIL  {e}")
                gh_summary(f"### BASE 差し替え失敗\n{e}")
                return 1

            def replace(item_id, path, name):
                client.replace_file(item_id, path, name)
                pause(2)  # 連続操作でBASE側に負荷をかけない

            errors += execute(s3, bucket, plan, state, replace)

    gh_summary(
        f"### BASE 差し替え結果\n- 差し替え対象: {len(plan.pending)} / 最新: {len(plan.up_to_date)} / 失敗: {len(errors)}"
        + "".join(f"\n  - {e}" for e in errors)
    )
    return 1 if errors else 0


def cmd_inspect(args) -> int:
    debug_dir = Path(env("DEBUG_DIR", "debug"))
    with browser_session(headless=env("HEADLESS", "1") != "0", storage_state=env("BASE_STORAGE_STATE") or None) as page:
        client = BaseClient(page, debug_dir)
        client.ensure_login(env("BASE_EMAIL", required=True), env("BASE_PASSWORD", required=True))
        client.inspect_item(args.item)
    print(f"スクリーンショット/HTML を {debug_dir}/ に保存しました")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="base_sync")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("plan").set_defaults(func=cmd_plan)
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true", help="S3 の確認のみ。BASE は操作しない")
    r.set_defaults(func=cmd_run)
    i = sub.add_parser("inspect")
    i.add_argument("--item", required=True, help="BASE の商品ID")
    i.set_defaults(func=cmd_inspect)
    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except MappingError as e:
        print(f"対応表エラー: {e}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

"""コマンドライン。

  python -m base_sync plan                  # 差し替え対象を表示(ブラウザ不要)。GitHub Actions 用に pending= を出力
  python -m base_sync run [--dry-run]       # 差し替えを実行
  python -m base_sync keepalive             # セッションを使って管理画面を開き、セッションを更新する
  python -m base_sync inspect --item ID     # 商品編集画面の構造を調べる(初回の調整用)
  python -m base_sync login-local [--upload]  # 手元PCで、メール認証つきログインしてセッションを保存
  python -m base_sync prepare [--spec config/products.csv] [--out products]  # S3のCSVから件数・金額・商品画像を作る
  python -m base_sync images [--spec config/images.csv] [--out images]  # 商品画像(PNG)を生成
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

import boto3

from .base_client import BaseClient, LoginError, browser_session, pause
from .mapping import MappingError, load_mapping
from .s3 import SessionStore, StateStore, parse_s3_uri
from .sync import Plan, build_plan, execute

DEFAULT_STATE_KEY = ".base-sync/state.json"
DEFAULT_SESSION_KEY = ".base-sync/session.json"


def env(name: str, default: str | None = None, required: bool = False) -> str:
    # GitHub Actions は未設定の vars を空文字で渡すため、空文字も「未設定」として既定値を使う
    v = os.environ.get(name) or default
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


def _bucket_key(uri_var: str, key_var: str, default_key: str, bucket: str) -> tuple[str, str]:
    uri = env(uri_var)
    if uri:
        return parse_s3_uri(uri)
    return bucket, env(key_var, default_key)


def session_store(s3) -> SessionStore:
    b, k = _bucket_key("SESSION_S3_URI", "SESSION_KEY", DEFAULT_SESSION_KEY, env("S3_BUCKET", required=True))
    return SessionStore(s3, b, k)


def setup():
    bucket = env("S3_BUCKET", required=True)
    s3 = boto3.client("s3")
    sb, sk = _bucket_key("STATE_S3_URI", "STATE_KEY", DEFAULT_STATE_KEY, bucket)
    state = StateStore(s3, sb, sk)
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


@contextmanager
def base_session(s3):
    """保存済みセッションで BASE にログイン済みの BaseClient を渡し、終了時にセッションを更新保存する。

    通常は S3 のセッションを使う。手元での調査用に、環境変数 BASE_SESSION_FILE でローカルの
    storage_state.json を使うこともできる(その場合 S3 には触れない)。
    """
    local = env("BASE_SESSION_FILE")
    store = None if local else session_store(s3)
    with tempfile.TemporaryDirectory(prefix="base-session-") as tmp:
        state_file = local or str(Path(tmp) / "session.json")
        if local:
            if not Path(local).exists():
                raise LoginError(f"BASE_SESSION_FILE が見つかりません: {local}")
        elif not store.fetch(state_file):
            raise LoginError(
                f"セッションが S3 にありません(s3://{store.bucket}/{store.key})。"
                "手元で `python -m base_sync login-local --upload` を実行してください。"
            )
        with browser_session(headless=env("HEADLESS", "1") != "0", storage_state=state_file) as page:
            client = BaseClient(page, Path(env("DEBUG_DIR", "debug")))
            client.ensure_session()
            try:
                yield client
            finally:
                # 使うたびにセッション(Cookie)を更新して保存し、有効期限を延ばす
                try:
                    data = json.dumps(page.context.storage_state())
                    if local:
                        Path(local).write_text(data, encoding="utf-8")
                    else:
                        store.store(data.encode("utf-8"))
                except Exception as e:
                    print(f"WARN  セッションの更新保存に失敗: {e}")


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
        try:
            with base_session(s3) as client:
                def replace(item_id, path, name):
                    client.replace_file(item_id, path, name)
                    pause(2)  # 連続操作でBASE側に負荷をかけない

                errors += execute(s3, bucket, plan, state, replace)
        except LoginError as e:
            print(f"FAIL  {e}")
            gh_summary(f"### BASE 差し替え失敗\n{e}")
            return 1

    gh_summary(
        f"### BASE 差し替え結果\n- 差し替え対象: {len(plan.pending)} / 最新: {len(plan.up_to_date)} / 失敗: {len(errors)}"
        + "".join(f"\n  - {e}" for e in errors)
    )
    return 1 if errors else 0


def cmd_keepalive(_args) -> int:
    try:
        with base_session(boto3.client("s3")):
            pass
    except LoginError as e:
        print(f"FAIL  {e}")
        gh_summary(f"### BASE セッション切れ\n{e}")
        return 1
    return 0


def cmd_inspect(args) -> int:
    if not (args.item or args.path):
        sys.exit("--item か --path のどちらかを指定してください")
    with base_session(boto3.client("s3")) as client:
        client.inspect_item(args.item or '', args.path or '')
    print(f"スクリーンショット/HTML を {env('DEBUG_DIR', 'debug')}/ に保存しました")
    return 0


def cmd_login_local(args) -> int:
    """手元PC用。ブラウザを表示し、メール認証まで人が行ってセッションを保存する。"""
    out = Path(args.out)
    with browser_session(headless=False) as page:
        client = BaseClient(page, Path(env("DEBUG_DIR", "debug")))
        client.interactive_login(env("BASE_EMAIL"), env("BASE_PASSWORD"))
        data = json.dumps(page.context.storage_state())
    out.write_text(data, encoding="utf-8")
    out.chmod(0o600)
    print(f"セッションを {out} に保存しました(パスワード同等の機密です。リポジトリにコミットしないでください)")
    if args.upload:
        store = session_store(boto3.client("s3"))
        store.store(data.encode("utf-8"))
        print(f"s3://{store.bucket}/{store.key} にアップロードしました")
    else:
        print("S3 の .base-sync/session.json に置いてください(--upload を付けると自動で行います)")
    return 0


def cmd_prepare(args) -> int:
    from .products import ProductError, prepare_all

    bucket = env("S3_BUCKET", required=True)
    try:
        prepare_all(boto3.client("s3"), bucket, args.spec, Path(args.out))
    except (ProductError, MappingError) as e:
        print(f"エラー: {e}")
        return 2
    return 0


def cmd_images(args) -> int:
    from .images import ImageSpecError, load_specs, render_all

    try:
        specs = load_specs(args.spec)
    except ImageSpecError as e:
        print(f"画像定義エラー: {e}")
        return 2
    render_all(specs, Path(args.out))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="base_sync")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("plan").set_defaults(func=cmd_plan)
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true", help="S3 の確認のみ。BASE は操作しない")
    r.set_defaults(func=cmd_run)
    sub.add_parser("keepalive").set_defaults(func=cmd_keepalive)
    i = sub.add_parser("inspect")
    i.add_argument("--item", help="BASE の商品ID(商品編集ページを調べる)")
    i.add_argument("--path", help="管理画面のパス(例: /items/add。新規商品登録ページを調べる)")
    i.set_defaults(func=cmd_inspect)
    l = sub.add_parser("login-local")
    l.add_argument("--out", default="storage_state.json")
    l.add_argument("--upload", action="store_true", help="S3 にもアップロードする(S3_BUCKET と AWS 認証情報が必要)")
    l.set_defaults(func=cmd_login_local)
    pr = sub.add_parser("prepare", help="S3 の CSV から件数・金額・商品画像・商品情報を作る")
    pr.add_argument("--spec", default="config/products.csv")
    pr.add_argument("--out", default="products")
    pr.set_defaults(func=cmd_prepare)
    im = sub.add_parser("images", help="商品画像(1280x1280 PNG)を生成")
    im.add_argument("--spec", default="config/images.csv")
    im.add_argument("--out", default="images")
    im.set_defaults(func=cmd_images)
    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except MappingError as e:
        print(f"対応表エラー: {e}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

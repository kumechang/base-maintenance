"""コマンドライン。

  python -m base_sync plan                  # 差し替え対象を表示(ブラウザ不要)。GitHub Actions 用に pending= を出力
  python -m base_sync run [--dry-run]       # 差し替えを実行
  python -m base_sync keepalive             # セッションを使って管理画面を開き、セッションを更新する
  python -m base_sync inspect --item ID     # 商品編集画面の構造を調べる(初回の調整用)
  python -m base_sync login-local [--upload] [--code-file F]  # 手元PCで、メール認証つきログインしてセッションを保存(ID/パスワードはキーチェーンから自動入力。F があればコードも自動入力)
  python -m base_sync keychain-set          # BASE のID/パスワードを macOS キーチェーンに登録(手元PCで1回)
  python -m base_sync login-auto            # メール認証まで自動でログインし直して、セッションを S3 に保存(Gmail API 使用)
  python -m base_sync gmail-auth            # 手元で1回だけ: Gmail の読み取りを許可して、リフレッシュトークンを表示
  python -m base_sync prepare [--spec config/products.csv] [--out products]  # S3のCSVから件数・金額・商品画像を作る
  python -m base_sync register [--dry-run] [--publish]  # 商品を BASE に新規登録(既定は非公開)
  python -m base_sync sample [--rows 5]     # CSV の個人情報を伏せた見本を表示(元の値は出力しない)
  python -m base_sync images [--spec config/images.csv] [--out images]  # 商品画像(PNG)を生成
  python -m base_sync region-refresh [--dry-run] [--auto]  # 地方別の商品を、複数モールの最新データで差し替え
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

import boto3

from . import keychain
from .base_client import BaseClient, ExistingItemError, LoginError, SessionExpired, auto_login_configured, browser_session, pause
from .mapping import MappingError, MappingRow, load_mapping
from .s3 import SessionStore, StateStore, download, find_latest, parse_s3_uri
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
        missing = False
        if local:
            if not Path(local).exists():
                raise LoginError(f"BASE_SESSION_FILE が見つかりません: {local}")
        elif not store.fetch(state_file):
            if not auto_login_configured():  # ブラウザを開く前に案内する
                raise LoginError(
                    f"セッションが S3 にありません(s3://{store.bucket}/{store.key})。"
                    "手元で `python -m base_sync login-local --upload` を実行してください。"
                )
            missing = True
        with browser_session(headless=env("HEADLESS", "1") != "0", storage_state=state_file) as page:
            client = BaseClient(page, Path(env("DEBUG_DIR", "debug")))
            if missing:
                print("セッションが S3 にないため、自動でログインします")
                client.login_with_mail()
            try:
                client.ensure_session()
            except SessionExpired:
                if not client.can_auto_login():
                    raise
                print("セッションが切れていたため、自動でログインし直します")
                client.login_with_mail()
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


def update_item_and_verify(client, item_id: str, i: dict, publish: bool | None, image_path: Path | None = None) -> None:
    """登録済みの商品を最新の内容(商品名・金額・説明文・カテゴリ・公開設定・メイン画像)に更新し、保存されたことを確認する。ファイルには触れない。"""
    client.update_item(item_id, description=i["description"], category=i["category"],
                       title=i["title"], price=i["price"], publish=publish, image_path=image_path)
    client.verify_item(item_id, title=i["title"], price=i["price"], upload_name=i["upload_name"],
                       description=i["description"], category=i["category"], public=publish)


def load_sync_products() -> dict:
    """差し替え時に商品名・金額・説明文も更新する商品(config/products.csv)を、S3 キー → 定義 で返す。ファイルが無ければ空。"""
    from .products import load_products

    path = env("PRODUCTS_SPEC", "config/products.csv")
    if not Path(path).exists():
        return {}
    return {p.s3_key: p for p in load_products(path)}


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
        from .products import build_info, publish_sample
        from .s3 import download

        products = load_sync_products()
        auto_publish = env("SYNC_PUBLISH", "1") != "0"  # 自動更新した商品は公開状態にする
        sample_bucket, sample_region = sample_config()
        with tempfile.TemporaryDirectory(prefix="base-info-") as work:
            # 商品名・金額・説明文・商品画像・サンプルを、新しい CSV から先に作る。画像の描画はブラウザを使うため、
            # BASE にログインしたブラウザを開く前に済ませる(Playwright の同期APIは入れ子にできない)。
            # サンプルの公開は BASE を触る前に済ませ、公開URLから取得できなければその商品は差し替えない(リンク切れの防止)。
            infos: dict[str, dict] = {}
            ready = []
            for row, obj in plan.pending:
                spec = products.get(row.s3_key)
                if spec:
                    try:
                        src = Path(work) / row.base_item_id / "source.csv"
                        src.parent.mkdir(parents=True, exist_ok=True)
                        download(s3, bucket, obj, str(src))
                        info = build_info(spec, src, obj, Path(work) / "out" / row.base_item_id, sample_bucket, sample_region)
                        publish_sample(s3, sample_bucket, info["sample_name"], Path(info["sample_path"]), info["sample_url"])
                        infos[row.base_item_id] = info
                    except Exception as e:
                        errors.append(f"商品 {row.base_item_id}: 商品情報の準備に失敗: {e}")
                        print(f"FAIL  商品 {row.base_item_id}: 商品情報の準備に失敗: {e}")
                        continue
                ready.append((row, obj))
            plan.pending = ready

            try:
                with base_session(s3) as client:
                    def replace(item_id, path, name):
                        client.replace_file(item_id, path, name)
                        info = infos.get(item_id)
                        if info:
                            update_item_and_verify(client, item_id, info, True if auto_publish else None,
                                                   image_path=Path(info["image_path"]))
                            print(f"OK    商品名・金額・説明文・商品画像を更新しました(商品 {item_id}: {info['title']} / "
                                  f"¥{info['price']:,}{' / 公開' if auto_publish else ''})")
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
        client.inspect_item(args.item or '', args.path or '', args.click or [])
    print(f"スクリーンショット/HTML を {env('DEBUG_DIR', 'debug')}/ に保存しました")
    return 0


def cmd_login_local(args) -> int:
    """手元PC用。ブラウザを表示し、メール認証まで人が行ってセッションを保存する。"""
    out = Path(args.out)
    with browser_session(headless=False) as page:
        client = BaseClient(page, Path(env("DEBUG_DIR", "debug")))
        email, password = env("BASE_EMAIL"), env("BASE_PASSWORD")
        if not (email and password):
            email, password = keychain.get_credentials()
        if args.code_file:
            from .mail import FileCodeReader
            if not (email and password):
                print("エラー: --code-file にはログイン情報が必要です(`keychain-set` で登録するか、BASE_EMAIL / BASE_PASSWORD を設定)")
                return 2
            reader = FileCodeReader(args.code_file)
            reader.clear()
            client.mail = reader
            print(f"ログイン情報を自動入力し、認証コードは {args.code_file} に書かれたものを自動入力します(待機中)")
            try:
                client.login_with_mail(email, password)
                client.ensure_session()
            except LoginError as e:
                print(f"FAIL  {e}")
                return 1
        else:
            if email:
                print("キーチェーンのログイン情報を自動入力します(メール認証だけ手作業です)")
            client.interactive_login(email, password)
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


def cmd_keychain_set(args) -> int:
    """BASE のメールアドレスとパスワードを macOS キーチェーンに登録する(パスワードは端末で直接入力)。"""
    email = (args.email or input("BASE のメールアドレス > ")).strip()
    if not email:
        print("メールアドレスが空です")
        return 2
    rc = keychain.set_credentials(email)
    if rc == 0:
        print("キーチェーンに登録しました。以後 `login-local` が自動入力します")
    return rc


def cmd_login_auto(args) -> int:
    """メール認証まで自動でログインし、保存するセッションを作り直して S3 に置く(手元での login-local の代わり)。"""
    s3 = boto3.client("s3")
    with browser_session(headless=True) as page:
        client = BaseClient(page, Path(env("DEBUG_DIR", "debug")))
        if not client.can_auto_login():
            print("エラー: BASE_EMAIL / BASE_PASSWORD / GMAIL_CLIENT_ID / GMAIL_CLIENT_SECRET / GMAIL_REFRESH_TOKEN の"
                  "シークレットがそろっていません")
            return 2
        try:
            client.login_with_mail()
            client.ensure_session()
        except LoginError as e:
            print(f"FAIL  {e}")
            return 1
        data = json.dumps(page.context.storage_state())
    if args.no_upload:
        print("OK    ログインできました(--no-upload のため S3 には保存していません)")
        return 0
    store = session_store(s3)
    store.store(data.encode("utf-8"))
    print(f"OK    ログインし直して、セッションを s3://{store.bucket}/{store.key} に保存しました")
    return 0


def cmd_gmail_auth(_args) -> int:
    """手元PCで1回だけ実行する。Gmail の「読み取り」を許可して、リフレッシュトークン(GitHub のシークレットに登録する値)を表示する。"""
    from .mail import MailError, authorize_locally
    cid, sec = env("GMAIL_CLIENT_ID"), env("GMAIL_CLIENT_SECRET")
    if not (cid and sec):
        print("エラー: 環境変数 GMAIL_CLIENT_ID と GMAIL_CLIENT_SECRET を設定してから実行してください")
        return 2
    try:
        token = authorize_locally(cid, sec)
    except MailError as e:
        print(f"エラー: {e}")
        return 1
    print("\nGMAIL_REFRESH_TOKEN に登録する値(他人に見せないでください):\n" + token)
    return 0


def sample_config() -> tuple[str, str]:
    """サンプルデータの公開用バケットとリージョン(既存商品のサンプルと同じ listshop-sample / ap-northeast-1)。"""
    return env("SAMPLE_BUCKET", "listshop-sample"), env("SAMPLE_REGION", "ap-northeast-1")


def cmd_prepare(args) -> int:
    from .products import ProductError, prepare_all

    bucket = env("S3_BUCKET", required=True)
    try:
        prepare_all(boto3.client("s3"), bucket, args.spec, Path(args.out), *sample_config())
    except (ProductError, MappingError) as e:
        print(f"エラー: {e}")
        return 2
    return 0


def cmd_register(args) -> int:
    """config/products.csv の商品を BASE に新規登録する(既定は非公開。登録済みの商品はスキップ)。"""
    from .products import ProductError, prepare_all

    s3, bucket, _rows, state = setup()
    try:
        infos = prepare_all(s3, bucket, args.spec, Path(args.out), *sample_config())
    except (ProductError, MappingError) as e:
        print(f"エラー: {e}")
        return 2
    todo = []
    only = (getattr(args, "only", "") or "").strip()
    if only:
        infos = [i for i in infos if i["slug"] == only]
        if not infos:
            print(f"エラー: slug {only!r} の商品が {args.spec} にありません")
            return 2
    for info in infos:
        done = state.registered.get(info["slug"])
        if done and getattr(args, "update", False):
            # 登録済みの商品: 説明文・カテゴリだけを最新の内容に更新する
            info["registered_item_id"] = str(done["base_item_id"])
            todo.append(info)
        elif done:
            print(f"SKIP  {info['slug']}: 登録済み(BASE 商品ID {done['base_item_id']})。説明文を更新するには --update")
        else:
            todo.append(info)
    if not todo:
        return 0
    if args.dry_run:
        for i in todo:
            if i.get("registered_item_id"):
                print(f"DRY   更新予定(商品名・金額・説明文・カテゴリ・商品画像{'・公開設定' if args.publish else ''}。ファイルは変更しない): "
                      f"商品ID {i['registered_item_id']}")
            print(f"DRY   登録予定: {i['title']} / ¥{i['price']:,} / 在庫 {i['stock']} / "
                  f"{'公開' if args.publish else '非公開'} / カテゴリ {i['category'] or 'なし'} / ファイル {i['upload_name']}")
            print(f"DRY   説明文に載せる項目({len(i['columns'])}列): {', '.join(i['columns'])}")
            if i["empty_columns"]:
                print(f"DRY   全行が空欄のため載せない列: {', '.join(i['empty_columns'])}")
            print(f"DRY   サンプルデータ: 上から{i['sample_rows']}件 → {i['sample_url']}")
        # 読み取りのみ: BASE に同名の商品が既にあるか確認する(あれば実行時は新規登録せず、その商品を登録済みとして記録する)
        try:
            with base_session(s3) as client:
                for i in todo:
                    ids = client.find_items_by_title(i["title"])
                    print(f"DRY   BASE 上の同名商品: {', '.join(ids) if ids else 'なし'}")
        except LoginError as e:
            print(f"WARN  BASE への接続を確認できませんでした: {e}")
        print("dry-run: BASE には何も登録しません")
        return 0

    # サンプルデータを公開用バケットに置き、公開URLから取得できることを確認してから BASE を触る(リンク切れの防止)
    from .products import publish_sample

    sample_bucket, _ = sample_config()
    for i in todo:
        try:
            publish_sample(s3, sample_bucket, i["sample_name"], Path(i["sample_path"]), i["sample_url"])
            print(f"OK    サンプルデータを公開しました(上から{i['sample_rows']}件): {i['sample_url']}")
        except Exception as e:
            print(f"FAIL  サンプルデータの公開に失敗: {e}")
            return 1

    errors: list[str] = []
    try:
        with base_session(s3) as client:
            for i in todo:
                try:
                    existing = client.find_items_by_title(i["title"])
                    if len(existing) > 1:
                        raise ExistingItemError(existing)
                    if i.get("registered_item_id") and existing and existing[0] != i["registered_item_id"]:
                        raise RuntimeError(f"記録済みの商品ID {i['registered_item_id']} と同名商品 {existing[0]} が一致しません")
                    if i.get("registered_item_id") and not existing:
                        existing = [i["registered_item_id"]]
                    if existing:
                        # 前回の実行で商品は作られたが、記録前に止まった場合など。新規登録せず、その商品を採用する
                        item_id = existing[0]
                        print(f"ADOPT 同名の商品が既にあるため新規登録せず、商品ID {item_id} を登録済みとして扱います")
                        # 商品名・金額・説明文・カテゴリを最新の内容に更新する(--publish のときは公開にする。ファイルは変更しない)
                        pub = True if args.publish else None
                        img = Path(i["image_path"]) if i.get("registered_item_id") else None  # --update のときだけメイン画像も入れ替える
                        client.update_item(item_id, description=i["description"], category=i["category"],
                                           title=i["title"], price=i["price"], publish=pub, image_path=img)
                        print(f"OK    商品名・金額・説明文・カテゴリ{'・商品画像' if img else ''}を更新しました(商品ID {item_id}{'・公開' if pub else ''})")
                    else:
                        item_id = client.create_digital_item(
                            title=i["title"], description=i["description"], price=i["price"], stock=i["stock"],
                            image_path=Path(i["image_path"]), file_path=Path(i["csv_path"]), upload_name=i["upload_name"],
                            publish=args.publish, category=i["category"],
                        )
                        print(f"OK    登録しました: {i['title']} → BASE 商品ID {item_id}({'公開' if args.publish else '非公開'})")
                    # 内容を確認してから記録する(違っていたら記録せずエラーにして、人が管理画面で確認する)
                    client.verify_item(item_id, title=i["title"], price=i["price"], upload_name=i["upload_name"],
                                       description=i["description"], category=i["category"],
                                       public=True if args.publish else None)
                    state.mark_registered(i["slug"], item_id, s3_key=i["s3_key"], s3_etag=i["s3_etag"])
                    print(f"OK    登録内容を確認し、記録しました(商品ID {item_id})")
                    print(f"      自動差し替え(sync)に加える場合は config/mapping.csv に追記: {i['s3_key']},{item_id},{i['upload_name']}")
                except Exception as e:
                    errors.append(f"{i['slug']}: {e}")
                    print(f"FAIL  {i['slug']}: {e}")
    except LoginError as e:
        print(f"FAIL  {e}")
        return 1
    return 1 if errors else 0


def cmd_ls(args) -> int:
    """S3 のキー一覧(キー・サイズ・更新日時だけ。中身は読まない)。商品の定義(config/products.csv)を書くときの確認用。"""
    s3 = boto3.client("s3")
    bucket = env("S3_BUCKET", required=True)
    n = 0
    prefix = "" if args.prefix in ("/", "*") else args.prefix  # / か * でバケット全体
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for o in page.get("Contents", []):
            if o["Key"].endswith("/"):
                continue
            n += 1
            if n <= args.limit:
                print(f"{o['Key']}  {o['Size']:,} bytes  {o['LastModified']:%Y-%m-%d %H:%M} UTC")
    print(f"{n} 件" + (f"(先頭 {args.limit} 件を表示)" if n > args.limit else ""))
    return 0


def cmd_items(args) -> int:
    """BASE の商品一覧を読む(読み取りのみ)。--category を指定すると、そのカテゴリの商品だけ詳細(説明文・価格・公開状態)を出す。"""
    with base_session(boto3.client("s3")) as client:
        if args.category.startswith("ids:"):  # 商品IDを指定して、その商品だけ読む(一覧ページを巡らないので速い)
            items = [{"id": x.strip()} for x in args.category[4:].split(",") if x.strip()]
            args.category = ""
            args.detail = True
        else:
            items = client.list_items()
        print(f"商品一覧: {len(items)} 件")
        shown = 0
        for it in items:
            info = client.read_item(it["id"])
            cats = info["categories"]
            if args.category and not any(args.category in c for c in cats):
                if not args.all:
                    continue
            shown += 1
            print(f"=== 商品ID {info['id']} / {'公開' if info['public'] else '非公開'} / ¥{info['price']} / 在庫 {info['stock']} / "
                  f"画像 {info['images']} 枚 / カテゴリ: {', '.join(cats) or 'なし'}")
            print(f"商品名: {info['title']}")
            print(f"ファイル欄: {info['file_area']}")
            if args.detail or args.category:
                print("--- 説明文 ---")
                print(info["description"])
                print("--- ここまで ---")
            pause(1)
        print(f"表示: {shown} 件")
    return 0


def cmd_analyze(args) -> int:
    """S3 の大きな CSV の構造を調べる(列名・行数・入力率・カテゴリ等の内訳のみ。個人情報の列と値の種類が多い列の中身は出さない)。"""
    from .sample import analyze_csv

    s3 = boto3.client("s3")
    bucket = env("S3_BUCKET", required=True)
    obj = find_latest(s3, bucket, MappingRow(args.key, "0", PurePosixPath(args.key).name))
    if obj is None:
        print(f"エラー: S3 に見つかりません: {args.key}")
        return 2
    with tempfile.TemporaryDirectory(prefix="base-analyze-") as tmp:
        local = Path(tmp) / "data.csv"
        download(s3, bucket, obj, str(local))
        print(f"s3://{bucket}/{obj.key} ({obj.size:,} bytes, {obj.last_modified:%Y-%m-%d %H:%M} UTC)")
        for line in analyze_csv(local, focus=(args.column or "").split(","), unique=(args.unique or "").split(",")):
            print(line)
    return 0


def cmd_yahoo_stats(args) -> int:
    """Yahoo の CSV を config/yahoo_groups.csv のグループ(= BASE の商品)に分けたときの、行数と店舗数を数える(読み取りのみ)。"""
    from .products import approx_count, compute_price
    from .yahoo import detail_stats, group_stats, load_groups

    groups = load_groups(args.groups)
    s3 = boto3.client("s3")
    bucket = env("S3_BUCKET", required=True)
    obj = find_latest(s3, bucket, MappingRow(args.key, "0", PurePosixPath(args.key).name))
    if obj is None:
        print(f"エラー: S3 に見つかりません: {args.key}")
        return 2
    with tempfile.TemporaryDirectory(prefix="base-yahoo-") as tmp:
        local = Path(tmp) / "data.csv"
        download(s3, bucket, obj, str(local))
        st = group_stats(local, groups)
        detail = detail_stats(local, [x.strip() for x in args.detail.split(",") if x.strip()]) if args.detail else {}
    print(f"s3://{bucket}/{obj.key} / 全 {st['total']:,} 行 / グループ {len(set(groups.values()))} / 第1階層 {len(groups)} 種")
    for g in sorted(st["rows"], key=lambda k: -st["rows"][k]):
        n = approx_count(st["stores"][g])
        print(f"  {g}: 行数 {st['rows'][g]:,} / 店舗数 {st['stores'][g]:,} / 約{n:,}件 → ¥{compute_price(n):,}")
    for name, seconds in detail.items():
        print(f"[{name}] の第2階層(行数 / 店舗数):")
        for sec, (rows, urls) in sorted(seconds.items(), key=lambda kv: -kv[1][0]):
            print(f"    {sec}: {rows:,} / {len(urls):,}")
    um = st["unmapped"]
    print(f"どのグループにも入らない行: {sum(um.values()):,} 行 / {len(um)} 種" + (": " + " / ".join(f"{k}={v:,}" for k, v in sorted(um.items(), key=lambda kv: -kv[1])[:40]) if um else ""))
    return 0


def cmd_yahoo_refresh(args) -> int:
    """Yahoo!ショッピングのカテゴリー別の商品(config/yahoo_products.csv)のデータ・商品画像・件数・価格・説明文を、最新の Yahoo の CSV で差し替える。

    価格は件数×0.7円(100円単位で切り捨て)。price に数字を書いた商品(全件データ)はその金額のまま。
    base_item_id が空欄の商品は新規に登録する(公開状態。登録後は状態ファイルに商品IDを記録する)。
    件数・データ取得日・サブカテゴリー一覧は新しいデータから作り、それ以外の説明文(サンプルのリンク等)は既存のまま残す。
    """
    import dataclasses

    from .images import ImageSpec, render_all
    from .products import ProductError, acquired_date, approx_count, compute_price, make_sample_csv, publish_sample, read_header, sample_url
    from .yahoo import (CATEGORY_NAME, FULL_GROUP, build_description, build_title, load_groups, load_yahoo_products,
                        make_zip, new_description, new_title, split_groups)

    s3, bucket, _rows, state = setup()
    try:
        groups = load_groups(args.groups)
        targets = load_yahoo_products(args.products)
    except ProductError as e:
        print(f"エラー: {e}")
        return 2
    if FULL_GROUP in groups.values():
        print(f"エラー: {FULL_GROUP!r} は全件データ用の予約名です。config/yahoo_groups.csv のグループ名に使えません")
        return 2
    # 新規登録する商品は、登録済みなら記録してある商品IDで更新する
    resolved = []
    for t in targets:
        if not t.base_item_id:
            done = state.registered.get(f"yahoo:{t.group}")
            if done:
                t = dataclasses.replace(t, base_item_id=str(done["base_item_id"]))
        resolved.append(t)
    targets = resolved
    if args.item:
        targets = [t for t in targets if args.item in (t.base_item_id, t.group)]
        if not targets:
            print(f"エラー: {args.item} は {args.products} にありません(商品ID またはグループ名)")
            return 2
    obj = find_latest(s3, bucket, MappingRow(args.key, "0", PurePosixPath(args.key).name))
    if obj is None:
        print(f"エラー: S3 に見つかりません: {args.key}")
        return 2
    todo = [t for t in targets if args.force or not t.base_item_id or not state.is_current(t.base_item_id, obj)]
    if args.zip_to_s3:  # BASE は触らず、ZIP を作って S3 に置くだけ(中身の確認用)
        todo = [t for t in targets if not t.image_only]
    if args.check:  # 定期実行の最初の確認: S3 の更新有無だけを見て(ダウンロードも BASE も触らない)、重い準備が要るかを GitHub Actions に伝える
        print(f"差し替えが必要な可能性のある商品: {len(todo)} 件(S3 {obj.key} / {obj.last_modified:%Y-%m-%d %H:%M} UTC)")
        gh_output("pending", "1" if todo else "0")
        return 0
    for t in targets:
        if t not in todo and not args.zip_to_s3:
            print(f"SKIP  {t.group}(商品 {t.base_item_id}): 反映済み")
    if not todo:
        return 0
    acquired = acquired_date(obj.last_modified)
    date_dot, date8 = acquired.strftime("%Y.%m.%d"), acquired.strftime("%Y%m%d")
    errors: list[str] = []
    out_dir = Path(args.out)
    sample_bucket, sample_region = sample_config()
    with tempfile.TemporaryDirectory(prefix="base-yahoo-") as work:
        src = Path(work) / "yahoo.csv"
        download(s3, bucket, obj, str(src))
        try:
            parts = split_groups(src, groups, Path(work) / "csv")
            if any(t.is_full and not t.image_only for t in todo):
                # 全件データ: 全グループをまとめて、1店舗 = 1行にする(複数のグループに出る店舗は1行。カテゴリーは「 | 」でつなぐ)
                full = split_groups(src, {n: FULL_GROUP for n in groups}, Path(work) / "csv_full").get(FULL_GROUP)
                if full:
                    parts[FULL_GROUP] = dict(full)
                    # 全件データの「対象カテゴリー」は、商品(グループ)の名前を店舗数の多い順に並べたもの
                    parts[FULL_GROUP]["subcategories"] = sorted((g for g in parts if g != FULL_GROUP), key=lambda g: -parts[g]["stores"])
        except ProductError as e:
            print(f"エラー: {e}")
            return 2
        src.unlink()  # 大きな元ファイルは不要になったので消す
        # 各商品に載せるデータの中身の指紋(+価格の規則)。S3 のファイルが作り直されただけで中身が同じなら、BASE は触らない
        import hashlib

        fps: dict[str, str] = {}
        for t in todo:
            part = parts.get(t.group)
            if part and not t.image_only:
                h = hashlib.sha256()
                with open(part["path"], "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
                h.update(f"|{t.price}|{t.rate}".encode())
                fps[t.key] = h.hexdigest()
        if args.auto and not args.force and not args.zip_to_s3:
            unchanged = [t for t in todo if t.base_item_id and fps.get(t.key) and state.fingerprint(t.base_item_id) == fps[t.key]]
            for t in unchanged:
                state.mark_done(t.base_item_id, obj, fingerprint=fps[t.key])
                print(f"SKIP  {t.group}(商品 {t.base_item_id}): S3 のファイルは更新されましたが、データの中身は前回と同じです")
            todo = [t for t in todo if t not in unchanged]
            if not todo:
                return 0
        if args.zip_to_s3:
            from .yahoo import make_zip

            prefix = args.zip_to_s3.strip("/")
            for t in todo:
                part = parts.get(t.group)
                if not part:
                    print(f"FAIL  {t.group}: データに該当する店舗がありません")
                    errors.append(t.group)
                    continue
                name = f"{t.file_stem}_{date8}.zip"
                zp = Path(work) / name
                make_zip(part["path"], zp, f"{t.file_stem}_{date8}.csv")
                key = f"{prefix}/{name}"
                s3.put_object(Bucket=bucket, Key=key, Body=zp.read_bytes(), ContentType="application/zip")  # 公開設定にはしない
                print(f"OK    {t.group}: s3://{bucket}/{key}(店舗 {part['stores']:,} / {zp.stat().st_size:,} bytes / 中身は {t.file_stem}_{date8}.csv 1つ)")
            return 1 if errors else 0
        if any(t.is_full and t.image_only for t in todo):  # 画像だけ差し替える全件データ: 画像の「対象カテゴリー」用に商品名の一覧だけ作る
            parts[FULL_GROUP] = {"stores": 0, "subcategories": sorted((g for g in parts if g != FULL_GROUP), key=lambda g: -parts[g]["stores"])}
        plans = []
        specs = []
        for t in todo:
            part = parts.get(t.group)
            if not part:
                errors.append(f"{t.group}: データに該当する店舗がありません")
                print(f"FAIL  {t.group}: データに該当する店舗がありません")
                continue
            if t.image_only:
                upload_name, file_path, n = "", None, t.count
            else:
                # CSV(1店舗1行)を ZIP に1つ入れてアップロードする。ファイル名は取得日つきで、差し替えが画面で確認できるようにする
                upload_name = f"{t.file_stem}_{date8}.zip"
                file_path = Path(work) / "zip" / upload_name
                file_path.parent.mkdir(exist_ok=True)
                make_zip(part["path"], file_path, f"{t.file_stem}_{date8}.csv")
                n = approx_count(part["stores"])
            price = t.price if t.price is not None else n * t.rate[0] // t.rate[1] // t.rate[2] * t.rate[2]
            if price < 100:
                errors.append(f"{t.group}: 価格が¥{price} になります(約{n:,}件)。件数が少なすぎないか確認してください")
                print(f"FAIL  {t.group}: 価格が¥{price} になります(約{n:,}件)。件数が少なすぎないか確認してください")
                continue
            label = "全カテゴリ 全件" if t.is_full else f"{t.group} カテゴリ"
            specs.append(ImageSpec(f"{t.key}.png", "", label, "", f"約{n:,}件", price, "CSV", "modern",
                                   CATEGORY_NAME, "" if t.image_only else date_dot, t.theme, tuple(part["subcategories"])))
            plans.append((t, part, file_path, upload_name, n, price))
        # 商品画像は BASE のブラウザを開く前に作る(Playwright の同期APIは入れ子にできない)
        render_all(specs, out_dir / "images")
        print(f"データ取得日 {date_dot} / S3 {obj.key}({obj.size:,} bytes) / 対象 {len(plans)} 商品")

        # 新規登録する商品: サンプル(上から5件)を作る。公開用バケットへ置くのは実行時だけ(dry-run では何も書き込まない)
        news = {}
        for t, part, file_path, upload_name, n, price in plans:
            if t.base_item_id:
                continue
            sample_name = f"sample_{t.slug}.csv"
            sample_path = Path(work) / sample_name
            rows = make_sample_csv(part["path"], sample_path, 5)
            link = sample_url(sample_bucket, sample_region, sample_name)
            cols = [("サブカテゴリー" if c == "カテゴリー" else c) for c in read_header(part["path"])]
            news[t.group] = dict(
                title=build_title(t.group, n),
                desc=build_description(t.group, n, date_dot, cols, part["subcategories"], link),
                sample_name=sample_name, sample_path=sample_path, sample_rows=rows, sample_link=link)
        if news and not args.dry_run:
            for g, info in news.items():
                try:
                    publish_sample(s3, sample_bucket, info["sample_name"], info["sample_path"], info["sample_link"])
                    print(f"OK    サンプルデータを公開しました(上から{info['sample_rows']}件): {info['sample_link']}")
                except Exception as e:
                    print(f"FAIL  サンプルデータの公開に失敗: {e}")
                    return 1
        try:
            with base_session(s3) as client:
                for t, part, file_path, upload_name, n, price in plans:
                    try:
                        image = out_dir / "images" / f"{t.key}.png"
                        if t.image_only:
                            cur = client.read_item(t.base_item_id)
                            if "Yahoo" not in cur["title"] or str(cur["price"]).replace(",", "") != str(price):
                                raise ProductError(f"商品 {t.base_item_id} の現在の価格 ¥{cur['price']} が設定(¥{price:,})と違います。画像の金額と食い違うため止めます: {cur['title']!r}")
                            print(f"{'DRY  ' if args.dry_run else 'PLAN '} {t.group}(商品 {t.base_item_id}): 商品画像だけ差し替え(データ・商品名・説明文・価格は変更なし)/ 約{n:,}件 / ¥{price:,} / "
                                  f"対象カテゴリー {len(part['subcategories'])} 種")
                            if args.dry_run:
                                continue
                            client.update_item(t.base_item_id, description=cur["description"], title=cur["title"], image_path=image)
                            state.mark_done(t.base_item_id, obj)
                            print(f"OK    {t.group}(商品 {t.base_item_id}): 商品画像を差し替えました")
                            pause(2)
                            continue
                        size = f"ファイル {upload_name}({file_path.stat().st_size:,} bytes)"
                        if not t.base_item_id:
                            info = news[t.group]
                            existing = client.find_items_by_title(info["title"])
                            if existing:
                                raise ProductError(f"同名の商品が既に BASE にあります(商品ID {', '.join(existing)})。config/yahoo_products.csv に base_item_id を書いてください")
                            print(f"{'DRY  ' if args.dry_run else 'NEW  '} {t.group}: 新規登録 / 店舗 {part['stores']:,} → 約{n:,}件 / "
                                  f"サブカテゴリー {len(part['subcategories'])} 種 / {size} / ¥{price:,} / 公開 / カテゴリ {CATEGORY_NAME}")
                            print(f"        商品名: {info['title']}")
                            if args.dry_run:
                                print("        説明文:")
                                for ln in info["desc"].splitlines():
                                    print(f"          {ln}")
                                continue
                            item_id = client.create_digital_item(
                                title=info["title"], description=info["desc"], price=price, stock=99,
                                image_path=image, file_path=file_path, upload_name=upload_name, publish=True, category=CATEGORY_NAME)
                            client.verify_item(item_id, title=info["title"], price=price, upload_name=upload_name,
                                               description=info["desc"], category=CATEGORY_NAME, public=True)
                            state.mark_registered(f"yahoo:{t.group}", item_id, s3_key=obj.key, s3_etag=obj.etag)
                            state.mark_done(item_id, obj, fingerprint=fps.get(t.key, ""))
                            print(f"OK    {t.group}: 新規登録しました(商品ID {item_id}。config/yahoo_products.csv の base_item_id に書いておくと分かりやすい)")
                            pause(2)
                            continue
                        cur = client.read_item(t.base_item_id)
                        if "Yahoo" not in cur["title"] or not any("Yahoo" in c for c in cur["categories"]):
                            raise ProductError(f"商品 {t.base_item_id} は Yahoo!ショッピングの商品ではないようです: {cur['title']!r}")
                        title = new_title(cur["title"], n)
                        desc = new_description(cur["description"], n, date_dot, part["subcategories"])
                        old_price = str(cur["price"]).replace(",", "")
                        print(f"{'DRY  ' if args.dry_run else 'PLAN '} {t.group}(商品 {t.base_item_id}): 店舗 {part['stores']:,} → 約{n:,}件 / "
                              f"サブカテゴリー {len(part['subcategories'])} 種 / {size} / ¥{old_price} → ¥{price:,}")
                        print(f"        商品名: {cur['title']} → {title}")
                        if args.dry_run:
                            continue
                        client.replace_file(t.base_item_id, file_path, upload_name)
                        client.update_item(t.base_item_id, description=desc, title=title, price=price, image_path=image)
                        client.verify_item(t.base_item_id, title=title, price=price, upload_name=upload_name, description=desc)
                        state.mark_done(t.base_item_id, obj, fingerprint=fps.get(t.key, ""))
                        print(f"OK    {t.group}(商品 {t.base_item_id}): データ・商品画像・商品名・価格・説明文を差し替えました")
                        pause(2)
                    except LoginError:  # ログインの問題は全商品に共通なので、1商品目で止める(外側で処理)
                        raise
                    except Exception as e:  # 1商品の失敗で他の商品を止めない
                        errors.append(f"{t.group}: {e}")
                        print(f"FAIL  {t.group}(商品 {t.base_item_id or '新規'}): {e}")
        except LoginError as e:
            print(f"FAIL  {e}")
            return 1
    if args.dry_run:
        print("dry-run: BASE には何も変更しません")
    return 1 if errors else 0


def cmd_segment_stats(args) -> int:
    """新しい括り(複数モール出店企業・人気ストア・自社サイトあり・地方×ジャンル)の件数を数える(読み取りのみ。店舗の情報は出さない)。"""
    from .products import ProductError
    from .regions import load_sources
    from .segments import read_mall, read_yahoo_full, stats_lines
    from .yahoo import load_groups

    s3 = boto3.client("s3")
    bucket = env("S3_BUCKET", required=True)
    try:
        sources = load_sources(args.sources)
        groups = load_groups(args.groups)
    except ProductError as e:
        print(f"エラー: {e}")
        return 2
    yahoo_label = next((x.label for x in sources if "yahoo" in x.s3_key.lower()), "")
    if not yahoo_label:
        print("エラー: region_sources.csv に Yahoo の取得元がありません")
        return 2
    keys = [(x.label, x.s3_key) for x in sources] + [("__full__", args.full_key)]
    malls, full = {}, {}
    with tempfile.TemporaryDirectory(prefix="base-segments-") as tmp:
        for i, (label, key) in enumerate(keys):
            obj = find_latest(s3, bucket, MappingRow(key, "0", PurePosixPath(key).name))
            if obj is None:
                print(f"エラー: S3 に見つかりません: {key}")
                return 2
            local = Path(tmp) / f"f{i}.csv"
            download(s3, bucket, obj, str(local))
            print(f"s3://{bucket}/{obj.key}({obj.size:,} bytes, {obj.last_modified:%Y-%m-%d %H:%M} UTC)")
            try:
                if label == "__full__":
                    full = read_yahoo_full(local)
                else:
                    malls[label] = read_mall(label, local, groups if label == yahoo_label else None)
            except ProductError as e:
                print(f"エラー: {e}")
                return 2
            local.unlink()
    for line in stats_lines(malls, yahoo_label, full, groups):
        print(line)
    return 0


def cmd_segment_refresh(args) -> int:
    """新しい括りの商品(複数モール出店企業・人気ストア・自社サイトあり・地方×ジャンル)を、最新のデータから作って登録/差し替える。

    config/segments.csv の定義に従う。BASE にまだ無い商品は新規登録(公開・在庫99・サンプル上から5件)し、商品IDを状態ファイルに記録する。
    登録済みの商品は、データ(ZIP)・商品画像・商品名・価格・説明文を差し替える。価格は既定で 件数×0.7円(100円単位で切り捨て)。
    """
    import hashlib

    from .base_client import ExistingItemError
    from .images import ImageSpec, render_all
    from .products import ProductError, acquired_date, approx_count, make_sample_csv, publish_sample, sample_url
    from .regions import load_sources, price_rule, title_count
    from .s3 import S3Object
    from .segments import (REGION_SLUGS, SegmentSpec, attach_yahoo_full, build_multimall, build_ownsite, build_popular,
                           build_region_genre, file_stem, genre_slug, load_segment_specs, product_description, product_title,
                           read_mall, read_yahoo_full, region_genre_counts, title_prefix, write_segment_csv)
    from .yahoo import load_groups, make_zip

    s3, bucket, _rows, state = setup()
    try:
        specs = load_segment_specs(args.segments)
        sources = load_sources(args.sources)
        groups = load_groups(args.groups)
    except ProductError as e:
        print(f"エラー: {e}")
        return 2
    yahoo_label = next((x.label for x in sources if "yahoo" in x.s3_key.lower()), "")
    if not yahoo_label:
        print("エラー: region_sources.csv に Yahoo の取得元がありません")
        return 2
    objs = []
    for key in [x.s3_key for x in sources] + [args.full_key]:
        obj = find_latest(s3, bucket, MappingRow(key, "0", PurePosixPath(key).name))
        if obj is None:
            print(f"エラー: S3 に見つかりません: {key}")
            return 2
        objs.append(obj)
    sig = S3Object("segments", hashlib.sha256("|".join(f"{o.key}:{o.etag}" for o in objs).encode()).hexdigest()[:32],
                   sum(o.size for o in objs), max(o.last_modified for o in objs))

    def item_id_of(slug: str, spec: SegmentSpec | None = None) -> str:
        rec = state.registered.get(f"segment:{slug}")
        return str(rec["base_item_id"]) if rec else (spec.base_item_id if spec else "")

    registered_slugs = [k.split(":", 1)[1] for k in state.registered if k.startswith("segment:")]
    if args.check:  # 定期実行の最初の確認: S3 の更新有無と、未登録の商品の有無だけを見る(ダウンロードも BASE も触らない)
        pending = any(not item_id_of(sp.slug, sp) for sp in specs if sp.kind != "region_genre") \
            or (any(sp.kind == "region_genre" for sp in specs) and not any(x.startswith("rg_") for x in registered_slugs)) \
            or any(args.force or not state.is_current(item_id_of(x), sig) for x in registered_slugs)
        print(f"差し替え/登録が必要な可能性: {'あり' if pending else 'なし'}(S3 のファイル {len(objs)} 件)")
        gh_output("pending", "1" if pending else "0")
        return 0

    dates = [(src.label, acquired_date(o.last_modified).strftime("%Y.%m.%d")) for src, o in zip(sources, objs)]
    yahoo_date = next(d for lb, d in dates if lb == yahoo_label)
    errors: list[str] = []
    out_dir = Path(args.out)
    sample_bucket, sample_region = sample_config()
    with tempfile.TemporaryDirectory(prefix="base-segments-") as work:
        malls: dict = {}
        full: dict = {}
        for i, (label, o) in enumerate(zip([x.label for x in sources] + ["__full__"], objs)):
            local = Path(work) / f"f{i}.csv"
            download(s3, bucket, o, str(local))
            try:
                if label == "__full__":
                    full = read_yahoo_full(local)
                else:
                    malls[label] = read_mall(label, local, groups if label == yahoo_label else None)
            except ProductError as e:
                print(f"エラー: {e}")
                return 2
            local.unlink()  # 大きな元ファイルは不要になったので消す
        yahoo = malls[yahoo_label]
        joined = attach_yahoo_full(yahoo, full)
        print(f"Yahoo 店舗 {len(yahoo):,}(詳細版につながった店舗 {joined:,}) / " + " / ".join(f"{k} {len(v):,}" for k, v in malls.items() if k != yahoo_label))

        # 作る商品の一覧: (識別子, 種類, 定義, データ, 地方, ジャンル)
        plans = []
        for sp in specs:
            if sp.kind == "multimall":
                plans.append((sp, sp.slug, build_multimall(malls), "", ""))
            elif sp.kind == "popular":
                plans.append((sp, sp.slug, build_popular(yahoo, int(sp.params.get("min_count", "300")), float(sp.params.get("min_avg", "4.0"))), "", ""))
            elif sp.kind == "ownsite":
                plans.append((sp, sp.slug, build_ownsite(yahoo), "", ""))
            else:
                min_stores = int(sp.params.get("min_stores", "2000"))
                counts = region_genre_counts(yahoo)
                for (region, genre), c in sorted(counts.items(), key=lambda kv: (list(REGION_SLUGS).index(kv[0][0]), -kv[1])):
                    slug = genre_slug(region, genre)
                    if c >= min_stores or item_id_of(slug):  # 基準以上の組み合わせ、または登録済みの商品(基準を割っても更新は続ける)
                        plans.append((sp, slug, build_region_genre(yahoo, region, genre), region, genre))
        if args.item:
            plans = [pl for pl in plans if args.item in (pl[1], item_id_of(pl[1], pl[0]))]
            if not plans:
                print(f"エラー: {args.item} に当てはまる商品がありません(識別子 または 商品ID)")
                return 2
        csv_dir = Path(work) / "csv"
        zip_dir = Path(work) / "zip"
        csv_dir.mkdir(); zip_dir.mkdir()
        runs = []
        new_count = 0
        for sp, slug, data, region, genre in plans:
            item_id = item_id_of(slug, sp)
            if data.n == 0:
                errors.append(f"{slug}: 該当する店舗がありません")
                print(f"FAIL  {slug}: 該当する店舗がありません")
                continue
            path = csv_dir / f"{slug}.csv"
            write_segment_csv(path, data)
            h = hashlib.sha256(path.read_bytes())
            h.update(f"|{sp.price}".encode())
            fp = h.hexdigest()
            if item_id and not args.force and state.is_current(item_id, sig):
                print(f"SKIP  {slug}(商品 {item_id}): 反映済み")
                continue
            if item_id and args.auto and not args.force and state.fingerprint(item_id) == fp:
                state.mark_done(item_id, sig, fingerprint=fp)
                print(f"SKIP  {slug}(商品 {item_id}): S3 のファイルは更新されましたが、データの中身は前回と同じです")
                continue
            if not item_id:
                if new_count >= args.max_new:
                    print(f"WAIT  {slug}: 1回の新規登録は {args.max_new} 商品までなので、次回に回します")
                    continue
                new_count += 1
            n = approx_count(data.n)
            fixed, rate = price_rule(sp.price)
            price = fixed if fixed is not None else n * rate[0] // rate[1] // rate[2] * rate[2]
            if price < 100:
                errors.append(f"{slug}: 価格が¥{price} になります(約{n:,}件)")
                print(f"FAIL  {slug}: 価格が¥{price} になります(約{n:,}件)。件数が少なすぎないか確認してください")
                continue
            stem = file_stem(sp.kind, region, genre)
            date_dot = max(d for _, d in dates) if sp.kind == "multimall" else yahoo_date
            date8 = date_dot.replace(".", "")
            upload_name = f"{stem}_{date8}.zip"
            zpath = zip_dir / upload_name
            make_zip(path, zpath, f"{stem}_{date8}.csv")
            sample_name = f"sample_seg_{slug}.csv"
            sample_path = Path(work) / sample_name
            make_sample_csv(path, sample_path, 5)
            link = sample_url(sample_bucket, sample_region, sample_name)
            title = product_title(sp.kind, n, region, genre)
            desc = product_description(sp.kind, n, dates if sp.kind == "multimall" else [(yahoo_label, yahoo_date)], data, link, sp.params,
                                       region, genre, [x.label for x in sources])
            label = {"multimall": ("複数モール", "Yahoo・カラーミー・au PAY 出店企業"), "popular": ("Yahoo!ショッピング", "人気ストア"),
                     "ownsite": ("Yahoo!ショッピング", "自社サイトあり"), "region_genre": ("Yahoo!ショッピング", f"{region} × {genre}")}[sp.kind]
            chips = tuple(data.detail.get("subs", [])) if sp.kind == "region_genre" else ()
            runs.append(dict(sp=sp, slug=slug, item_id=item_id, n=n, price=price, rows=data.n, upload_name=upload_name, zpath=zpath, title=title,
                             desc=desc, sample_name=sample_name, sample_path=sample_path, link=link, fp=fp, region=region, genre=genre,
                             image=ImageSpec(f"{slug}.png", "", label[1], "", f"約{n:,}件", price, "CSV", "modern", label[0], date_dot, sp.theme, chips)))
        if not runs:
            return 1 if errors else 0
        # 商品画像は BASE のブラウザを開く前に作る(Playwright の同期APIは入れ子にできない)
        render_all([r["image"] for r in runs], out_dir / "images")
        print(f"対象 {len(runs)} 商品(新規 {sum(1 for r in runs if not r['item_id'])} / 差し替え {sum(1 for r in runs if r['item_id'])})")
        if not args.dry_run:
            for r in runs:
                try:
                    publish_sample(s3, sample_bucket, r["sample_name"], r["sample_path"], r["link"])
                except Exception as e:
                    print(f"FAIL  サンプルデータの公開に失敗({r['slug']}): {e}")
                    return 1
            print(f"OK    サンプルデータを公開しました({len(runs)} 件。上から5件)")
        shown_desc: set = set()
        try:
            with base_session(s3) as client:
                for r in runs:
                    sp, slug, item_id, price, n = r["sp"], r["slug"], r["item_id"], r["price"], r["n"]
                    try:
                        size = f"ファイル {r['upload_name']}({r['zpath'].stat().st_size:,} bytes)"
                        image = out_dir / "images" / f"{slug}.png"
                        if not item_id:
                            print(f"{'DRY  ' if args.dry_run else 'NEW  '} {slug}: 新規登録 / {r['rows']:,}行 → 約{n:,}件 / {size} / ¥{price:,} / 公開 / カテゴリ {sp.category or 'なし'}")
                            print(f"        商品名: {r['title']}")
                            if args.dry_run:
                                if sp.kind not in shown_desc:
                                    shown_desc.add(sp.kind)
                                    print("        説明文(この種類の最初の1商品だけ表示):")
                                    for ln in r["desc"].splitlines():
                                        print(f"          {ln}")
                                continue
                            item_id = client.create_digital_item(title=r["title"], description=r["desc"], price=price, stock=99, image_path=image,
                                                                 file_path=r["zpath"], upload_name=r["upload_name"], publish=True, category=sp.category)
                            client.verify_item(item_id, title=r["title"], price=price, upload_name=r["upload_name"], description=r["desc"],
                                               category=sp.category, public=True)
                            state.mark_registered(f"segment:{slug}", item_id, s3_key=obj_key_summary(objs), s3_etag=sig.etag)
                            state.mark_done(item_id, sig, fingerprint=r["fp"])
                            print(f"OK    {slug}: 新規登録しました(商品ID {item_id})")
                            pause(2)
                            continue
                        cur = client.read_item(item_id)
                        if not cur["title"].startswith(title_prefix(sp.kind, r["region"], r["genre"])):
                            raise ProductError(f"商品 {item_id} は {slug} の商品ではないようです: {cur['title']!r}")
                        old_n = title_count(cur["title"])
                        if old_n and not args.force and not (old_n * 0.5 <= n <= old_n * 3):
                            raise ProductError(f"件数が今の約{old_n:,}件から約{n:,}件に大きく変わります。取得元のデータが欠けていないか確認し、問題なければ force で実行してください")
                        print(f"{'DRY  ' if args.dry_run else 'PLAN '} {slug}(商品 {item_id}): {r['rows']:,}行 → 約{n:,}件 / {size} / ¥{str(cur['price']).replace(',', '')} → ¥{price:,}")
                        print(f"        商品名: {cur['title']} → {r['title']}")
                        if args.dry_run:
                            continue
                        client.replace_file(item_id, r["zpath"], r["upload_name"])
                        client.update_item(item_id, description=r["desc"], title=r["title"], price=price, image_path=image)
                        client.verify_item(item_id, title=r["title"], price=price, upload_name=r["upload_name"], description=r["desc"])
                        state.mark_done(item_id, sig, fingerprint=r["fp"])
                        print(f"OK    {slug}(商品 {item_id}): データ・商品画像・商品名・価格・説明文を差し替えました")
                        pause(2)
                    except LoginError:  # ログインの問題は全商品に共通なので、1商品目で止める(外側で処理)
                        raise
                    except ExistingItemError as e:
                        errors.append(f"{slug}: 同名の商品が既に BASE にあります")
                        print(f"FAIL  {slug}: 同名の商品が既に BASE にあります({e})。config/segments.csv の base_item_id に書いてください")
                    except Exception as e:  # 1商品の失敗で他の商品を止めない
                        errors.append(f"{slug}: {e}")
                        print(f"FAIL  {slug}(商品 {item_id or '新規'}): {e}")
        except LoginError as e:
            print(f"FAIL  {e}")
            return 1
    if args.dry_run:
        print("dry-run: BASE には何も変更しません")
    return 1 if errors else 0


def obj_key_summary(objs) -> str:
    return ",".join(o.key for o in objs)


def cmd_region_refresh(args) -> int:
    """地方別の商品(config/regions.csv)を、複数モール(config/region_sources.csv)の最新の CSV から作り直して差し替える。

    各モールの CSV を住所の都道府県で地方に分け、1店舗 = 1行の1つの CSV(取得元・都道府県の列つき)にまとめる。
    価格は件数×0.7円(100円単位で切り捨て)が既定。商品名・説明文・商品画像・データ(ZIP)・価格を差し替える。
    """
    import hashlib

    from .images import ImageSpec, render_all
    from .products import ProductError, acquired_date, approx_count, make_sample_csv, publish_sample, sample_url
    from .regions import (REGIONS, build_description, build_regions, load_region_products, load_sources, price_rule,
                          region_title, title_count)
    from .s3 import S3Object
    from .yahoo import make_zip

    s3, bucket, _rows, state = setup()
    try:
        sources = load_sources(args.sources)
        targets = load_region_products(args.products)
    except ProductError as e:
        print(f"エラー: {e}")
        return 2
    if args.item:
        targets = [t for t in targets if args.item in (t.base_item_id, t.region)]
        if not targets:
            print(f"エラー: {args.item} は {args.products} にありません(商品ID または地方名)")
            return 2
    objs = []
    for src in sources:
        obj = find_latest(s3, bucket, MappingRow(src.s3_key, "0", PurePosixPath(src.s3_key).name))
        if obj is None:
            print(f"エラー: S3 に見つかりません: {src.s3_key}({src.label})")
            return 2
        objs.append(obj)
    # 取得元(複数)をまとめて「1つの更新」として扱う。どれか1つでも S3 のファイルが変われば、この値が変わる
    sig = S3Object("regions", hashlib.sha256("|".join(f"{o.key}:{o.etag}" for o in objs).encode()).hexdigest()[:32],
                   sum(o.size for o in objs), max(o.last_modified for o in objs))
    todo = [t for t in targets if args.force or not state.is_current(t.base_item_id, sig)]
    if args.check:  # 定期実行の最初の確認: S3 の更新有無だけを見て(ダウンロードも BASE も触らない)、重い準備が要るかを GitHub Actions に伝える
        print(f"差し替えが必要な可能性のある商品: {len(todo)} 件(取得元 {len(objs)} 件の S3 ファイル)")
        gh_output("pending", "1" if todo else "0")
        return 0
    for t in targets:
        if t not in todo:
            print(f"SKIP  {t.region}地方(商品 {t.base_item_id}): 反映済み")
    if not todo:
        return 0
    dates = [(src.label, acquired_date(o.last_modified).strftime("%Y.%m.%d")) for src, o in zip(sources, objs)]
    errors: list[str] = []
    out_dir = Path(args.out)
    sample_bucket, sample_region = sample_config()
    with tempfile.TemporaryDirectory(prefix="base-region-") as work:
        files = []
        for i, (src, obj) in enumerate(zip(sources, objs)):
            local = Path(work) / f"src{i}.csv"
            download(s3, bucket, obj, str(local))
            files.append((src.label, local))
        try:
            built = build_regions(files, Path(work) / "csv")
        except ProductError as e:
            print(f"エラー: {e}")
            return 2
        for _, local in files:
            local.unlink()  # 大きな元ファイルは不要になったので消す
        unmapped = built.pop("_unmapped")
        total = sum(r["rows"] for r in built.values())
        print(f"取得元 {len(sources)} 件 → 地方別に {total:,} 店舗(" + " / ".join(f"{r} {built[r]['rows']:,}" for r in REGIONS if r in built) + ")")
        if unmapped:
            print("住所から都道府県を判定できず、載せなかった店舗: " + " / ".join(f"{k} {v:,}" for k, v in unmapped.items()))
        fps: dict[str, str] = {}
        for t in todo:
            part = built.get(t.region)
            if part:
                h = hashlib.sha256()
                with open(part["path"], "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
                h.update(f"|{t.price}".encode())
                fps[t.region] = h.hexdigest()
        if args.auto and not args.force:
            unchanged = [t for t in todo if fps.get(t.region) and state.fingerprint(t.base_item_id) == fps[t.region]]
            for t in unchanged:
                state.mark_done(t.base_item_id, sig, fingerprint=fps[t.region])
                print(f"SKIP  {t.region}地方(商品 {t.base_item_id}): S3 のファイルは更新されましたが、データの中身は前回と同じです")
            todo = [t for t in todo if t not in unchanged]
            if not todo:
                return 0
        date8 = max(d for _, d in dates).replace(".", "")
        date_dot = max(d for _, d in dates)
        plans = []
        specs = []
        for t in todo:
            part = built.get(t.region)
            if not part:
                errors.append(f"{t.region}: データに該当する店舗がありません")
                print(f"FAIL  {t.region}地方: データに該当する店舗がありません")
                continue
            n = approx_count(part["rows"])
            fixed, rate = price_rule(t.price)
            price = fixed if fixed is not None else n * rate[0] // rate[1] // rate[2] * rate[2]
            if price < 100:
                errors.append(f"{t.region}: 価格が¥{price} になります(約{n:,}件)")
                print(f"FAIL  {t.region}地方: 価格が¥{price} になります(約{n:,}件)。件数が少なすぎないか確認してください")
                continue
            prefs = [p for p in REGIONS[t.region] if p in part["prefs"]]
            upload_name = f"{t.file_stem}_{date8}.zip"
            file_path = Path(work) / "zip" / upload_name
            file_path.parent.mkdir(exist_ok=True)
            make_zip(part["path"], file_path, f"{t.file_stem}_{date8}.csv")
            sample_name = f"sample_region_{t.slug}.csv"
            sample_path = Path(work) / sample_name
            make_sample_csv(part["path"], sample_path, 5)
            link = sample_url(sample_bucket, sample_region, sample_name)
            title = region_title(t.region, n)
            desc = build_description(t.region, n, dates, [s.label for s in sources], part["columns"], prefs, link)
            specs.append(ImageSpec(f"{t.base_item_id}.png", "", "地域別 法人名簿データ", "", f"約{n:,}件", price, "CSV", "modern",
                                   f"{t.region}地方", date_dot, "ana", tuple(prefs), "対象エリア", "都道府県"))
            plans.append(dict(t=t, part=part, n=n, price=price, file_path=file_path, upload_name=upload_name, title=title, desc=desc,
                              sample_name=sample_name, sample_path=sample_path, link=link))
        # 商品画像は BASE のブラウザを開く前に作る(Playwright の同期APIは入れ子にできない)
        render_all(specs, out_dir / "images")
        print(f"データ取得日 {' / '.join(f'{m} {d}' for m, d in dates)} / 対象 {len(plans)} 商品")
        if not args.dry_run:
            for pl in plans:
                try:
                    publish_sample(s3, sample_bucket, pl["sample_name"], pl["sample_path"], pl["link"])
                    print(f"OK    サンプルデータを公開しました(上から5件): {pl['link']}")
                except Exception as e:
                    print(f"FAIL  サンプルデータの公開に失敗: {e}")
                    return 1
        try:
            with base_session(s3) as client:
                for pl in plans:
                    t, part, n, price = pl["t"], pl["part"], pl["n"], pl["price"]
                    try:
                        cur = client.read_item(t.base_item_id)
                        if not cur["title"].startswith(f"{t.region}地方") or not any("地域別" in c for c in cur["categories"]):
                            raise ProductError(f"商品 {t.base_item_id} は{t.region}地方の商品ではないようです: {cur['title']!r}")
                        old_n = title_count(cur["title"])
                        if old_n and not args.force and not (old_n * 0.5 <= n <= old_n * 3):
                            raise ProductError(f"件数が今の約{old_n:,}件から約{n:,}件に大きく変わります。取得元のデータが欠けていないか確認し、問題なければ force で実行してください")
                        old_price = str(cur["price"]).replace(",", "")
                        mall_counts = " / ".join(f"{m} {c:,}" for m, c in part["malls"].items())
                        print(f"{'DRY  ' if args.dry_run else 'PLAN '} {t.region}地方(商品 {t.base_item_id}): 店舗 {part['rows']:,}({mall_counts}) → 約{n:,}件 / "
                              f"ファイル {pl['upload_name']}({pl['file_path'].stat().st_size:,} bytes) / ¥{old_price} → ¥{price:,}")
                        print(f"        商品名: {cur['title']} → {pl['title']}")
                        if args.dry_run:
                            continue
                        client.replace_file(t.base_item_id, pl["file_path"], pl["upload_name"])
                        client.update_item(t.base_item_id, description=pl["desc"], title=pl["title"], price=price,
                                           image_path=out_dir / "images" / f"{t.base_item_id}.png")
                        client.verify_item(t.base_item_id, title=pl["title"], price=price, upload_name=pl["upload_name"], description=pl["desc"])
                        state.mark_done(t.base_item_id, sig, fingerprint=fps.get(t.region, ""))
                        print(f"OK    {t.region}地方(商品 {t.base_item_id}): データ・商品画像・商品名・価格・説明文を差し替えました")
                        pause(2)
                    except LoginError:  # ログインの問題は全商品に共通なので、1商品目で止める(外側で処理)
                        raise
                    except Exception as e:  # 1商品の失敗で他の商品を止めない
                        errors.append(f"{t.region}: {e}")
                        print(f"FAIL  {t.region}地方(商品 {t.base_item_id}): {e}")
        except LoginError as e:
            print(f"FAIL  {e}")
            return 1
    if args.dry_run:
        print("dry-run: BASE には何も変更しません")
    return 1 if errors else 0


def cmd_sample(args) -> int:
    from .sample import sample_products

    for text in sample_products(boto3.client("s3"), env("S3_BUCKET", required=True), args.spec, args.rows):
        print(text)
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
    i.add_argument("--click", action="append", help="開いたページで、この表示文字のボタン/リンクを順にクリックして遷移先を調べる(複数指定可)")
    i.add_argument("--path", help="管理画面のパス(例: /items/add。新規商品登録ページを調べる)")
    i.set_defaults(func=cmd_inspect)
    l = sub.add_parser("login-local")
    l.add_argument("--out", default="storage_state.json")
    l.add_argument("--upload", action="store_true", help="S3 にもアップロードする(S3_BUCKET と AWS 認証情報が必要)")
    l.add_argument("--code-file", default="", help="認証コードを書いたファイルを待って自動入力する(読んだら消す。Enter 待ちなし)")
    l.set_defaults(func=cmd_login_local)
    k = sub.add_parser("keychain-set", help="BASE のID/パスワードを macOS キーチェーンに登録(login-local が自動入力)")
    k.add_argument("--email", default="", help="省略時は対話で尋ねる")
    k.set_defaults(func=cmd_keychain_set)
    la = sub.add_parser("login-auto", help="メール認証まで自動でログインし直し、セッションを S3 に保存する(Gmail API で認証メールを読む)")
    la.add_argument("--no-upload", action="store_true", help="ログインできるかの確認だけ(S3 には保存しない)")
    la.set_defaults(func=cmd_login_auto)
    sub.add_parser("gmail-auth", help="手元で1回だけ実行: Gmail の読み取りを許可して、リフレッシュトークンを表示する").set_defaults(func=cmd_gmail_auth)
    pr = sub.add_parser("prepare", help="S3 の CSV から件数・金額・商品画像・商品情報を作る")
    pr.add_argument("--spec", default="config/products.csv")
    pr.add_argument("--out", default="products")
    pr.set_defaults(func=cmd_prepare)
    rg = sub.add_parser("register", help="config/products.csv の商品を BASE に新規登録(既定は非公開)")
    rg.add_argument("--spec", default="config/products.csv")
    rg.add_argument("--out", default="products")
    rg.add_argument("--dry-run", action="store_true", help="登録内容の確認のみ。BASE には何も登録しない")
    rg.add_argument("--update", action="store_true", help="登録済みの商品も、説明文・カテゴリを最新の内容に更新する")
    rg.add_argument("--publish", action="store_true", help="公開状態で登録する(既定は非公開)")
    rg.add_argument("--only", default="", help="この slug の商品だけを対象にする(省略時は products.csv の全商品)")
    rg.set_defaults(func=cmd_register)
    it = sub.add_parser("items", help="BASE の商品一覧と詳細を読む(読み取りのみ)")
    it.add_argument("--category", default="", help="このカテゴリ名を含む商品だけ詳細(説明文つき)を表示")
    it.add_argument("--all", action="store_true", help="--category 指定時も他の商品の概要を表示")
    it.add_argument("--detail", action="store_true", help="説明文も表示")
    it.set_defaults(func=cmd_items)

    an = sub.add_parser("analyze", help="S3 の大きな CSV の構造を調べる(列名・行数・入力率・カテゴリ等の内訳)")
    an.add_argument("--key", required=True)
    an.add_argument("--unique", default="", help="種類の数だけを数える列名(カンマ区切り。値は表示しない)")
    an.add_argument("--column", default="", help="詳しく調べる列名(カンマ区切り)。個人情報の列は指定しても出さない")
    an.set_defaults(func=cmd_analyze)

    yr = sub.add_parser("yahoo-refresh", help="Yahoo のカテゴリー別の既存商品のデータ・画像・件数・説明文を差し替える")
    yr.add_argument("--key", default="shops/yahoo/yahoo_latest.csv")
    yr.add_argument("--groups", default="config/yahoo_groups.csv")
    yr.add_argument("--products", default="config/yahoo_products.csv")
    yr.add_argument("--out", default="yahoo_out")
    yr.add_argument("--item", help="この商品IDだけ処理する(最初の試し用)")
    yr.add_argument("--force", action="store_true", help="反映済みでもやり直す")
    yr.add_argument("--dry-run", action="store_true", help="BASE は読み取りのみ。差し替え内容の確認だけ行う")
    yr.add_argument("--auto", action="store_true", help="定期実行用: S3 のファイルが更新されていても、データの中身が前回と同じ商品は BASE を触らない")
    yr.add_argument("--check", action="store_true", help="定期実行の最初の確認: S3 の更新有無だけ見て pending=0/1 を出力(ダウンロードも BASE も触らない)")
    yr.add_argument("--zip-to-s3", default="", metavar="PREFIX", help="BASE は触らず、ZIP を作って S3 のこの場所(非公開)に置くだけ。中身の確認用")
    yr.set_defaults(func=cmd_yahoo_refresh)

    rr = sub.add_parser("region-refresh", help="地方別の商品を、Yahoo・カラーミー・au PAY などをまとめた最新のデータで差し替える")
    rr.add_argument("--sources", default="config/region_sources.csv")
    rr.add_argument("--products", default="config/regions.csv")
    rr.add_argument("--out", default="region_out")
    rr.add_argument("--item", help="この商品ID(または地方名)だけ処理する")
    rr.add_argument("--force", action="store_true", help="反映済みでも、件数が大きく変わっても実行する")
    rr.add_argument("--dry-run", action="store_true", help="BASE は読み取りのみ。差し替え内容の確認だけ行う")
    rr.add_argument("--auto", action="store_true", help="定期実行用: S3 のファイルが更新されていても、データの中身が前回と同じ商品は BASE を触らない")
    rr.add_argument("--check", action="store_true", help="定期実行の最初の確認: S3 の更新有無だけ見て pending=0/1 を出力(ダウンロードも BASE も触らない)")
    rr.set_defaults(func=cmd_region_refresh)

    ys = sub.add_parser("yahoo-stats", help="Yahoo の CSV をグループ(= BASE の商品)に分けたときの行数・店舗数を数える")
    ys.add_argument("--key", default="shops/yahoo/yahoo_latest.csv")
    ys.add_argument("--groups", default="config/yahoo_groups.csv")
    ys.add_argument("--detail", default="", help="第2階層の内訳を見たい第1階層の名前(半角カンマ区切り。例: ドリンク、水、お酒,アルコール用品)")
    ys.set_defaults(func=cmd_yahoo_stats)

    sf = sub.add_parser("segment-refresh", help="新しい括りの商品(複数モール・人気ストア・自社サイト・地方×ジャンル)を作って登録/差し替える")
    sf.add_argument("--segments", default="config/segments.csv")
    sf.add_argument("--sources", default="config/region_sources.csv")
    sf.add_argument("--groups", default="config/yahoo_groups.csv")
    sf.add_argument("--full-key", default="shops/yahoo/yahoo_full_latest.csv")
    sf.add_argument("--out", default="segment_out")
    sf.add_argument("--item", help="この識別子(または商品ID)の商品だけ処理する")
    sf.add_argument("--max-new", type=int, default=40, help="1回の実行で新規登録する商品の上限")
    sf.add_argument("--force", action="store_true", help="反映済みでも、件数が大きく変わっても実行する")
    sf.add_argument("--dry-run", action="store_true", help="BASE は読み取りのみ。登録/差し替え内容の確認だけ行う")
    sf.add_argument("--auto", action="store_true", help="定期実行用: データの中身が前回と同じ商品は BASE を触らない")
    sf.add_argument("--check", action="store_true", help="定期実行の最初の確認: 更新の有無だけ見て pending=0/1 を出力")
    sf.set_defaults(func=cmd_segment_refresh)

    sg = sub.add_parser("segment-stats", help="新しい括り(複数モール・人気ストア・自社サイト・地方×ジャンル)の件数を数える(読み取りのみ)")
    sg.add_argument("--sources", default="config/region_sources.csv")
    sg.add_argument("--groups", default="config/yahoo_groups.csv")
    sg.add_argument("--full-key", default="shops/yahoo/yahoo_full_latest.csv")
    sg.set_defaults(func=cmd_segment_stats)

    ls = sub.add_parser("ls", help="S3 のキー一覧を表示する(中身は読まない)")
    ls.add_argument("--prefix", default="shops/")
    ls.add_argument("--limit", type=int, default=200)
    ls.set_defaults(func=cmd_ls)

    sm = sub.add_parser("sample", help="CSV の個人情報を伏せた見本(形式・列・先頭の行)を表示")
    sm.add_argument("--spec", default="config/products.csv")
    sm.add_argument("--rows", type=int, default=5)
    sm.set_defaults(func=cmd_sample)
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

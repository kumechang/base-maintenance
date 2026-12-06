"""S3 まわり: 最新オブジェクトの探索、ダウンロード、差し替え済み状態(state)の保存。"""
from __future__ import annotations

import fnmatch
import json
from dataclasses import dataclass
from datetime import datetime, timezone

from .mapping import MappingRow


def parse_s3_uri(uri: str) -> tuple[str, str]:
    if not uri.startswith("s3://") or "/" not in uri[5:]:
        raise ValueError(f"s3://bucket/key 形式で指定してください: {uri!r}")
    bucket, key = uri[5:].split("/", 1)
    return bucket, key


@dataclass(frozen=True)
class S3Object:
    key: str
    etag: str
    size: int
    last_modified: datetime


def find_latest(s3, bucket: str, row: MappingRow) -> S3Object | None:
    """対応表の1行に該当する S3 オブジェクトを返す。複数ヒットしたら LastModified が最新。"""
    if not row.is_pattern:
        try:
            h = s3.head_object(Bucket=bucket, Key=row.s3_key)
        except s3.exceptions.ClientError as e:
            if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                return None
            raise
        return S3Object(row.s3_key, h["ETag"].strip('"'), h["ContentLength"], h["LastModified"])

    best: S3Object | None = None
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=row.list_prefix):
        for o in page.get("Contents", []):
            if o["Key"].endswith("/") or not fnmatch.fnmatchcase(o["Key"], row.s3_key):
                continue
            cand = S3Object(o["Key"], o["ETag"].strip('"'), o["Size"], o["LastModified"])
            if best is None or (cand.last_modified, cand.key) > (best.last_modified, best.key):
                best = cand
    return best


def download(s3, bucket: str, obj: S3Object, dest_path: str) -> None:
    """ETag を指定してダウンロードする(一覧取得後に上書きされていたら失敗させ、次回実行で最新を取り直す)。

    boto3 の download_file は IfMatch を受け付けないため、get_object で取得する。
    """
    resp = s3.get_object(Bucket=bucket, Key=obj.key, IfMatch=f'"{obj.etag}"')
    with open(dest_path, "wb") as f:
        for chunk in iter(lambda: resp["Body"].read(1024 * 1024), b""):
            f.write(chunk)


class StateStore:
    """どの S3 オブジェクト(key+etag)を BASE に反映済みかを S3 上の JSON で覚える。

    GitHub Actions のランナーは毎回まっさらなので、状態は S3 に置く。
    1 件反映するごとに保存するため、途中で失敗しても反映済み分は再実行されない。
    """

    def __init__(self, s3, bucket: str, key: str):
        self.s3, self.bucket, self.key = s3, bucket, key
        self.items: dict[str, dict] = {}
        self.registered: dict[str, dict] = {}  # 新規登録済みの商品(slug → BASE の商品ID など)。二重登録の防止用

    def load(self) -> None:
        try:
            body = self.s3.get_object(Bucket=self.bucket, Key=self.key)["Body"].read()
        except self.s3.exceptions.NoSuchKey:
            self.items, self.registered = {}, {}
            return
        data = json.loads(body)
        self.items = data.get("items", {})
        self.registered = data.get("registered", {})

    def mark_registered(self, slug: str, item_id: str, **extra) -> None:
        self.registered[slug] = {
            "base_item_id": item_id,
            "registered_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **extra,
        }
        self.save()

    def is_current(self, item_id: str, obj: S3Object) -> bool:
        rec = self.items.get(item_id)
        return bool(rec) and rec.get("s3_key") == obj.key and rec.get("etag") == obj.etag

    def fingerprint(self, item_id: str) -> str:
        """BASE に反映済みのデータの中身の指紋(無ければ空)。S3 のファイルが作り直されただけで中身が同じなら、BASE を触らないために使う。"""
        return (self.items.get(item_id) or {}).get("fingerprint", "")

    def mark_done(self, item_id: str, obj: S3Object, **extra) -> None:
        self.items[item_id] = {
            "s3_key": obj.key,
            "etag": obj.etag,
            "uploaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **extra,
        }
        self.save()

    def save(self) -> None:
        body = json.dumps({"version": 1, "items": self.items, "registered": self.registered}, ensure_ascii=False, indent=2)
        self.s3.put_object(
            Bucket=self.bucket, Key=self.key, Body=body.encode("utf-8"), ContentType="application/json"
        )


class SessionStore:
    """ログイン済みブラウザのセッション(Playwright storage_state)を S3 に暗号化して保存する。

    中身はログイン状態そのもの(パスワード同等)なので、非公開バケットに置き、権限を絞ること。
    """

    def __init__(self, s3, bucket: str, key: str):
        self.s3, self.bucket, self.key = s3, bucket, key

    def fetch(self, dest_path: str) -> bool:
        try:
            body = self.s3.get_object(Bucket=self.bucket, Key=self.key)["Body"].read()
        except self.s3.exceptions.NoSuchKey:
            return False
        with open(dest_path, "wb") as f:
            f.write(body)
        return True

    def store(self, data: bytes) -> None:
        self.s3.put_object(
            Bucket=self.bucket, Key=self.key, Body=data,
            ContentType="application/json", ServerSideEncryption="AES256",
        )

from datetime import datetime, timezone


class _ClientError(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class FakeS3:
    """boto3 の S3 クライアントのうち、このアプリが使う部分だけの代用品。"""

    class exceptions:
        ClientError = _ClientError
        class NoSuchKey(_ClientError):
            pass

    def __init__(self):
        self.objs = {}  # key -> (bytes, etag, last_modified)

    def put(self, key, data, etag=None, when=None):
        self.objs[key] = (data, etag or f"etag-{len(data)}-{hash(data) & 0xffff}", when or datetime(2026, 12, 1, tzinfo=timezone.utc))

    def head_object(self, Bucket, Key):
        if Key not in self.objs:
            raise _ClientError("404")
        d, e, w = self.objs[Key]
        return {"ETag": f'"{e}"', "ContentLength": len(d), "LastModified": w}

    def get_paginator(self, _):
        outer = self
        class P:
            def paginate(self, Bucket, Prefix):
                yield {"Contents": [
                    {"Key": k, "ETag": f'"{e}"', "Size": len(d), "LastModified": w}
                    for k, (d, e, w) in sorted(outer.objs.items()) if k.startswith(Prefix)
                ]}
        return P()

    # 注: 実物の boto3 には download_file(IfMatch=...) は使えない。使われたらテストで気付けるよう、あえて定義しない。

    def get_object(self, Bucket, Key, IfMatch=None):
        if Key not in self.objs:
            raise self.exceptions.NoSuchKey("NoSuchKey")
        import io
        data, etag, _ = self.objs[Key]
        if IfMatch is not None and IfMatch != f'"{etag}"':
            raise _ClientError("PreconditionFailed")
        return {"Body": io.BytesIO(data)}

    def put_object(self, Bucket, Key, Body, ContentType=None, **kw):
        self.put(Key, Body)

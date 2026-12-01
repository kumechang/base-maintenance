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

    def download_file(self, Bucket, Key, Filename, ExtraArgs=None):
        d, e, _ = self.objs[Key]
        if ExtraArgs and ExtraArgs.get("IfMatch") != f'"{e}"':
            raise _ClientError("PreconditionFailed")
        open(Filename, "wb").write(d)

    def get_object(self, Bucket, Key):
        if Key not in self.objs:
            raise self.exceptions.NoSuchKey("NoSuchKey")
        import io
        return {"Body": io.BytesIO(self.objs[Key][0])}

    def put_object(self, Bucket, Key, Body, ContentType=None, **kw):
        self.put(Key, Body)

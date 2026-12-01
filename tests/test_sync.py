from datetime import datetime, timezone

from base_sync.mapping import parse_mapping
from base_sync.s3 import StateStore
from base_sync.sync import build_plan, execute
from tests.fakes import FakeS3

H = "s3_key,base_item_id,upload_name\n"


def make(rows_csv):
    s3 = FakeS3()
    state = StateStore(s3, "b", ".base-sync/state.json")
    state.load()
    return s3, state, parse_mapping(H + rows_csv)


def test_latest_pattern_match_wins():
    s3, state, rows = make("csv/p-*.csv,1,p.csv\n")
    s3.put("csv/p-1.csv", b"a,b\n", when=datetime(2026, 1, 1, tzinfo=timezone.utc))
    s3.put("csv/p-2.csv", b"c,d\n", when=datetime(2026, 2, 1, tzinfo=timezone.utc))
    s3.put("csv/other.csv", b"x\n")
    plan = build_plan(s3, "b", rows, state)
    assert [o.key for _, o in plan.pending] == ["csv/p-2.csv"]


def test_execute_then_idempotent_and_reupload_on_change():
    s3, state, rows = make("csv/a.csv,1,\n")
    s3.put("csv/a.csv", b"id,name\n1,x\n")
    uploaded = []
    plan = build_plan(s3, "b", rows, state)
    assert execute(s3, "b", plan, state, lambda i, p, n: uploaded.append((i, n, p.read_bytes()))) == []
    assert uploaded == [("1", "a.csv", b"id,name\n1,x\n")]

    # 状態が S3 に保存されているので、別プロセスでも「最新」と判定される
    state2 = StateStore(s3, "b", ".base-sync/state.json"); state2.load()
    assert build_plan(s3, "b", rows, state2).pending == []

    s3.put("csv/a.csv", b"id,name\n1,y\n")  # 上書き
    assert len(build_plan(s3, "b", rows, state2).pending) == 1


def test_failure_does_not_mark_done_and_others_continue():
    s3, state, rows = make("csv/a.csv,1,\ncsv/b.csv,2,\n")
    s3.put("csv/a.csv", b"1\n"); s3.put("csv/b.csv", b"2\n")
    def replace(i, p, n):
        if i == "1":
            raise RuntimeError("boom")
    plan = build_plan(s3, "b", rows, state)
    errs = execute(s3, "b", plan, state, replace)
    assert len(errs) == 1 and "boom" in errs[0]
    assert "1" not in state.items and "2" in state.items


def test_empty_file_is_rejected():
    s3, state, rows = make("csv/a.csv,1,\n")
    s3.put("csv/a.csv", b"")
    errs = execute(s3, "b", build_plan(s3, "b", rows, state), state, lambda *a: None)
    assert errs and "0 バイト" in errs[0] and not state.items


def test_missing_source_flagged_only_if_never_synced():
    s3, state, rows = make("csv/a.csv,1,\n")
    plan = build_plan(s3, "b", rows, state)
    assert plan.never_synced_missing == rows
    state.items["1"] = {"s3_key": "csv/a.csv", "etag": "x"}
    assert build_plan(s3, "b", rows, state).never_synced_missing == []


def test_download_fails_if_object_changed_since_listing(tmp_path):
    import pytest
    from base_sync.s3 import download, find_latest
    s3, state, rows = make("csv/a.csv,1,\n")
    s3.put("csv/a.csv", b"old\n")
    obj = find_latest(s3, "b", rows[0])
    s3.put("csv/a.csv", b"new\n")  # 一覧取得後に上書きされた
    with pytest.raises(Exception, match="PreconditionFailed|Precondition"):
        download(s3, "b", obj, str(tmp_path / "x.csv"))

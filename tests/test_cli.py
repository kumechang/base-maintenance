from base_sync import cli
from tests.fakes import FakeS3


def _setup(monkeypatch, tmp_path, with_object=True):
    s3 = FakeS3()
    if with_object:
        s3.put("csv/a.csv", b"id\n1\n")
    mapping = tmp_path / "mapping.csv"
    mapping.write_text("s3_key,base_item_id,upload_name\ncsv/a.csv,111,a.csv\n", encoding="utf-8")
    out = tmp_path / "gh_output"
    monkeypatch.setattr(cli.boto3, "client", lambda *_: s3)
    monkeypatch.setenv("S3_BUCKET", "b")
    monkeypatch.setenv("MAPPING_SOURCE", str(mapping))
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    return s3, out


def test_plan_outputs_pending(monkeypatch, tmp_path):
    _, out = _setup(monkeypatch, tmp_path)
    assert cli.main(["plan"]) == 0
    assert out.read_text() == "pending=1\n"


def test_dry_run_changes_nothing(monkeypatch, tmp_path):
    s3, _ = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "browser_session", lambda **k: (_ for _ in ()).throw(AssertionError("ブラウザを起動してはいけない")))
    assert cli.main(["run", "--dry-run"]) == 0
    assert ".base-sync/state.json" not in s3.objs


def test_missing_never_synced_fails(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, with_object=False)
    assert cli.main(["plan"]) == 1

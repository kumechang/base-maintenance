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


def _products_env(monkeypatch, tmp_path):
    s3 = FakeS3()
    s3.put("shops/aupay/aupay_latest.csv", ("会社名,住所\n" + "".join(f"x{i},y\n" for i in range(2000))).encode("utf-8"))
    spec = tmp_path / "products.csv"
    spec.write_text("s3_key,source,name,format,slug\nshops/aupay/aupay_latest.csv,au PAY マーケット,法人名簿全件データ,CSV,au\n", encoding="utf-8")
    mapping = tmp_path / "mapping.csv"; mapping.write_text("s3_key,base_item_id,upload_name\n", encoding="utf-8")
    monkeypatch.setattr(cli.boto3, "client", lambda *_: s3)
    monkeypatch.setenv("S3_BUCKET", "b"); monkeypatch.setenv("MAPPING_SOURCE", str(mapping))
    return s3, spec


def test_register_dry_run_registers_nothing(monkeypatch, tmp_path, capsys):
    s3, spec = _products_env(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "browser_session", lambda **k: (_ for _ in ()).throw(AssertionError("ブラウザを起動してはいけない")))
    assert cli.main(["register", "--dry-run", "--spec", str(spec), "--out", str(tmp_path / "out")]) == 0
    out = capsys.readouterr().out
    assert "DRY" in out and "非公開" in out and "¥1,400" in out and "aupay.csv" in out
    assert ".base-sync/state.json" not in s3.objs


def test_register_skips_already_registered(monkeypatch, tmp_path, capsys):
    s3, spec = _products_env(monkeypatch, tmp_path)
    s3.put(".base-sync/state.json", b'{"version":1,"items":{},"registered":{"au":{"base_item_id":"555"}}}')
    monkeypatch.setattr(cli, "browser_session", lambda **k: (_ for _ in ()).throw(AssertionError("二重登録のためブラウザを起動してはいけない")))
    assert cli.main(["register", "--spec", str(spec), "--out", str(tmp_path / "out")]) == 0
    assert "登録済み(BASE 商品ID 555)" in capsys.readouterr().out


def test_state_registered_roundtrip():
    from base_sync.s3 import StateStore
    s3 = FakeS3()
    st = StateStore(s3, "b", ".base-sync/state.json"); st.load()
    st.mark_registered("au", "777", s3_key="k")
    st2 = StateStore(s3, "b", ".base-sync/state.json"); st2.load()
    assert st2.registered["au"]["base_item_id"] == "777"


def test_register_update_dry_run_plans_update_of_registered(monkeypatch, tmp_path, capsys):
    from contextlib import contextmanager

    s3, spec = _products_env(monkeypatch, tmp_path)
    s3.put(".base-sync/state.json", b'{"version":1,"items":{},"registered":{"au":{"base_item_id":"555"}}}')

    class FakeClient:
        def find_items_by_title(self, title):
            return ["555"]

    @contextmanager
    def fake_session(s3_):
        yield FakeClient()

    monkeypatch.setattr(cli, "base_session", fake_session)
    assert cli.main(["register", "--update", "--dry-run", "--spec", str(spec), "--out", str(tmp_path / "out")]) == 0
    out = capsys.readouterr().out
    assert "更新予定(説明文・カテゴリのみ): 商品ID 555" in out
    assert "SKIP" not in out and "BASE 上の同名商品: 555" in out
    assert s3.objs[".base-sync/state.json"]  # 状態は変わらない

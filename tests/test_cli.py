from pathlib import Path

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
    assert "ファイルは変更しない): 商品ID 555" in out and "更新予定(商品名・金額・説明文・カテゴリ" in out
    assert "SKIP" not in out and "BASE 上の同名商品: 555" in out
    assert s3.objs[".base-sync/state.json"]  # 状態は変わらない


def test_run_sync_refreshes_product_info_and_publishes(monkeypatch, tmp_path, capsys):
    """差し替え時に、products.csv に載っている商品は商品名・金額・説明文・サンプルも更新し、公開にする。"""
    from contextlib import contextmanager

    s3, spec = _products_env(monkeypatch, tmp_path)
    mapping = tmp_path / "mapping2.csv"
    mapping.write_text("s3_key,base_item_id,upload_name\nshops/aupay/aupay_latest.csv,555,aupay.csv\n", encoding="utf-8")
    monkeypatch.setenv("MAPPING_SOURCE", str(mapping))
    monkeypatch.setenv("PRODUCTS_SPEC", str(spec))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh"))
    calls = []

    class FakeClient:
        def replace_file(self, item_id, path, name):
            calls.append(("replace", item_id, name))

        def update_item(self, item_id, **kw):
            calls.append(("update", item_id, kw["title"], kw["price"], kw["publish"], "データ取得日" in kw["description"]))

        def verify_item(self, item_id, **kw):
            calls.append(("verify", item_id, kw["public"]))

    @contextmanager
    def fake_session(s3_):
        yield FakeClient()

    published = []
    monkeypatch.setattr(cli, "base_session", fake_session)
    monkeypatch.setattr(cli, "pause", lambda *_: None)
    def fake_publish(s3_, b, name, path, url):
        assert Path(path).exists() and Path(path).read_bytes()  # 一時フォルダが消える前に公開していること
        published.append((b, name, url))

    monkeypatch.setattr("base_sync.products.publish_sample", fake_publish)
    assert cli.main(["run"]) == 0
    assert [c[0] for c in calls] == ["replace", "update", "verify"]
    assert calls[1] == ("update", "555", "au PAY マーケット法人名簿全件データ(CSVデータ/約2,000件)", 1400, True, True)
    assert calls[2] == ("verify", "555", True)
    assert published and published[0][1] == "sample_aupay.csv"
    assert ".base-sync/state.json" in s3.objs  # 反映済みとして記録される


def test_run_sync_without_product_spec_only_replaces_file(monkeypatch, tmp_path):
    from contextlib import contextmanager

    s3, _out = _setup(monkeypatch, tmp_path)
    monkeypatch.setenv("PRODUCTS_SPEC", str(tmp_path / "none.csv"))  # 商品定義なし
    calls = []

    class FakeClient:
        def replace_file(self, item_id, path, name):
            calls.append(("replace", item_id))

        def update_item(self, *a, **k):
            raise AssertionError("商品定義のない商品は説明文を触らない")

    @contextmanager
    def fake_session(s3_):
        yield FakeClient()

    monkeypatch.setattr(cli, "base_session", fake_session)
    monkeypatch.setattr(cli, "pause", lambda *_: None)
    assert cli.main(["run"]) == 0 and calls == [("replace", "111")]

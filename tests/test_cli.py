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


def _yahoo_env(monkeypatch, tmp_path, full_row="全件,888,全件データ,crimson,rate:0.45/100,,,"):
    from contextlib import contextmanager

    s3 = FakeS3()
    rows = ["URL,会社名（商号）,郵便番号,住所,代表者,ストア名,ストア名（フリガナ）,運営責任者,お問い合わせ電話番号,お問い合わせメールアドレス,カテゴリー"]
    for i in range(300):
        cat = "メンズファッション/その他" if i % 2 else "腕時計、アクセサリー/腕時計"
        rows.append(f"https://s/{i},会社{i},〒1,住所,代表,店{i},テン,責任,03-0000-{i:04d},a{i}@x.jp,{cat}")
        if i % 3 == 0:
            rows.append(f"https://s/{i},会社{i},〒1,住所,代表,店{i},テン,責任,03-0000-{i:04d},a{i}@x.jp,レディースファッション/服")
    for i in range(1000, 1900):  # 嗜好品: 第2階層で割り当てる「お酒」と、第1階層の「アルコール用品」。水は食品
        cat = ["ドリンク、水、お酒/お酒/日本酒", "アルコール用品/グラス", "ドリンク、水、お酒/水/ミネラルウォーター"][i % 3]
        rows.append(f"https://s/{i},会社{i},〒1,住所,代表,店{i},テン,責任,03-0000-{i:04d},a{i}@x.jp,{cat}")
    s3.put("shops/yahoo/yahoo_latest.csv", ("﻿" + "\r\n".join(rows) + "\r\n").encode("utf-8"))
    groups = tmp_path / "g.csv"
    groups.write_text("name,group\nメンズファッション,ファッション\n腕時計、アクセサリー,ファッション\nレディースファッション,ファッション\n"
                      "ドリンク、水、お酒,食品\nドリンク、水、お酒/お酒,嗜好品\nアルコール用品,嗜好品\n", encoding="utf-8")
    prods = tmp_path / "p.csv"
    prods.write_text("group,base_item_id,file_stem,theme,price,slug,mode,count\nファッション,999,ファッション,crimson,auto,,,\n"
                     "嗜好品,,嗜好品,crimson,auto,shikohin,,\n" + full_row + "\n", encoding="utf-8")
    mapping = tmp_path / "m.csv"; mapping.write_text("s3_key,base_item_id,upload_name\n", encoding="utf-8")
    monkeypatch.setattr(cli.boto3, "client", lambda *_: s3)
    monkeypatch.setenv("S3_BUCKET", "b"); monkeypatch.setenv("MAPPING_SOURCE", str(mapping))
    calls = []
    published = []
    monkeypatch.setattr("base_sync.products.publish_sample", lambda s3_, bucket_, name, path, url: published.append((name, Path(path).read_text(encoding="utf-8-sig"), url)))

    class FakeClient:
        price = "5000"

        def read_item(self, item_id):
            if item_id == "888":
                return {"id": item_id, "title": "Yahoo!ショッピング法人名簿全件データ(CSVデータ/約69000件)", "price": "25000",
                        "categories": ["Yahoo!ショッピング"],
                        "description": "Yahoo!ショッピングのすべての出品企業のリストです。約69000件のデータが入っているCSVファイルです。\n\n\n■サンプルデータ\nhttps://x/sample_all.csv\n\n\n■商品送付方法\n商品購入後"}
            return {"id": item_id, "title": "Yahoo!ショッピング　ファッションカテゴリ法人名簿データ(CSVデータ/約5600件)", "price": self.price,
                    "categories": ["Yahoo!ショッピング"],
                    "description": "Yahoo!ショッピング「ファッション」カテゴリに出品している企業のリストです。約5600件のデータが入っているCSVファイルです。\n\n\n"
                                   "■サンプルデータ\nhttps://x/sample.csv\n\n\n■データに含まれるサブカテゴリー\nメンズファッション\n\n■商品送付方法\n商品購入後"}

        def find_items_by_title(self, title):
            return []

        def create_digital_item(self, **kw):
            import zipfile
            assert zipfile.is_zipfile(kw["file_path"]) and kw["upload_name"].endswith(".zip") and Path(kw["image_path"]).exists() and kw["publish"] is True
            calls.append(("create", kw["title"], kw["price"], kw["stock"], kw["category"], kw["description"], kw["upload_name"]))
            return "777"

        def replace_file(self, item_id, path, name):
            import zipfile
            assert zipfile.is_zipfile(path) and name.endswith(".zip")
            z = zipfile.ZipFile(path)
            assert len(z.namelist()) == 1 and z.namelist()[0].endswith(".csv") and z.read(z.namelist()[0]).startswith(b"\xef\xbb\xbf")
            calls.append(("replace", item_id, name, Path(path).stat().st_size))

        def update_item(self, item_id, **kw):
            assert Path(kw["image_path"]).exists()
            calls.append(("update", item_id, kw["title"], kw["description"], kw.get("price")))

        def verify_item(self, item_id, **kw):
            calls.append(("verify", item_id, kw["upload_name"], kw["price"]))

    @contextmanager
    def fake_session(s3_):
        yield FakeClient()

    monkeypatch.setattr(cli, "base_session", fake_session)
    monkeypatch.setattr(cli, "pause", lambda *_: None)
    argv = ["yahoo-refresh", "--groups", str(groups), "--products", str(prods), "--out", str(tmp_path / "out")]
    return s3, calls, argv, FakeClient, published


def test_yahoo_refresh_dry_run_changes_nothing(monkeypatch, tmp_path, capsys):
    s3, calls, argv, _, published = _yahoo_env(monkeypatch, tmp_path)
    assert cli.main(argv + ["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert calls == [] and published == [] and ".base-sync/state.json" not in s3.objs
    assert "約300件" in out and "ファッション_20" in out and "¥5000 → ¥200" in out  # 300件 → 210円 → 200円
    assert "新規登録" in out and "嗜好品" in out and "sample_shikohin.csv" in out  # 新商品は説明文まで出す
    assert "全件(商品 888)" in out and "約1,200件" in out and "¥25000 → ¥500" in out  # 1200店舗 × 0.45 = 540円 → 100円単位で500円
    assert (tmp_path / "out" / "images" / "999.png").exists() and (tmp_path / "out" / "images" / "new_shikohin.png").exists()
    assert "会社1" not in out and "03-0000" not in out  # 店舗の情報はログに出さない


def test_yahoo_refresh_replaces_data_image_title_price_and_description_then_skips(monkeypatch, tmp_path, capsys):
    s3, calls, argv, _, published = _yahoo_env(monkeypatch, tmp_path)
    assert cli.main(argv) == 0
    upd = {c[1]: c for c in calls if c[0] == "update"}
    assert [c[0] for c in calls if c[1] == "999"] == ["replace", "update", "verify"]
    rep = [c for c in calls if c[0] == "replace" and c[1] == "999"][0]
    assert rep[2].startswith("ファッション_") and rep[2].endswith(".zip")
    assert "約300件" in upd["999"][2] and "約300件のデータ" in upd["999"][3] and "データ取得日" in upd["999"][3]
    assert "https://x/sample.csv" in upd["999"][3] and "メンズファッション、腕時計、アクセサリー" in upd["999"][3].replace("レディースファッション、", "")
    assert upd["999"][4] == 200  # 300件 × 0.7 = 210円 → 100円単位で切り捨て
    assert ".base-sync/state.json" in s3.objs


def test_yahoo_refresh_full_data_replaces_file_with_unique_stores_and_rate_price(monkeypatch, tmp_path):
    import zipfile

    s3, calls, argv, _, _ = _yahoo_env(monkeypatch, tmp_path)
    assert cli.main(argv) == 0
    rep = [c for c in calls if c[0] == "replace" and c[1] == "888"][0]
    assert rep[2].startswith("全件データ_") and rep[2].endswith(".zip")
    upd = [c for c in calls if c[0] == "update" and c[1] == "888"][0]
    assert "約1200件" in upd[2] and "約1200件のデータ" in upd[3] and upd[4] == 500  # ファッション300店+嗜好品600店+食品(水)300店。1店舗は1行
    assert [c for c in calls if c[0] == "verify" and c[1] == "888"][0][3] == 500


def test_yahoo_refresh_image_only_row_changes_only_the_image(monkeypatch, tmp_path):
    s3, calls, argv, _, _ = _yahoo_env(monkeypatch, tmp_path, full_row="全件,888,全件データ,crimson,25000,,image,69000")
    assert cli.main(argv) == 0
    assert not [c for c in calls if c[1] == "888" and c[0] in ("replace", "verify", "create")]
    upd = [c for c in calls if c[0] == "update" and c[1] == "888"][0]
    assert upd[2] == "Yahoo!ショッピング法人名簿全件データ(CSVデータ/約69000件)" and "約69000件" in upd[3] and upd[4] is None
    assert (tmp_path / "out" / "images" / "888.png").exists()


def test_yahoo_refresh_creates_new_product_and_remembers_it(monkeypatch, tmp_path, capsys):
    s3, calls, argv, _, published = _yahoo_env(monkeypatch, tmp_path)
    assert cli.main(argv) == 0
    new = [c for c in calls if c[0] == "create"][0]
    assert new[1].startswith("Yahoo!ショッピング　嗜好品カテゴリ法人名簿データ(CSVデータ/約") and new[2] == 400 and new[3] == 99  # 600店舗 → 約600件 × 0.7 = 420円 → 400円
    assert new[4] == "Yahoo!ショッピング" and "https://listshop-sample.s3.ap-northeast-1.amazonaws.com/sample_shikohin.csv" in new[5]
    assert "日本酒" not in new[5] and "お酒、アルコール用品" in new[5].replace("アルコール用品、お酒", "お酒、アルコール用品")
    assert len(published) == 1 and published[0][0] == "sample_shikohin.csv" and len(published[0][1].splitlines()) == 6  # ヘッダー+5件
    import json
    state = json.loads(s3.objs[".base-sync/state.json"][0].decode("utf-8"))
    assert state["registered"]["yahoo:嗜好品"]["base_item_id"] == "777"
    # 2回目: 登録済みの商品IDで扱われ、新規登録はしない(反映済みなのでスキップ)
    calls.clear()
    assert cli.main(argv) == 0 and calls == [] and "反映済み" in capsys.readouterr().out
    # 強制再実行: 商品ID 777 を更新する(新規登録しない)
    assert cli.main(argv + ["--force", "--item", "嗜好品"]) == 0
    assert not [c for c in calls if c[0] == "create"] and [c[0] for c in calls if c[1] == "777"] == ["replace", "update", "verify"]


def test_yahoo_refresh_zip_to_s3_uploads_only_zip_and_touches_nothing_else(monkeypatch, tmp_path, capsys):
    import io
    import zipfile

    s3, calls, argv, _, published = _yahoo_env(monkeypatch, tmp_path)
    assert cli.main(argv + ["--zip-to-s3", "exports/yahoo/", "--item", "999"]) == 0
    keys = [k for k in s3.objs if k.startswith("exports/yahoo/")]
    assert len(keys) == 1 and keys[0].startswith("exports/yahoo/ファッション_") and keys[0].endswith(".zip")
    z = zipfile.ZipFile(io.BytesIO(s3.objs[keys[0]][0]))
    names = z.namelist()
    assert len(names) == 1 and names[0].endswith(".csv")
    assert len(z.read(names[0]).decode("utf-8-sig").splitlines()) == 301  # ヘッダー + 300店舗(1店舗1行)
    out = capsys.readouterr().out
    assert calls == [] and published == [] and ".base-sync/state.json" not in s3.objs  # BASE も状態ファイルも触らない
    assert "会社1" not in out and "03-0000" not in out


def test_yahoo_refresh_check_reports_pending_without_touching_anything(monkeypatch, tmp_path):
    s3, calls, argv, _, published = _yahoo_env(monkeypatch, tmp_path)
    out = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert cli.main(argv + ["--check"]) == 0
    assert "pending=1" in out.read_text() and calls == [] and published == [] and ".base-sync/state.json" not in s3.objs
    assert not (tmp_path / "out" / "images").exists()  # ダウンロードも画像作成もしない
    assert cli.main(argv) == 0  # 実際に反映すると、次の確認では pending=0
    out.write_text("")
    assert cli.main(argv + ["--check"]) == 0 and "pending=0" in out.read_text()


def test_yahoo_refresh_auto_skips_unchanged_content_and_updates_changed_content(monkeypatch, tmp_path, capsys):
    s3, calls, argv, _, _ = _yahoo_env(monkeypatch, tmp_path)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh_output"))
    assert cli.main(argv) == 0  # 最初の反映(指紋を記録)
    key = "shops/yahoo/yahoo_latest.csv"
    data = s3.objs[key][0]
    # S3 のファイルが作り直された(etag が変わった)だけで中身は同じ → BASE を触らない
    calls.clear()
    s3.put(key, data, etag="rewritten")
    assert cli.main(argv + ["--auto"]) == 0
    assert calls == [] and "データの中身は前回と同じ" in capsys.readouterr().out
    out = tmp_path / "gh_output2"; monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert cli.main(argv + ["--check"]) == 0 and "pending=0" in out.read_text()  # etag が記録され、次の確認では更新なし
    # 中身が変わった(ファッションに1店舗増えた) → そのファッションだけ差し替える
    row = "https://s/new,新店,〒1,住所,代表,新,テン,責任,03-0000-9999,n@x.jp,メンズファッション/その他\r\n"
    s3.put(key, data + row.encode("utf-8"), etag="changed")
    assert cli.main(argv + ["--auto"]) == 0
    replaced = [c for c in calls if c[0] == "replace"]
    assert [c[1] for c in replaced] == ["999", "888"]  # ファッションと全件(全件にも1店舗増えた)。嗜好品・食品などは変わらない


def test_items_with_ids_reads_only_those_items_with_description(monkeypatch, capsys):
    from contextlib import contextmanager

    read = []

    class FakeClient:
        def list_items(self):
            raise AssertionError("ids 指定のときは一覧ページを巡らない")

        def read_item(self, item_id):
            read.append(item_id)
            return {"id": item_id, "public": True, "price": "1000", "stock": "9", "images": 1, "categories": ["地域別"],
                    "title": f"商品{item_id}", "file_area": "f.csv", "description": f"説明{item_id}"}

    @contextmanager
    def fake_session(s3_):
        yield FakeClient()

    monkeypatch.setattr(cli, "base_session", fake_session)
    monkeypatch.setattr(cli, "pause", lambda *_: None)
    monkeypatch.setattr(cli.boto3, "client", lambda *_: None)
    assert cli.main(["items", "--category", "ids:11, 22"]) == 0
    out = capsys.readouterr().out
    assert read == ["11", "22"] and "説明11" in out and "説明22" in out


# ---- 地方別(region-refresh) ----
def _region_env(monkeypatch, tmp_path, kanto_old="約300件"):
    from contextlib import contextmanager

    head = "URL,会社名（商号）,郵便番号,住所,代表者,ストア名,ストア名（フリガナ）,運営責任者,お問い合わせ電話番号,お問い合わせメールアドレス,カテゴリー"

    def put(s3, key, rows):
        s3.put(key, ("﻿" + "\r\n".join([head, *rows]) + "\r\n").encode("utf-8"))

    s3 = FakeS3()
    y = []
    for i in range(200):
        y.append(f"https://y/{i},Y社{i},〒1,東京都港区{i},代表,店{i},テン,責任,03-1-{i:04d},y{i}@x.jp,ファッション/服")
        y.append(f"https://y/{i},Y社{i},〒1,東京都港区{i},代表,店{i},テン,責任,03-1-{i:04d},y{i}@x.jp,食品/米")  # 同じ店舗の別カテゴリー(1店舗1行)
    put(s3, "shops/yahoo/yahoo_latest.csv", y)
    put(s3, "shops/colorme/colorme_latest.csv", [f"https://c/{i},C社{i},,神奈川県横浜市{i},,店{i},,責任,045-{i:04d},c{i}@x.jp," for i in range(100)])
    put(s3, "shops/aupay/aupay_latest.csv", [f"https://a/{i},A社{i},,大阪府大阪市{i},,店{i},,責任,06-{i:04d},a{i}@x.jp," for i in range(150)])
    sources = tmp_path / "s.csv"
    sources.write_text("label,s3_key\nYahoo!ショッピング,shops/yahoo/yahoo_latest.csv\nカラーミーショップ,shops/colorme/colorme_latest.csv\n"
                       "au PAY マーケット,shops/aupay/aupay_latest.csv\n", encoding="utf-8")
    prods = tmp_path / "p.csv"
    prods.write_text("region,base_item_id,file_stem,slug,price\n関東,111,法人名簿_関東地方,kanto,rate:0.7/100\n近畿,222,法人名簿_近畿地方,kinki,rate:0.7/100\n", encoding="utf-8")
    mapping = tmp_path / "m.csv"; mapping.write_text("s3_key,base_item_id,upload_name\n", encoding="utf-8")
    monkeypatch.setattr(cli.boto3, "client", lambda *_: s3)
    monkeypatch.setenv("S3_BUCKET", "b"); monkeypatch.setenv("MAPPING_SOURCE", str(mapping))
    calls, published = [], []
    monkeypatch.setattr("base_sync.products.publish_sample", lambda s3_, bucket_, name, path, url: published.append((name, Path(path).read_text(encoding="utf-8-sig"), url)))

    class FakeClient:
        def read_item(self, item_id):
            if item_id == "111":
                return {"id": item_id, "title": f"関東地方　法人名簿データ(CSVデータ/{kanto_old})", "price": "25000", "categories": ["地域別"], "description": "古い説明"}
            if item_id == "222":
                return {"id": item_id, "title": "近畿地方　法人名簿データ(CSVデータ/約14,000件)", "price": "11000", "categories": ["地域別"], "description": "古い説明"}
            return {"id": item_id, "title": "Yahoo!ショッピング　ファッション", "price": "1", "categories": ["Yahoo!ショッピング"], "description": ""}

        def replace_file(self, item_id, path, name):
            import zipfile
            z = zipfile.ZipFile(path)
            assert name.endswith(".zip") and len(z.namelist()) == 1 and z.read(z.namelist()[0]).startswith(b"\xef\xbb\xbf")
            calls.append(("replace", item_id, name, z.read(z.namelist()[0]).decode("utf-8-sig")))

        def update_item(self, item_id, **kw):
            assert Path(kw["image_path"]).exists()
            calls.append(("update", item_id, kw["title"], kw["description"], kw.get("price")))

        def verify_item(self, item_id, **kw):
            calls.append(("verify", item_id, kw["upload_name"], kw["price"]))

    @contextmanager
    def fake_session(s3_):
        yield FakeClient()

    monkeypatch.setattr(cli, "base_session", fake_session)
    monkeypatch.setattr(cli, "pause", lambda *_: None)
    argv = ["region-refresh", "--sources", str(sources), "--products", str(prods), "--out", str(tmp_path / "out")]
    return s3, calls, argv, published


def test_region_refresh_dry_run_changes_nothing(monkeypatch, tmp_path, capsys):
    s3, calls, argv, published = _region_env(monkeypatch, tmp_path, kanto_old="約300件")
    assert cli.main(argv + ["--dry-run", "--item", "関東"]) == 0
    out = capsys.readouterr().out
    assert calls == [] and published == [] and ".base-sync/state.json" not in s3.objs
    assert "関東地方(商品 111)" in out and "店舗 300(Yahoo!ショッピング 200 / カラーミーショップ 100)" in out and "約300件" in out
    assert "¥25000 → ¥200" in out  # 300件 × 0.7 = 210円 → 100円単位で切り捨て
    assert "近畿地方(商品" not in out and (tmp_path / "out" / "images" / "111.png").exists()  # --item で絞った関東だけ処理
    assert "Y社1" not in out and "03-1-" not in out  # 店舗の情報はログに出さない


def test_region_refresh_merges_three_malls_replaces_everything_then_skips(monkeypatch, tmp_path, capsys):
    s3, calls, argv, published = _region_env(monkeypatch, tmp_path, kanto_old="約300件")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh_output"))
    assert cli.main(argv + ["--force", "--item", "関東"]) == 0  # 近畿は約14,000件 → 約150件で件数ガードに掛かるので、関東だけ
    assert [c[0] for c in calls] == ["replace", "update", "verify"] and all(c[1] == "111" for c in calls)
    rep, upd = calls[0], calls[1]
    assert rep[2].startswith("法人名簿_関東地方_") and rep[2].endswith(".zip")
    lines = rep[3].splitlines()
    assert lines[0].startswith("取得元,都道府県,URL") and len(lines) == 1 + 300  # Yahoo は1店舗1行(400行→200)+ カラーミー100
    assert lines[1].split(",")[0] == "Yahoo!ショッピング" and lines[-1].split(",")[0] == "カラーミーショップ" and "神奈川県" in lines[-1]  # 北から順(東京→神奈川)
    assert upd[2] == "関東地方　法人名簿データ(CSVデータ/約300件)" and upd[4] == 200
    assert "Yahoo!ショッピング、カラーミーショップ、au PAY マーケットのデータを、1つのCSV" in upd[3] and "東京都、神奈川県のデータを含んでいます" in upd[3]
    assert "データ取得日 Yahoo!ショッピング 2026.12.01" in upd[3] and "sample_region_kanto.csv" in upd[3]
    assert published[0][0] == "sample_region_kanto.csv" and len(published[0][1].splitlines()) == 6  # ヘッダー+上から5件
    assert "関東" in capsys.readouterr().out
    # 反映済み → 次の確認では更新なし、実行しても何もしない
    out = tmp_path / "gh_output"; out.write_text("")
    assert cli.main(argv + ["--check", "--item", "関東"]) == 0 and "pending=0" in out.read_text()
    calls.clear()
    assert cli.main(argv + ["--item", "関東"]) == 0 and calls == []


def test_region_refresh_force_passes_count_guard_and_includes_au_pay(monkeypatch, tmp_path):
    s3, calls, argv, published = _region_env(monkeypatch, tmp_path, kanto_old="約300件")
    assert cli.main(argv + ["--item", "近畿", "--force"]) == 0  # 約14,000件 → 約200件でも、force なら通る
    rep, upd = calls[0], calls[1]
    assert rep[1] == "222" and len(rep[3].splitlines()) == 1 + 150 and rep[3].splitlines()[1].startswith("au PAY マーケット,大阪府,")
    assert upd[2] == "近畿地方　法人名簿データ(CSVデータ/約200件)" and upd[4] == 100  # 150店舗 → 約200件 × 0.7 = 140円 → 100円


def test_region_refresh_count_guard_blocks_big_changes_unless_forced(monkeypatch, tmp_path, capsys):
    s3, calls, argv, published = _region_env(monkeypatch, tmp_path, kanto_old="約300件")
    assert cli.main(argv + ["--item", "近畿"]) == 1
    out = capsys.readouterr().out
    assert "大きく変わります" in out and calls == [] and ".base-sync/state.json" not in s3.objs


def test_region_refresh_auto_skips_unchanged_and_updates_changed(monkeypatch, tmp_path, capsys):
    s3, calls, argv, _ = _region_env(monkeypatch, tmp_path, kanto_old="約300件")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh_output"))
    assert cli.main(argv + ["--item", "関東"]) == 0
    key = "shops/colorme/colorme_latest.csv"
    data = s3.objs[key][0]
    calls.clear()
    s3.put(key, data, etag="rewritten")  # S3 のファイルが作り直されただけ
    assert cli.main(argv + ["--auto", "--item", "関東"]) == 0
    assert calls == [] and "データの中身は前回と同じ" in capsys.readouterr().out
    s3.put(key, data + "https://c/new,新社,,神奈川県川崎市,,新,,責任,044-1,n@x.jp,\r\n".encode("utf-8"), etag="changed")  # 1店舗増えた
    assert cli.main(argv + ["--auto", "--item", "関東"]) == 0
    assert [c[0] for c in calls] == ["replace", "update", "verify"] and "新社" in calls[0][3]


def test_region_refresh_check_reports_pending_without_touching_anything(monkeypatch, tmp_path):
    s3, calls, argv, published = _region_env(monkeypatch, tmp_path)
    out = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert cli.main(argv + ["--check"]) == 0
    assert "pending=1" in out.read_text() and calls == [] and published == [] and not (tmp_path / "out" / "images").exists()


def test_region_refresh_refuses_item_that_is_not_that_region(monkeypatch, tmp_path, capsys):
    s3, calls, argv, _ = _region_env(monkeypatch, tmp_path)
    p = tmp_path / "p.csv"
    p.write_text("region,base_item_id,file_stem,slug,price\n関東,999,法人名簿_関東地方,kanto,rate:0.7/100\n", encoding="utf-8")
    assert cli.main(argv + ["--item", "関東", "--force"]) == 1
    assert "関東地方の商品ではないようです" in capsys.readouterr().out and calls == []


def test_region_refresh_stops_at_first_product_when_login_has_no_write_permission(monkeypatch, tmp_path, capsys):
    from contextlib import contextmanager

    LoginError = cli.LoginError  # 他のテストがモジュールを再読み込みしても、cli が使うクラスと同じものを使う

    s3, calls, argv, _ = _region_env(monkeypatch, tmp_path)
    seen = []

    class RejectingClient:
        def read_item(self, item_id):
            return {"id": item_id, "title": "関東地方　法人名簿データ(CSVデータ/約300件)" if item_id == "111" else "近畿地方　法人名簿データ(CSVデータ/約200件)",
                    "price": "1000", "categories": ["地域別"], "description": ""}

        def replace_file(self, item_id, path, name):
            seen.append(item_id)
            raise LoginError("BASE が保存を拒否しました(HTTP 403)")

    @contextmanager
    def fake_session(s3_):
        yield RejectingClient()

    monkeypatch.setattr(cli, "base_session", fake_session)
    assert cli.main(argv + ["--force"]) == 1
    assert seen == ["111"] and "HTTP 403" in capsys.readouterr().out  # 2商品目(近畿)には進まない
    assert ".base-sync/state.json" not in s3.objs


# ---- 新しい括り(segment-refresh) ----
def _segment_env(monkeypatch, tmp_path):
    from contextlib import contextmanager

    head = "URL,会社名（商号）,郵便番号,住所,代表者,ストア名,ストア名（フリガナ）,運営責任者,お問い合わせ電話番号,お問い合わせメールアドレス,カテゴリー"

    def put(s3, key, rows):
        s3.put(key, ("﻿" + "\r\n".join([head, *rows]) + "\r\n").encode("utf-8"))

    s3 = FakeS3()
    y = []
    for i in range(300):
        y.append(f"https://store.shopping.yahoo.co.jp/s{i}/,会社{i}株式会社,〒1,東京都港区{i},代表,店{i},テン,責任,03-1-{i:04d},y{i}@x.jp,メンズファッション/服")
        if i % 3 == 0:
            y.append(f"https://store.shopping.yahoo.co.jp/s{i}/,会社{i}株式会社,〒1,東京都港区{i},代表,店{i},テン,責任,03-1-{i:04d},y{i}@x.jp,ドリンク、水、お酒/水")
    put(s3, "shops/yahoo/yahoo_latest.csv", y)
    put(s3, "shops/colorme/colorme_latest.csv", [f"https://c.shop-pro.jp/{i},株式会社会社{i},,東京都新宿区,,店,,責任,045-{i:04d},c{i}@x.jp," for i in range(300)])  # Yahoo と同名の会社(都道府県も東京)
    put(s3, "shops/aupay/aupay_latest.csv", [f"https://a/{i},会社{i}(株),,東京都,,店,,責任,06-{i:04d},a{i}@x.jp," for i in range(5)] + ["https://a/x,別の会社,,大阪府,,店,,責任,06,a@x.jp,"])
    full = ["seller_id,url,status,discovered_at,rating_average,rating_count,related_site_name,related_site_url"]
    for i in range(300):
        full.append(f"s{i},https://store.shopping.yahoo.co.jp/s{i}/info.html,ok,2026-12-01,{'4.5' if i < 150 else '3.0'},{400 if i < 150 else 10},{'自社' if i % 2 == 0 else ''},{'https://own.example/' + str(i) if i % 2 == 0 else ''}")
    s3.put("shops/yahoo/yahoo_full_latest.csv", ("﻿" + "\r\n".join(full) + "\r\n").encode("utf-8"))
    sources = tmp_path / "s.csv"
    sources.write_text("label,s3_key\nYahoo!ショッピング,shops/yahoo/yahoo_latest.csv\nカラーミーショップ,shops/colorme/colorme_latest.csv\nau PAY マーケット,shops/aupay/aupay_latest.csv\n", encoding="utf-8")
    groups = tmp_path / "g.csv"
    groups.write_text("name,group\nメンズファッション,ファッション\nドリンク、水、お酒,食品\n", encoding="utf-8")
    segs = tmp_path / "seg.csv"
    segs.write_text("slug,kind,params,price,theme,category,base_item_id\nmultimall,multimall,,500,purple,,\npopular,popular,min_count=300;min_avg=4.0,500,orange,Yahoo!ショッピング,\n"
                    "ownsite,ownsite,,500,green,Yahoo!ショッピング,\nregion_genre,region_genre,min_stores=200,500,ana,地域別,\n", encoding="utf-8")
    mapping = tmp_path / "m.csv"; mapping.write_text("s3_key,base_item_id,upload_name\n", encoding="utf-8")
    monkeypatch.setattr(cli.boto3, "client", lambda *_: s3)
    monkeypatch.setenv("S3_BUCKET", "b"); monkeypatch.setenv("MAPPING_SOURCE", str(mapping))
    calls, published, items = [], [], {}
    monkeypatch.setattr("base_sync.products.publish_sample", lambda s3_, bucket_, name, path, url: published.append((name, Path(path).read_text(encoding="utf-8-sig"), url)))

    class FakeClient:
        def find_items_by_title(self, title):
            return []

        def create_digital_item(self, **kw):
            import zipfile
            assert zipfile.is_zipfile(kw["file_path"]) and Path(kw["image_path"]).exists() and kw["publish"] is True and kw["stock"] == 99
            item_id = str(9000 + len(items))
            items[item_id] = {"id": item_id, "title": kw["title"], "price": str(kw["price"]), "categories": [kw["category"]], "description": kw["description"]}
            calls.append(("create", item_id, kw["title"], kw["price"], kw["category"], kw["description"], zipfile.ZipFile(kw["file_path"]).read(zipfile.ZipFile(kw["file_path"]).namelist()[0]).decode("utf-8-sig")))
            return item_id

        def verify_item(self, item_id, **kw):
            calls.append(("verify", item_id))

        def read_item(self, item_id):
            return items[item_id]

        def replace_file(self, item_id, path, name):
            import zipfile
            calls.append(("replace", item_id, name, zipfile.ZipFile(path).read(zipfile.ZipFile(path).namelist()[0]).decode("utf-8-sig")))

        def update_item(self, item_id, **kw):
            calls.append(("update", item_id, kw["title"], kw["price"], kw["description"]))
            items[item_id]["title"], items[item_id]["price"] = kw["title"], str(kw["price"])

    @contextmanager
    def fake_session(s3_):
        yield FakeClient()

    monkeypatch.setattr(cli, "base_session", fake_session)
    monkeypatch.setattr(cli, "pause", lambda *_: None)
    argv = ["segment-refresh", "--segments", str(segs), "--sources", str(sources), "--groups", str(groups), "--out", str(tmp_path / "out")]
    return s3, calls, argv, published, items


def test_segment_refresh_dry_run_changes_nothing_and_shows_each_kind(monkeypatch, tmp_path, capsys):
    s3, calls, argv, published, items = _segment_env(monkeypatch, tmp_path)
    assert cli.main(argv + ["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert calls == [] and published == [] and ".base-sync/state.json" not in s3.objs
    assert "複数モール出店企業　法人名簿データ(CSVデータ/約300件)" in out  # 300社(Yahoo と カラーミー)。au PAY の5社も同じ会社
    assert "Yahoo!ショッピング　人気ストア法人名簿データ(CSVデータ/約200件)" in out and "Yahoo!ショッピング　自社サイトあり法人名簿データ(CSVデータ/約200件)" in out  # どちらも150店舗
    assert "Yahoo!ショッピング　関東×ファッションカテゴリ法人名簿データ(CSVデータ/約300件)" in out and "関東×食品" not in out  # 食品は100店舗で基準(200)未満
    assert "会社1株式会社" not in out and "y1@x.jp" not in out  # 店舗の情報はログに出さない


def test_segment_refresh_registers_new_products_with_expected_data_then_skips_then_updates_only_changed(monkeypatch, tmp_path, capsys):
    import csv as _csv

    s3, calls, argv, published, items = _segment_env(monkeypatch, tmp_path)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh_output"))
    assert cli.main(argv) == 0
    created = {c[2]: c for c in calls if c[0] == "create"}
    assert len(created) == 4 and [c[0] for c in calls].count("verify") == 4
    multi = next(c for t, c in created.items() if t.startswith("複数モール"))
    pop = next(c for t, c in created.items() if "人気ストア" in t)
    own = next(c for t, c in created.items() if "自社サイトあり" in t)
    rg = next(c for t, c in created.items() if "関東×ファッション" in t)
    assert multi[3] == pop[3] == own[3] == rg[3] == 500
    assert (multi[4], pop[4], own[4], rg[4]) == ("", "Yahoo!ショッピング", "Yahoo!ショッピング", "地域別")
    # 人気ストア: 評価300件以上・4.0以上の150店舗だけ。評価件数の多い順で、評価・関連サイトの列つき
    pop_rows = list(_csv.DictReader(pop[6].splitlines()))
    assert len(pop_rows) == 150 and {"評価平均", "評価件数", "関連サイトURL"} <= set(pop_rows[0]) and all(r["評価件数"] == "400" for r in pop_rows)
    # 自社サイト: 関連サイトが入っている店舗だけ(偶数番号の150店舗)
    own_rows = list(_csv.DictReader(own[6].splitlines()))
    assert len(own_rows) == 150 and all(r["関連サイトURL"].startswith("https://own.example/") for r in own_rows)
    # 複数モール: 1社1行。Yahoo+カラーミー+au PAY の3モールに出ている会社(0〜4)も1行。出店モールの列に並べる
    multi_rows = list(_csv.DictReader(multi[6].splitlines()))
    assert len(multi_rows) == 300 and "別の会社" not in multi[6]
    three = [r for r in multi_rows if r["出店モール数"] == "3"]
    assert len(three) == 5 and three[0]["出店モール"] == "Yahoo!ショッピング | カラーミーショップ | au PAY マーケット" and three[0]["au PAY マーケット 店舗URL"].startswith("https://a/")
    # 地方×ジャンル: 関東のファッション 300店舗。そのジャンルの中のカテゴリーだけ
    rg_rows = list(_csv.DictReader(rg[6].splitlines()))
    assert len(rg_rows) == 300 and {r["カテゴリー"] for r in rg_rows} == {"メンズファッション"}
    assert "評価件数300件以上かつ評価平均4.0以上" in pop[5] and "2つ以上のモールに出店" in multi[5] and "東京都のデータを含んでいます" in rg[5]
    assert {p[0] for p in published} == {"sample_seg_multimall.csv", "sample_seg_popular.csv", "sample_seg_ownsite.csv", next(p[0] for p in published if p[0].startswith("sample_seg_rg_kanto_"))}
    out = capsys.readouterr().out
    assert "会社1株式会社" not in out and "y1@x.jp" not in out
    # 反映済み → 確認では更新なし、実行しても何もしない
    out_file = tmp_path / "gh_output"; out_file.write_text("")
    assert cli.main(argv + ["--check"]) == 0 and "pending=0" in out_file.read_text()
    calls.clear()
    assert cli.main(argv) == 0 and calls == []
    # カラーミーに1社増えた(Yahoo にも同名がある会社) → 複数モールだけ差し替える(人気・自社サイト・地方×ジャンルは Yahoo のデータが同じなので触らない)
    key = "shops/colorme/colorme_latest.csv"
    s3.put(key, s3.objs[key][0] + "https://c.shop-pro.jp/extra,会社299(株),,東京都渋谷区,,店,,責任,045-9,e@x.jp,\r\n".encode("utf-8"), etag="changed")
    out_file.write_text("")
    assert cli.main(argv + ["--check"]) == 0 and "pending=1" in out_file.read_text()
    assert cli.main(argv + ["--auto"]) == 0
    assert [c[0] for c in calls] == ["replace", "update", "verify"] and calls[0][1] == created[next(t for t in created if t.startswith("複数モール"))][1]


def test_segment_refresh_max_new_limits_registrations_per_run(monkeypatch, tmp_path, capsys):
    s3, calls, argv, published, items = _segment_env(monkeypatch, tmp_path)
    assert cli.main(argv + ["--max-new", "2"]) == 0
    assert [c[0] for c in calls].count("create") == 2 and "次回に回します" in capsys.readouterr().out
    calls.clear()
    assert cli.main(argv + ["--max-new", "2"]) == 0  # 残りの2商品を登録(登録済みの2商品は反映済みでスキップ)
    assert [c[0] for c in calls].count("create") == 2 and len({c[1] for c in calls if c[0] == "create"}) == 2


def test_segment_refresh_check_is_pending_until_every_single_product_is_registered(monkeypatch, tmp_path):
    s3, calls, argv, published, items = _segment_env(monkeypatch, tmp_path)
    out = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert cli.main(argv + ["--check"]) == 0 and "pending=1" in out.read_text() and calls == [] and published == []


def test_register_only_limits_to_one_slug(monkeypatch, tmp_path, capsys):
    s3, spec = _products_env(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "browser_session", lambda **k: (_ for _ in ()).throw(AssertionError("ブラウザを起動してはいけない")))
    assert cli.main(["register", "--dry-run", "--only", "nope", "--spec", str(spec), "--out", str(tmp_path / "out")]) == 2
    assert "nope" in capsys.readouterr().out
    assert cli.main(["register", "--dry-run", "--only", "au", "--spec", str(spec), "--out", str(tmp_path / "out")]) == 0
    assert "登録予定" in capsys.readouterr().out

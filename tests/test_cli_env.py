from base_sync import cli


def test_empty_env_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("SESSION_KEY", "")  # Actions の未設定 vars は空文字で渡る
    assert cli.env("SESSION_KEY", ".base-sync/session.json") == ".base-sync/session.json"
    monkeypatch.setenv("SESSION_KEY", "x/y.json")
    assert cli.env("SESSION_KEY", "default") == "x/y.json"


def test_session_and_state_keys_use_defaults_when_empty(monkeypatch):
    from tests.fakes import FakeS3
    monkeypatch.setenv("S3_BUCKET", "b")
    for name in ("SESSION_KEY", "STATE_KEY", "SESSION_S3_URI", "STATE_S3_URI"):
        monkeypatch.setenv(name, "")
    assert cli.session_store(FakeS3()).key == ".base-sync/session.json"
    monkeypatch.setattr(cli.boto3, "client", lambda *_: FakeS3())
    monkeypatch.setenv("MAPPING_SOURCE", "config/mapping.csv")
    _, _, _, state = cli.setup()
    assert state.key == ".base-sync/state.json"

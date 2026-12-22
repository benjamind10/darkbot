from config.config import Config


def _config(monkeypatch):
    monkeypatch.setattr(Config, "_load_env_files", lambda self: None)
    return Config()


def test_bgg_api_token_maps_to_services(monkeypatch):
    monkeypatch.delenv("BGGEEK_API_KEY", raising=False)
    monkeypatch.setenv("BGG_API_TOKEN", "abc")

    assert _config(monkeypatch).services.bgg_api_token == "abc"


def test_bggeek_api_key_is_ignored(monkeypatch):
    monkeypatch.delenv("BGG_API_TOKEN", raising=False)
    monkeypatch.setenv("BGGEEK_API_KEY", "abc")

    assert _config(monkeypatch).services.bgg_api_token is None

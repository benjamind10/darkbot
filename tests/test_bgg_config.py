import pytest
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


@pytest.mark.parametrize(
    ("value", "expected"), [(None, None), ("", None), ("abc", None), ("0", 0), ("4722", 4722)]
)
def test_bgg_guild_id_maps_to_services(monkeypatch, value, expected):
    monkeypatch.delenv("BGG_GUILD_ID", raising=False)
    if value is not None:
        monkeypatch.setenv("BGG_GUILD_ID", value)

    assert _config(monkeypatch).services.bgg_guild_id == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, False),
        ("", False),
        ("false", False),
        ("nonsense", False),
        ("true", True),
        ("1", True),
    ],
)
def test_bgg_guild_import_is_off_unless_turned_on(monkeypatch, value, expected):
    monkeypatch.delenv("BGG_GUILD_IMPORT_ENABLED", raising=False)
    if value is not None:
        monkeypatch.setenv("BGG_GUILD_IMPORT_ENABLED", value)

    assert _config(monkeypatch).services.bgg_guild_import_enabled is expected

from __future__ import annotations

from pathlib import Path

from hermes_cli import auth


def test_resolve_api_key_provider_credentials_retries_after_secret_refresh(monkeypatch, tmp_path):
    """When an API-key provider resolves empty, one secret-source refresh retry can recover.

    This mirrors the runtime case where startup secret hydration failed once but later succeeds.
    """

    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    calls = {"resolve": 0, "refresh": 0}

    def fake_resolve(provider_id, _pconfig):
        calls["resolve"] += 1
        if calls["resolve"] == 1:
            return "", ""
        return "recovered-key", "env:MINIMAX_API_KEY"

    def fake_refresh(provider_id, _pconfig):
        calls["refresh"] += 1
        assert provider_id == "minimax"
        return True

    monkeypatch.setattr(auth, "_resolve_api_key_provider_secret", fake_resolve)
    monkeypatch.setattr(auth, "_maybe_refresh_secret_sources_for_missing_api_key", fake_refresh)

    creds = auth.resolve_api_key_provider_credentials("minimax")

    assert creds["api_key"] == "recovered-key"
    assert calls == {"resolve": 2, "refresh": 1}


def test_missing_key_secret_refresh_is_throttled_per_home_provider(monkeypatch, tmp_path):
    """Repeated misses in one process should not re-run source hydration every request."""

    from hermes_cli import env_loader

    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    pconfig = auth._registry_lookup("minimax")
    assert pconfig is not None

    calls = {"reset": 0, "hydrate": 0}

    def fake_reset(_home):
        calls["reset"] += 1

    def fake_hydrate(_home):
        calls["hydrate"] += 1
        return {}

    monkeypatch.setattr(env_loader, "reset_secret_source_cache", fake_reset)
    monkeypatch.setattr(env_loader, "hydrate_profile_secret_sources", fake_hydrate)

    auth._MISSING_KEY_SECRET_REFRESH_LAST_ATTEMPT.clear()

    first = auth._maybe_refresh_secret_sources_for_missing_api_key("minimax", pconfig)
    second = auth._maybe_refresh_secret_sources_for_missing_api_key("minimax", pconfig)

    assert first is False
    assert second is False
    assert calls == {"reset": 1, "hydrate": 1}

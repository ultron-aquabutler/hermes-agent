"""The credential pool must see a credential the EXTERNAL SECRET SOURCE supplied.

Defect this file pins (the "credential pool hydration" defect):

``get_env_prefer_dotenv()`` resolved a credential env var from exactly two
places — the literal ``.env`` layer (``load_env()``) and the ACTIVE SECRET
SCOPE (``_get_secret()``). A credential served by a profile's
``secrets.command`` helper landed in a THIRD place: the hydrated external
secret source snapshot that ``hydrate_profile_secret_sources()`` writes into
``env_loader._SECRET_SOURCE_VALUES_BY_HOME``. Nothing consulted that cache on
the pool-seeding path, so the pool seeded an ``env:<KEY>`` row with an EMPTY
token and the provider reported::

    credential pool <provider>: no available entries (all exhausted or empty)

even though the vault held a working key.

These tests are END TO END: a real helper shell script, a real
``secrets.command`` config in a real temp HERMES_HOME, and the real
``hydrate_profile_secret_sources()`` -> ``_seed_from_env()`` -> pool path.
No cache is injected by hand, so the tests fail if hydration stops working.

Resolution order asserted here: ``.env`` literal -> bound secret scope ->
external secret source. The external secret source sits below the scope
because a bound scope is the per-turn authority; it is consulted on its own
when no scope is bound, which is the cold-start pool-seeding path.

NOTE: tests assert on key NAMES, lengths, and presence — never secret values.
"""

from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent import credential_pool
from hermes_cli import env_loader


pytestmark = pytest.mark.platforms("posix")  # the command secret source is POSIX-only

# A real provider env var, so ``_seed_from_env`` actually seeds the row.
ENV_VAR = "MINIMAX_API_KEY"
SECRET_VALUE = "a-value-from-the-secret-source"


def _write_helper(tmp_path: Path, body: str, name: str = "helper.sh") -> Path:
    """Write a real executable helper script and return its path."""
    script = tmp_path / name
    script.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


@pytest.fixture
def hydrated_home(tmp_path, monkeypatch):
    """A HERMES_HOME whose external secret source serves one real key.

    The helper emits ``MINIMAX_API_KEY=...`` on stdout — the same shape the
    live profile's ``agent_vault_secrets.sh`` uses — and the profile's
    ``config.yaml`` routes ``secrets.command`` through it.
    """
    home = tmp_path / "profile"
    home.mkdir()
    helper = _write_helper(tmp_path, f'echo "{ENV_VAR}={SECRET_VALUE}"')
    (home / "config.yaml").write_text(
        "secrets:\n"
        "  command:\n"
        "    enabled: true\n"
        f"    command: {helper}\n"
        "    helper_timeout_seconds: 60\n"
        "    override_existing: true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(credential_pool, "load_env", dict)

    cache = env_loader._SECRET_SOURCE_VALUES_BY_HOME
    key = str(home.resolve())
    try:
        yield home
    finally:
        cache.pop(key, None)


def test_secret_source_value_is_visible_without_a_bound_scope(hydrated_home):
    """The defect: with no scope bound, the pool saw nothing."""
    assert credential_pool.get_env_prefer_dotenv(ENV_VAR) == SECRET_VALUE


def test_secret_source_value_is_visible_with_a_scope_bound(hydrated_home):
    """A bound scope without the key must not hide the secret source."""
    from agent import secret_scope

    token = secret_scope.set_secret_scope({"OTHER_KEY": "other-value"})
    try:
        assert credential_pool.get_env_prefer_dotenv(ENV_VAR) == SECRET_VALUE
    finally:
        secret_scope.reset_secret_scope(token)


def test_dotenv_literal_still_wins_over_the_secret_source(hydrated_home, monkeypatch):
    """``.env`` is the user's own file and stays authoritative."""
    monkeypatch.setattr(
        credential_pool, "load_env", lambda: {ENV_VAR: "from-dotenv"}
    )
    assert credential_pool.get_env_prefer_dotenv(ENV_VAR) == "from-dotenv"


def test_bound_scope_still_wins_over_the_secret_source(hydrated_home):
    """A bound scope is the per-turn authority and outranks the secret source."""
    from agent import secret_scope

    token = secret_scope.set_secret_scope({ENV_VAR: "from-scope"})
    try:
        assert credential_pool.get_env_prefer_dotenv(ENV_VAR) == "from-scope"
    finally:
        secret_scope.reset_secret_scope(token)


def test_unknown_key_stays_empty(hydrated_home):
    """A key the source never supplied must not acquire a value."""
    assert credential_pool.get_env_prefer_dotenv("NOT_PROVIDED_KEY") == ""


def test_pool_seeds_a_usable_row_from_the_secret_source(hydrated_home):
    """The user-visible symptom: the pool must carry a non-empty token.

    Before the fix this row seeded with an empty token, which the pool
    counted as an unavailable entry.
    """
    pool = credential_pool.load_pool("minimax")
    entries = pool.entries() if callable(getattr(pool, "entries", None)) else pool._entries
    sourced = [e for e in entries if getattr(e, "source", "") == f"env:{ENV_VAR}"]
    assert sourced, "the pool did not seed a row for the secret-source key"
    assert sourced[0].access_token == SECRET_VALUE


def test_pool_seeding_hydrates_the_source_itself(hydrated_home):
    """A cold pool load must trigger the hydration, not assume it happened.

    The pool seeding path can be the FIRST thing to ask for a credential — a
    cold process, an auxiliary task, a plugin's ``check_fn`` — so it must
    populate the external secret source snapshot itself.
    """
    cache = env_loader._SECRET_SOURCE_VALUES_BY_HOME
    cache.pop(str(hydrated_home.resolve()), None)

    pool = credential_pool.load_pool("minimax")
    entries = pool.entries() if callable(getattr(pool, "entries", None)) else pool._entries
    sourced = [e for e in entries if getattr(e, "source", "") == f"env:{ENV_VAR}"]
    assert sourced, "a cold pool load did not hydrate the secret source"
    assert sourced[0].access_token == SECRET_VALUE

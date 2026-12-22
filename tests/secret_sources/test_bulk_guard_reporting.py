"""The bulk-source guard: report ONE line, and only for a REAL divergence.

The bulk guard (``agent/secret_sources/registry.py``) refuses to let a bulk
source (``secrets.command``) overwrite a name the home's own ``.env`` defines.
Two properties are asserted here, both of which a cluster-wide helper makes
visible on every single CLI invocation:

1. **Quiet when nothing was contested.** A bulk helper that returns the SAME
   value the ``.env`` already holds changed nothing — the guard was a no-op.
   Reporting it produced one near-identical line per overlapping name (eight
   for a fleet profile), which is noise that trains operators to ignore the
   line that matters.

2. **One line, not one per name.** When something IS contested, the report
   names every contested credential in a single sentence.

The guard's own protective property — the ``.env`` value wins, so a bulk
source cannot alias one bot's identity into another profile's runtime
(t_43eff563) — is asserted too, so a quiet report can never mean a silently
overwritten credential.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.secret_sources import registry as reg
from agent.secret_sources.base import SECRET_SOURCE_API_VERSION, FetchResult, SecretSource
import pytest


@pytest.fixture(autouse=True)
def _clean_registry(monkeypatch):
    reg._reset_registry_for_tests()
    monkeypatch.setattr(reg, "_ensure_builtin_sources", lambda: None)
    yield
    reg._reset_registry_for_tests()


def _bulk_source(secrets: dict[str, str], name: str = "bulkcmd"):
    """A minimal BULK secret source returning a fixed KEY=VALUE map."""

    class _Src(SecretSource):
        def fetch(self, cfg, home_path):
            res = FetchResult()
            res.secrets = dict(secrets)
            return res

        def override_existing(self, cfg):
            return True

    _Src.name = name
    _Src.label = name.title()
    _Src.shape = "bulk"
    _Src.scheme = "test"
    _Src.api_version = SECRET_SOURCE_API_VERSION
    return _Src()


def _home(tmp_path: Path, env_body: str) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir(parents=True)
    (home / ".env").write_text(env_body, encoding="utf-8")
    return home


class TestBulkGuardReporting:
    def test_identical_value_is_not_reported(self, tmp_path):
        """Both sides already agree: the guard changed nothing, so say nothing."""
        home = _home(tmp_path, "API_TOKEN=same-value\n")
        reg.register_source(_bulk_source({"API_TOKEN": "same-value"}))

        report = reg.apply_all({"bulkcmd": {"enabled": True}}, home, environ={})

        assert report.sources[0].result.warnings == []
        assert report.sources[0].skipped_existing == ["API_TOKEN"]

    def test_divergent_value_is_reported_once_naming_the_credential(self, tmp_path):
        """A real divergence is reported — and in ONE line, not one per name."""
        home = _home(tmp_path, "API_TOKEN=profile-value\n")
        reg.register_source(_bulk_source({"API_TOKEN": "other-value"}))

        report = reg.apply_all({"bulkcmd": {"enabled": True}}, home, environ={})

        warnings = report.sources[0].result.warnings
        assert len(warnings) == 1, warnings
        assert "API_TOKEN" in warnings[0]
        # ONE sentence for the source, whatever the number of contested names.
        assert warnings[0].count("kept the profile's own .env value") == 1

    def test_many_divergent_names_still_report_one_line(self, tmp_path):
        """Eight contested names must not print eight sentences."""
        home = _home(tmp_path, "".join(f"NAME_{i}=profile-value\n" for i in range(8)))
        reg.register_source(_bulk_source({f"NAME_{i}": "other-value" for i in range(8)}))

        report = reg.apply_all({"bulkcmd": {"enabled": True}}, home, environ={})

        warnings = report.sources[0].result.warnings
        assert len(warnings) == 1, warnings
        for i in range(8):
            assert f"NAME_{i}" in warnings[0]

    def test_divergent_names_are_listed_in_the_one_line(self, tmp_path):
        """The single line must name WHICH credentials diverged."""
        home = _home(tmp_path, "A_TOKEN=profile-value\nB_TOKEN=profile-value\n")
        reg.register_source(_bulk_source({"A_TOKEN": "other-value", "B_TOKEN": "other-value"}))

        report = reg.apply_all({"bulkcmd": {"enabled": True}}, home, environ={})

        warnings = report.sources[0].result.warnings
        assert len(warnings) == 1
        assert "A_TOKEN" in warnings[0] and "B_TOKEN" in warnings[0]

    def test_profile_value_still_wins_over_the_bulk_source(self, tmp_path):
        """Quiet reporting must never mean a silently overwritten credential.

        ``apply_all`` does not LOAD the .env — ``load_hermes_dotenv`` does that
        first, so the profile's value is already in the environment when the
        source pass runs. That is the state this test reproduces.
        """
        home = _home(tmp_path, "BOT_TOKEN=profile-identity\n")
        reg.register_source(_bulk_source({"BOT_TOKEN": "someone-elses-token"}))

        env: dict = {"BOT_TOKEN": "profile-identity"}  # as the dotenv load left it
        reg.apply_all({"bulkcmd": {"enabled": True}}, home, environ=env)

        assert env.get("BOT_TOKEN") == "profile-identity"

    def test_source_managed_placeholder_lets_the_source_own_the_name(self, tmp_path):
        """A ``__<SOURCE>_MANAGED__`` placeholder means "the source owns this".

        That is the fleet-wide case: the credential lives in the vault, the
        profile's ``.env`` names it without holding a value, so the vault must
        win and a rotation must reach the profile.
        """
        home = _home(tmp_path, "FLEET_WIDE_TOKEN=__BULKCMD_MANAGED__\n")
        reg.register_source(_bulk_source({"FLEET_WIDE_TOKEN": "value-from-vault"}))

        env: dict = {}
        report = reg.apply_all({"bulkcmd": {"enabled": True}}, home, environ=env)

        assert env.get("FLEET_WIDE_TOKEN") == "value-from-vault"
        assert report.sources[0].result.warnings == []

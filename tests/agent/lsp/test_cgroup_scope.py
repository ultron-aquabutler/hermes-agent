"""Tests for the LSP cgroup isolation (t_2dfa12f1).

A language server spawned as a plain child of the gateway inherits the
gateway's service cgroup, so its memory is charged against the gateway's
``memory.high`` / ``memory.max``. That coupling is what made the gateway kill
ITSELF on 2026-11-11. These tests pin the scope machinery and the safe
degradation of every failure mode.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent.lsp import cgroup as C


class TestScopeSuffix:
    """The unit name shows up in ``systemctl --user status``; it must be readable."""

    def test_suffix_names_the_server_and_root(self):
        suffix = C.scope_suffix(["/usr/bin/pyright-langserver", "--stdio"], "/home/x/myrepo")
        assert "pyright-langserver" in suffix
        assert "myrepo" in suffix

    def test_suffix_is_stable_for_the_same_root(self):
        a = C.scope_suffix(["/usr/bin/pyright-langserver"], "/home/x/myrepo")
        b = C.scope_suffix(["/usr/bin/pyright-langserver"], "/home/x/myrepo")
        assert a == b

    def test_different_roots_get_different_suffixes(self):
        a = C.scope_suffix(["/usr/bin/pyright-langserver"], "/home/x/one")
        b = C.scope_suffix(["/usr/bin/pyright-langserver"], "/home/x/two")
        assert a != b

    def test_suffix_survives_a_hostile_path(self):
        """A path with separators and spaces must not produce a broken unit name."""
        suffix = C.scope_suffix(["/usr/bin/pyright-langserver"], "/home/x/we ird/repo")
        assert "/" not in suffix
        assert " " not in suffix

    def test_suffix_is_a_valid_unit_name(self):
        suffix = C.scope_suffix(["/usr/bin/pyright-langserver"], "/home/x/myrepo")
        assert suffix
        assert all(ch.isalnum() or ch in "-._" for ch in suffix)


class TestScopeArgv:
    """The argv shape must be one systemd-run scope, with its own MemoryMax."""

    def test_argv_wraps_the_command(self):
        argv = C._scope_argv(["/usr/bin/pyright-langserver", "--stdio"], "unit-1", 1024)
        assert argv[0].endswith("systemd-run")
        assert "--user" in argv
        assert "--scope" in argv
        assert "--collect" in argv
        assert argv[-2:] == ["/usr/bin/pyright-langserver", "--stdio"]

    def test_argv_carries_the_memory_max(self):
        argv = C._scope_argv(["/bin/true"], "unit-1", 2048)
        assert "MemoryMax=2048M" in argv

    def test_argv_memory_max_has_a_floor(self):
        """A nonsense ceiling must not produce an invalid unit property."""
        argv = C._scope_argv(["/bin/true"], "unit-1", 1)
        assert "MemoryMax=64M" in argv

    def test_argv_names_the_unit(self):
        argv = C._scope_argv(["/bin/true"], "my-unit", 1024)
        assert "hermes-lsp-my-unit" in argv

    def test_argv_enables_memory_accounting(self):
        argv = C._scope_argv(["/bin/true"], "unit-1", 1024)
        assert "MemoryAccounting=yes" in argv


class TestScopedCommand:
    """``scoped_command`` decides whether to scope at all. It must never raise."""

    def test_returns_none_when_not_in_the_gateway_cgroup(self, monkeypatch):
        monkeypatch.setattr(C, "shares_gateway_cgroup", lambda: False)
        assert C.scoped_command(["/bin/true"], "/tmp/x") is None

    def test_returns_none_when_no_scope_is_available(self, monkeypatch):
        monkeypatch.setattr(C, "shares_gateway_cgroup", lambda: True)
        monkeypatch.setattr(C, "_scope_available", lambda: False)
        assert C.scoped_command(["/bin/true"], "/tmp/x") is None

    def test_wraps_when_in_the_gateway_cgroup_and_scope_is_available(self, monkeypatch):
        monkeypatch.setattr(C, "shares_gateway_cgroup", lambda: True)
        monkeypatch.setattr(C, "_scope_available", lambda: True)
        argv = C.scoped_command(["/usr/bin/pyright-langserver"], "/tmp/x", memory_max_mb=512)
        assert argv is not None
        assert "--scope" in argv
        assert argv[-1] == "/usr/bin/pyright-langserver"
        assert "MemoryMax=512M" in argv

    def test_never_raises_when_the_argv_build_fails(self, monkeypatch):
        """A broken environment must degrade to an unscoped spawn, not to an exception."""
        monkeypatch.setattr(C, "shares_gateway_cgroup", lambda: True)
        monkeypatch.setattr(C, "_scope_available", lambda: True)
        monkeypatch.setattr(
            C, "_scope_argv", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        )
        assert C.scoped_command(["/bin/true"], "/tmp/x") is None


class TestSharesGatewayCgroup:
    """The predicate asks "am I inside the gateway's memory budget?"."""

    def test_same_path_is_true(self, monkeypatch):
        monkeypatch.setattr(C, "_enclosing_cgroup_path", lambda: "/user.slice/hermes-gateway.service")
        monkeypatch.setattr(C, "_gateway_unit_cgroup_path", lambda: "/user.slice/hermes-gateway.service")
        assert C.shares_gateway_cgroup() is True

    def test_trailing_slash_is_ignored(self, monkeypatch):
        monkeypatch.setattr(C, "_enclosing_cgroup_path", lambda: "/user.slice/hermes-gateway.service/")
        monkeypatch.setattr(C, "_gateway_unit_cgroup_path", lambda: "/user.slice/hermes-gateway.service")
        assert C.shares_gateway_cgroup() is True

    def test_different_path_is_false(self, monkeypatch):
        monkeypatch.setattr(C, "_enclosing_cgroup_path", lambda: "/user.slice/hermes-worker-1.scope")
        monkeypatch.setattr(C, "_gateway_unit_cgroup_path", lambda: "/user.slice/hermes-gateway.service")
        assert C.shares_gateway_cgroup() is False

    def test_unknown_paths_are_false(self, monkeypatch):
        monkeypatch.setattr(C, "_enclosing_cgroup_path", lambda: None)
        monkeypatch.setattr(C, "_gateway_unit_cgroup_path", lambda: None)
        assert C.shares_gateway_cgroup() is False


class TestScopeEnv:
    """The scope spawn needs to reach the user's systemd manager."""

    def test_env_keeps_the_original_variables(self):
        env = C.scope_env({"FOO": "bar"})
        assert env["FOO"] == "bar"

    def test_env_does_not_mutate_the_caller(self):
        original = {"FOO": "bar"}
        C.scope_env(original)
        assert original == {"FOO": "bar"}


class TestScopeAvailability:
    """The probe must decide from a real spawn attempt, not from ``which`` alone."""

    def test_probe_reports_false_when_systemd_run_is_missing(self, monkeypatch):
        monkeypatch.setattr(C.shutil, "which", lambda name: None)
        monkeypatch.setattr(C, "_scope_available_cache", None)
        assert C._scope_available() is False

    def test_probe_reports_false_when_the_probe_fails(self, monkeypatch):
        monkeypatch.setattr(C.shutil, "which", lambda name: "/usr/bin/systemd-run")

        def _boom(*args, **kwargs):
            raise subprocess.CalledProcessError(1, "systemd-run")

        monkeypatch.setattr(C.subprocess, "run", _boom)
        monkeypatch.setattr(C, "_scope_available_cache", None)
        assert C._scope_available() is False

    def test_probe_is_cached(self, monkeypatch):
        calls = []

        def _counting_run(*args, **kwargs):
            calls.append(1)
            return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

        monkeypatch.setattr(C.shutil, "which", lambda name: "/usr/bin/systemd-run")
        monkeypatch.setattr(C.subprocess, "run", _counting_run)
        monkeypatch.setattr(C, "_scope_available_cache", None)
        C._scope_available()
        C._scope_available()
        assert len(calls) == 1


class TestClientUsesTheScope:
    """The client must actually route its spawn through the scope."""

    def test_client_has_a_scope_memory_ceiling(self):
        """The ceiling must be a REAL, positive bound — never 0 (unlimited)."""
        from agent.lsp.client import LSPClient

        client = LSPClient(server_id="pyright", workspace_root="/tmp/x", command=["/bin/true"])
        ceiling = client._scope_memory_max_mb()
        assert ceiling > 0
        assert ceiling >= 64

    def test_client_ceiling_is_derived_from_the_shared_budget(self):
        """Never a second, independent memory number: the ceiling comes from
        ``hermes_cli.memory_budget``, not from a private constant."""
        from agent.lsp.client import LSPClient
        from agent.lsp.cgroup import lsp_scope_memory_max_bytes

        client = LSPClient(server_id="pyright", workspace_root="/tmp/x", command=["/bin/true"])
        derived = lsp_scope_memory_max_bytes(max_lsp_clients=2)
        if derived <= 0:
            pytest.skip("host RAM unknown on this host")
        assert client._scope_memory_max_mb() == derived // (1024 * 1024)

    def test_explicit_scope_ceiling_wins(self):
        from agent.lsp.client import LSPClient

        client = LSPClient(
            server_id="pyright", workspace_root="/tmp/x", command=["/bin/true"], scope_memory_max_mb=256
        )
        assert client._scope_memory_max_mb() == 256

    def test_budget_ceiling_never_exceeds_the_host_budget(self):
        """The derived ceiling must stay inside the host-wide budget."""
        from agent.lsp.cgroup import lsp_scope_memory_max_bytes

        host = 16 * 1024 * 1024 * 1024
        cap = lsp_scope_memory_max_bytes(host)
        assert 0 < cap <= host
        # ...and it must be a fraction of the host, not the whole host.
        assert cap < host

    def test_budget_ceiling_respects_an_explicit_configuration(self):
        from agent.lsp.cgroup import lsp_scope_memory_max_bytes

        host = 16 * 1024 * 1024 * 1024
        cap = lsp_scope_memory_max_bytes(host, configured_mb=512)
        assert cap == 512 * 1024 * 1024

    def test_budget_ceiling_is_zero_when_the_host_is_unknown(self):
        """Unknown host RAM must not invent a number."""
        from agent.lsp.cgroup import lsp_scope_memory_max_bytes

        assert lsp_scope_memory_max_bytes(None, configured_mb=0) == 0

    def test_manager_passes_the_scope_ceiling_to_the_client(self):
        """The configured ceiling must reach the client, or the bound is fiction."""
        from agent.lsp.manager import LSPService

        svc = LSPService(
            enabled=True, wait_mode="document", wait_timeout=5.0, install_strategy="auto",
            scope_memory_max_mb=256,
        )
        assert svc._scope_memory_max_mb == 256

    def test_manager_defaults_the_scope_ceiling_to_zero(self):
        from agent.lsp.manager import LSPService

        svc = LSPService(
            enabled=True, wait_mode="document", wait_timeout=5.0, install_strategy="auto",
        )
        assert svc._scope_memory_max_mb == 0

    def test_config_default_declares_a_scope_ceiling(self):
        """The shipped default must exist, or the scope would have no ceiling at all.

        The default is 0 = DERIVE from ``hermes_cli.memory_budget``. A literal
        MiB number here would be a SECOND, independent memory figure that can
        drift from the host's real budget — the trap this module exists to
        avoid. What must hold is that the key exists, is an int, and that the
        client turns it into a real, positive bound.
        """
        from agent.lsp.client import LSPClient
        from hermes_cli.config_defaults import DEFAULT_CONFIG

        lsp = DEFAULT_CONFIG.get("lsp")
        assert isinstance(lsp, dict)
        assert isinstance(lsp.get("scope_memory_max_mb"), int)
        # 0 means "derive", which is the shipped default on purpose.
        assert lsp["scope_memory_max_mb"] == 0
        # ...and the derived value is a real, positive bound.
        client = LSPClient(server_id="pyright", workspace_root="/tmp/x", command=["/bin/true"])
        assert client._scope_memory_max_mb() > 0


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="cgroup v2 is Linux-only")
class TestRealScope:
    """A real ``systemd-run --user --scope`` spawn, where the environment allows it."""

    def test_scoped_process_lands_outside_the_gateway_cgroup(self):
        """The whole point: the server must not be charged to the gateway."""
        if not C.shares_gateway_cgroup():
            pytest.skip("not running inside the gateway's cgroup")
        if not C._scope_available():
            pytest.skip("systemd-run --user --scope is unavailable here")

        argv = C.scoped_command(["/bin/sh", "-c", "cat /proc/self/cgroup"], "/tmp/lsp-scope-probe")
        assert argv is not None
        result = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
        gateway = C._gateway_unit_cgroup_path()
        assert gateway is not None
        assert gateway.rstrip("/") not in result.stdout.replace("\n", ""), (
            f"scoped process still in the gateway cgroup: {result.stdout!r}"
        )

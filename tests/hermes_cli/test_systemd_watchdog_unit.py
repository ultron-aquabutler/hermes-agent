"""Generated service behavior for the opt-in systemd watchdog."""

from __future__ import annotations

import pytest

from gateway.config import GatewayConfig
from hermes_cli import gateway as gateway_cli


@pytest.fixture(autouse=True)
def _isolated_python_resolution(monkeypatch):
    """Keep unit generation off the real Hermes home.

    ``generate_systemd_unit`` resolves the store python by reading
    ``<hermes home>/manifest.json``. Without a sandboxed HERMES_HOME that is the
    production home, which the test suite's home-io guard refuses. The symbol is
    imported INSIDE the generator, so patch its definition module.
    """
    import hermes_cli._launchers as launchers

    monkeypatch.setattr(
        launchers, "resolve_store_python", lambda *a, **k: "/usr/bin/python3", raising=False)


def test_positive_watchdog_config_generates_notify_unit(monkeypatch):
    monkeypatch.setattr(
        gateway_cli,
        "load_gateway_config",
        lambda: GatewayConfig.from_dict({"systemd_watchdog_seconds": 120}),
        raising=False,
    )

    unit = gateway_cli.generate_systemd_unit(system=False)

    assert "Type=notify" in unit
    assert "NotifyAccess=main" in unit
    assert "WatchdogSec=120s" in unit


def test_notify_unit_carries_a_generous_timeout_start_sec(monkeypatch):
    """Type=notify waits for READY=1 under TimeoutStartSec (systemd user-unit default 90s).

    This gateway's real startup budget is larger (startup watchdog allows 300s; MCP
    discovery alone waits 120s -- observed 2026-10-23: ready at +300s+). Without a
    generous TimeoutStartSec, systemd kills the gateway mid-boot and restart-loops it.
    """
    monkeypatch.setattr(
        gateway_cli,
        "load_gateway_config",
        lambda: GatewayConfig.from_dict({"systemd_watchdog_seconds": 180}),
        raising=False,
    )

    unit = gateway_cli.generate_systemd_unit(system=False)

    assert "TimeoutStartSec=" in unit
    start_sec = int(
        unit.split("TimeoutStartSec=", 1)[1].split("s", 1)[0].splitlines()[0].strip()
    )
    assert start_sec >= 300, (
        f"TimeoutStartSec={start_sec}s is below the gateway's ~300s startup budget"
    )
    assert start_sec >= 2 * 180, "must exceed the watchdog interval by a wide margin"


def test_timeout_start_sec_honours_the_env_override(monkeypatch):
    """HERMES_SYSTEMD_TIMEOUT_START_SEC must actually reach the generated unit.

    A host with a small state.db does not need the multi-minute default boot window, and
    an operator needs an escape hatch that does not require a code change.
    """
    monkeypatch.setattr(
        gateway_cli,
        "load_gateway_config",
        lambda: GatewayConfig.from_dict({"systemd_watchdog_seconds": 180}),
        raising=False,
    )
    monkeypatch.setenv("HERMES_SYSTEMD_TIMEOUT_START_SEC", "900")

    unit = gateway_cli.generate_systemd_unit(system=False)

    assert "TimeoutStartSec=900s" in unit


def test_timeout_start_sec_rejects_garbage(monkeypatch):
    """A bad override falls back to the derived default instead of emitting an invalid unit."""
    monkeypatch.setattr(
        gateway_cli,
        "load_gateway_config",
        lambda: GatewayConfig.from_dict({"systemd_watchdog_seconds": 180}),
        raising=False,
    )
    monkeypatch.setenv("HERMES_SYSTEMD_TIMEOUT_START_SEC", "not-a-number")

    unit = gateway_cli.generate_systemd_unit(system=False)

    expected = gateway_cli._derived_systemd_timeout_start_sec(
        gateway_cli.get_hermes_home()
    )
    assert f"TimeoutStartSec={expected}s" in unit
    assert "TimeoutStartSec=not-a-number" not in unit


def test_timeout_start_sec_scales_with_the_local_state_db_size(tmp_path, monkeypatch):
    """A big state.db must buy a bigger boot window.

    The unclean-exit integrity check is I/O bound on the DB file: a 3.1GB DB took 35-60
    minutes on this host's disk. A fixed TimeoutStartSec SIGKILLed the gateway mid-check
    (2026-10-24 21:11:46) -> re-dirtied the DB -> restart loop. The derived default must
    grow with the DB, so a big DB cannot be killed by a budget sized for a small one.
    """
    monkeypatch.setattr(
        gateway_cli,
        "load_gateway_config",
        lambda: GatewayConfig.from_dict({"systemd_watchdog_seconds": 180}),
        raising=False,
    )
    monkeypatch.delenv("HERMES_SYSTEMD_TIMEOUT_START_SEC", raising=False)

    small = gateway_cli._derived_systemd_timeout_start_sec(tmp_path)

    big_home = tmp_path / "big"
    big_home.mkdir()
    (big_home / "state.db").write_bytes(b"\0" * (gateway_cli._STATE_DB_LEASE_BYTES + 1))

    big = gateway_cli._derived_systemd_timeout_start_sec(big_home)

    assert big > small, (
        f"a larger state.db must buy a larger boot window ({big} <= {small})"
    )
    # One extra lease window per extra 512MB of DB.
    assert big - small == 900


def test_derived_timeout_start_sec_covers_the_startup_watchdog_budget(tmp_path):
    """The derived budget must exceed the startup watchdog's own worst case.

    A Type=notify unit killed before READY=1 is SIGKILLed and restarted in a loop, so
    TimeoutStartSec has to cover the watchdog budget the boot is racing against.
    """
    derived = gateway_cli._derived_systemd_timeout_start_sec(tmp_path)
    watchdog_budget = gateway_cli._STARTUP_WATCHDOG_BASE_TIMEOUT_S * (
        1 + gateway_cli._STARTUP_WATCHDOG_CPU_EXTENSIONS
    )
    assert derived > watchdog_budget


def test_derived_timeout_start_sec_is_sane_without_a_state_db(tmp_path):
    """A missing state.db must not produce a zero or absurd budget."""
    derived = gateway_cli._derived_systemd_timeout_start_sec(tmp_path / "absent")
    assert derived >= 2100
    assert derived < 100000






def test_system_unit_reads_watchdog_from_target_home(tmp_path, monkeypatch):
    caller_home = tmp_path / "caller"
    target_home = tmp_path / "target"
    caller_home.mkdir()
    target_home.mkdir()
    (caller_home / "config.yaml").write_text(
        "gateway:\n  systemd_watchdog_seconds: 0\n",
        encoding="utf-8",
    )
    (target_home / "config.yaml").write_text(
        "gateway:\n  systemd_watchdog_seconds: 75\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(caller_home))
    monkeypatch.setattr(
        gateway_cli,
        "_system_service_identity",
        lambda _user: ("service", "service", str(tmp_path / "account"), 1001),
    )
    monkeypatch.setattr(
        gateway_cli,
        "_hermes_home_for_target_user",
        lambda _home: str(target_home),
    )

    unit = gateway_cli.generate_systemd_unit(system=True, run_as_user="service")

    assert "Type=notify" in unit
    assert "WatchdogSec=75s" in unit



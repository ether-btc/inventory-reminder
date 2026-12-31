"""Service scope regression tests with patched systemctl calls."""
import importlib.util
import json
import os
import pwd
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sysinv = _load("sysinv_services", "system-inventory.py")
plugin = _load("plugin_services", "hermes_inventory_plugin.py")
SYSTEM = "sshd.service loaded active running SSH server\n"
USER = ("hermes.service loaded active running Hermes agent\n"
        "other.service loaded active running Other worker\n")


@pytest.fixture
def fake_run(monkeypatch):
    calls = []

    def install(system=(0, SYSTEM), user=(0, USER), machine=(0, USER)):
        def run(cmd, timeout=120, extra_env=None):
            assert cmd[0] == "systemctl"
            assert cmd[-5:] == ["list-units", "--type=service", "--state=running",
                                "--no-legend", "--plain"]
            calls.append((cmd, timeout, extra_env))
            if any(arg.startswith("--machine=") for arg in cmd):
                assert "--user" in cmd
                return machine
            return user if "--user" in cmd else system

        monkeypatch.setattr(sysinv, "run", run)
        return calls

    return install


def _inventory(services):
    inv = {key: {"available": False, "error": "fixture"} for key in (
        "repos", "skills", "tools", "providers", "plugins", "cron",
        "profiles", "apps", "models")}
    inv.update(services=services, generated_at="2026-12-31T12:00:00",
               host="fixture", generated_by="fixture")
    return inv


def test_user_units_via_session_bus(fake_run):
    calls = fake_run()
    result = sysinv.scan_services()
    assert result["count"] == 1
    assert result["running_total"] == 1
    assert result["user_running_total"] == 2
    assert result["user_scope_error"] is None
    assert [(u["name"], u["scope"]) for u in result["services"]] == [
        ("hermes.service", "user")]
    assert len(calls) == 2
    assert all(timeout == 60 for _, timeout, _ in calls)
    uid = os.getuid()
    assert calls[1][2] == {
        "XDG_RUNTIME_DIR": f"/run/user/{uid}",
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{uid}/bus",
    }


@pytest.mark.parametrize("missing_username", [False, True])
def test_machine_fallback(fake_run, monkeypatch, missing_username):
    def lookup(uid):
        if missing_username:
            raise KeyError(uid)
        return SimpleNamespace(pw_name="fixture-user")

    monkeypatch.setattr(pwd, "getpwuid", lookup)
    calls = fake_run(user=(1, "Cannot connect to bus"))
    result = sysinv.scan_services()
    assert result["count"] == 1
    assert result["services"][0]["scope"] == "user"
    assert result["user_scope_error"] is None
    username = str(os.getuid()) if missing_username else "fixture-user"
    assert len(calls) == 3
    assert f"--machine={username}@" in calls[2][0]
    assert calls[2][2] is None


@pytest.mark.parametrize("reason1,reason2", [("No session bus", "No user manager"), ("", "")])
def test_user_failure_keeps_system_units(fake_run, reason1, reason2):
    fake_run(system=(0, SYSTEM + USER), user=(1, reason1), machine=(2, reason2))
    result = sysinv.scan_services()
    assert result["available"] is True
    assert result["running_total"] == 3
    assert result["count"] == 1
    assert result["services"][0]["scope"] == "system"
    assert result["user_running_total"] == 0
    assert result["user_scope_error"] == (
        f"env: {reason1 or 'rc=1'} | machine: {reason2 or 'rc=2'}")


def test_system_failure_still_unavailable(fake_run):
    calls = fake_run(system=(1, "System manager unavailable"))
    result = sysinv.scan_services()
    assert result["available"] is False
    assert "System manager unavailable" in result["error"]
    assert len(calls) == 1


def test_same_name_in_both_scopes_is_not_deduplicated(fake_run):
    fake_run(system=(0, USER))
    result = sysinv.scan_services()
    assert result["count"] == 2
    assert [(u["name"], u["scope"]) for u in result["services"]] == [
        ("hermes.service", "system"), ("hermes.service", "user")]


def test_drift_uses_scope_and_accepts_legacy_snapshot(fake_run, tmp_path, monkeypatch, capsys):
    fake_run(system=(0, USER), user=(0, ""))
    old = _inventory(sysinv.scan_services())
    old["services"].pop("user_running_total", None)
    old["services"].pop("user_scope_error", None)
    for unit in old["services"]["services"]:
        unit.pop("scope", None)
    path = tmp_path / "inventory.json"
    path.write_text(json.dumps(old))
    monkeypatch.setattr(sysinv, "OUT_JSON", path)
    assert sysinv.cmd_check(_inventory(sysinv.scan_services())) == 0
    assert "NO DRIFT" in capsys.readouterr().out
    fake_run(system=(0, SYSTEM))
    assert sysinv.cmd_check(_inventory(sysinv.scan_services())) == 1
    output = capsys.readouterr().out
    assert "NEW-SERVICE: user:hermes.service" not in output
    assert "GONE-SERVICE: system:hermes.service" in output


@pytest.mark.parametrize("user_error", [False, True])
def test_markdown_and_both_summaries(fake_run, tmp_path, monkeypatch, capsys, user_error):
    fake_run(system=(0, USER),
             user=(1, "No session bus") if user_error else (0, USER),
             machine=(2, "No user manager"))
    inv = _inventory(sysinv.scan_services())
    monkeypatch.setattr(sysinv, "OUT_JSON", tmp_path / "inventory.json")
    monkeypatch.setattr(sysinv, "OUT_MD", tmp_path / "INVENTORY.md")
    sysinv.write_files(inv)
    md = sysinv.OUT_MD.read_text()
    count, total = (1, 2) if user_error else (2, 4)
    assert f"**{count} of {total} running services (system+user)** match." in md
    assert "| unit | scope | active | description |" in md
    assert "| `hermes.service` | system | active/running | Hermes agent |" in md
    if user_error:
        assert "User-scope scan unavailable: env: No session bus | machine: No user manager" in md
    else:
        assert "| `hermes.service` | user | active/running | Hermes agent |" in md
    assert sysinv.cmd_summary(inv) == 0
    summary = capsys.readouterr().out.strip()
    monkeypatch.setattr(plugin, "load_inventory", lambda: inv)
    assert plugin._summary_impl() == summary
    assert f"services {count}/{total}" in summary


def test_legacy_summary_and_unavailable_summary(monkeypatch, capsys):
    for services, expected in [
        ({"available": True, "count": 1, "running_total": 20}, "services 1/20"),
        ({"available": False, "error": "fixture"}, "services N/A"),
    ]:
        inv = _inventory(services)
        sysinv.cmd_summary(inv)
        summary = capsys.readouterr().out.strip()
        monkeypatch.setattr(plugin, "load_inventory", lambda: inv)
        assert plugin._summary_impl() == summary
        assert expected in summary


def test_drift_compares_user_scope_only_between_successful_user_scans(tmp_path, monkeypatch, capsys):
    def services(user_total=True, error=None, changed=False):
        result = {"available": True, "count": 2, "running_total": 1,
                  "services": [{"name": "new.service" if changed else "old.service"},
                               {"name": "user-new.service" if changed else "user-old.service",
                                "scope": "user"}]}
        if user_total:
            result["user_running_total"] = 1
        if error:
            result["user_scope_error"] = error
        return result

    path = tmp_path / "inventory.json"
    monkeypatch.setattr(sysinv, "OUT_JSON", path)
    for old_user, new_user, old_error, new_error in [
        (False, True, None, None), (True, False, None, None),
        (True, True, "failed", None), (True, True, None, "failed"),
        (True, True, None, None),
    ]:
        path.write_text(json.dumps(_inventory(services(old_user, old_error))))
        assert sysinv.cmd_check(_inventory(services(new_user, new_error, changed=True))) == 1
        output = capsys.readouterr().out
        assert "NEW-SERVICE: system:new.service" in output
        assert "GONE-SERVICE: system:old.service" in output
        compare_user = old_user and new_user and not old_error and not new_error
        assert ("NEW-SERVICE: user:user-new.service" in output) == compare_user
        assert ("GONE-SERVICE: user:user-old.service" in output) == compare_user


def test_failed_user_scope_is_explicit_in_both_summaries(monkeypatch, capsys):
    for available in (True, False):
        inv = _inventory({"available": available, "count": 1, "running_total": 2,
                          "user_running_total": 0, "user_scope_error": "No user manager"})
        assert sysinv.cmd_summary(inv) == 0
        summary = capsys.readouterr().out.strip()
        monkeypatch.setattr(plugin, "load_inventory", lambda: inv)
        assert plugin._summary_impl() == summary
        expected = "services 1/2" if available else "services N/A"
        assert summary.endswith(expected + " (user scope N/A)")

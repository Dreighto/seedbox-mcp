from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from seedbox_mcp.tools import nas_storage
from seedbox_mcp.tools.nas_storage import (
    _JOB_FAILED_MESSAGE_ID,
    _JOB_FINISHED_MESSAGE_ID,
    RESTIC_UNITS,
    nas_backup_health,
)


class _FakeProc:
    def __init__(self, returncode: int = 0, stdout: bytes = b"", stderr: bytes = b"") -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, self._stderr


def _systemd_ts(hours_ago: float) -> str:
    local_dt = (datetime.now(UTC) - timedelta(hours=hours_ago)).astimezone()
    return local_dt.strftime("%a %Y-%m-%d %H:%M:%S %Z")


def _props_stdout(**props: str) -> bytes:
    return ("\n".join(f"{k}={v}" for k, v in props.items()) + "\n").encode()


def _journal_finished(hours_ago: float, unit: str = "room-backup-nas-copy.service") -> bytes:
    ts = datetime.now(UTC) - timedelta(hours=hours_ago)
    entry = {
        "MESSAGE_ID": _JOB_FINISHED_MESSAGE_ID,
        "__REALTIME_TIMESTAMP": str(int(ts.timestamp() * 1_000_000)),
        "JOB_RESULT": "done",
        "MESSAGE": f"Finished {unit} - Nightly backup.",
    }
    return (json.dumps(entry) + "\n").encode()


def _journal_failed(hours_ago: float, unit: str = "room-backup-nas-copy.service") -> bytes:
    ts = datetime.now(UTC) - timedelta(hours=hours_ago)
    entry = {
        "MESSAGE_ID": _JOB_FAILED_MESSAGE_ID,
        "__REALTIME_TIMESTAMP": str(int(ts.timestamp() * 1_000_000)),
        "JOB_RESULT": "failed",
        "MESSAGE": f"Failed to start {unit} - Nightly backup.",
    }
    return (json.dumps(entry) + "\n").encode()


def _stub_subprocess(
    monkeypatch: pytest.MonkeyPatch,
    systemctl_by_unit: dict[str, _FakeProc | Exception],
    journal_by_unit: dict[str, _FakeProc | Exception] | None = None,
) -> list[tuple[tuple[str, ...], dict[str, str] | None]]:
    calls: list[tuple[tuple[str, ...], dict[str, str] | None]] = []

    async def fake_exec(*args: Any, **kwargs: Any) -> _FakeProc:
        cmd = tuple(str(a) for a in args)
        calls.append((cmd, kwargs.get("env")))
        if cmd[0] == "systemctl":
            unit = cmd[3]
            outcome = systemctl_by_unit[unit]
        elif cmd[0] == "journalctl":
            unit = cmd[3]
            outcome = (journal_by_unit or {}).get(unit, _FakeProc(0, b"", b""))
        else:
            raise AssertionError(f"unexpected subprocess: {cmd}")
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return calls


def test_restic_units_match_the_two_user_backup_jobs() -> None:
    assert RESTIC_UNITS == {
        "ssd_nightly": {"unit": "room-backup-ssd.service", "stale_after_hours": 30},
        "nas_copy": {"unit": "room-backup-nas-copy.service", "stale_after_hours": 30},
    }


@pytest.mark.asyncio
async def test_healthy_backups_query_user_manager_with_xdg_runtime_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(os, "getuid", lambda: 1234)

    ok_props = _props_stdout(
        LoadState="loaded",
        ActiveState="inactive",
        Result="success",
        ExecMainStatus="0",
        ExecMainExitTimestamp=_systemd_ts(2.0),
    )
    calls = _stub_subprocess(
        monkeypatch,
        {
            "room-backup-ssd.service": _FakeProc(0, ok_props),
            "room-backup-nas-copy.service": _FakeProc(0, ok_props),
        },
    )

    resp = await nas_backup_health()
    assert resp["ok"] is True
    assert resp["data"]["overall_ok"] is True
    backups = resp["data"]["backups"]
    assert set(backups.keys()) == {"ssd_nightly", "nas_copy"}
    assert backups["ssd_nightly"]["status"] == "ok"
    assert backups["nas_copy"]["status"] == "ok"

    assert len(calls) == 2
    for cmd, env in calls:
        assert cmd[:3] == ("systemctl", "--user", "show")
        assert env is not None
        assert env["XDG_RUNTIME_DIR"] == "/run/user/1234"


@pytest.mark.asyncio
async def test_journal_fallback_after_reboot_uses_user_journal_with_xdg_runtime_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(os, "getuid", lambda: 1234)

    empty_exit = _props_stdout(
        LoadState="loaded",
        ActiveState="inactive",
        Result="success",
        ExecMainStatus="0",
        ExecMainExitTimestamp="",
    )
    calls = _stub_subprocess(
        monkeypatch,
        {
            "room-backup-ssd.service": _FakeProc(0, empty_exit),
            "room-backup-nas-copy.service": _FakeProc(0, empty_exit),
        },
        {
            "room-backup-ssd.service": _FakeProc(0, _journal_finished(3.0, "room-backup-ssd.service")),
            "room-backup-nas-copy.service": _FakeProc(0, _journal_finished(2.0, "room-backup-nas-copy.service")),
        },
    )

    resp = await nas_backup_health()
    assert resp["data"]["overall_ok"] is True
    assert resp["data"]["backups"]["ssd_nightly"]["status"] == "ok"
    assert resp["data"]["backups"]["nas_copy"]["status"] == "ok"

    journal_calls = [(cmd, env) for cmd, env in calls if cmd[0] == "journalctl"]
    assert len(journal_calls) == 2
    for cmd, env in journal_calls:
        assert cmd[:3] == ("journalctl", "--user", "-u")
        assert f"MESSAGE_ID={_JOB_FINISHED_MESSAGE_ID}" in cmd
        assert f"MESSAGE_ID={_JOB_FAILED_MESSAGE_ID}" in cmd
        assert env is not None
        assert env["XDG_RUNTIME_DIR"] == "/run/user/1234"


@pytest.mark.asyncio
async def test_journal_fallback_reports_failed_when_failure_is_newer_than_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_exit = _props_stdout(
        LoadState="loaded",
        ActiveState="inactive",
        Result="success",
        ExecMainStatus="0",
        ExecMainExitTimestamp="",
    )
    _stub_subprocess(
        monkeypatch,
        {
            "room-backup-ssd.service": _FakeProc(0, empty_exit),
            "room-backup-nas-copy.service": _FakeProc(0, empty_exit),
        },
        {
            "room-backup-ssd.service": _FakeProc(0, _journal_finished(3.0, "room-backup-ssd.service")),
            "room-backup-nas-copy.service": _FakeProc(
                0,
                _journal_finished(4.0, "room-backup-nas-copy.service")
                + _journal_failed(1.0, "room-backup-nas-copy.service"),
            ),
        },
    )

    resp = await nas_backup_health()
    assert resp["data"]["overall_ok"] is False
    assert resp["data"]["backups"]["ssd_nightly"]["status"] == "ok"
    assert resp["data"]["backups"]["nas_copy"]["status"] == "failed"
    assert resp["data"]["backups"]["nas_copy"]["last_result"] == "failed"


@pytest.mark.asyncio
async def test_journal_fallback_reports_ok_when_success_is_newer_than_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_exit = _props_stdout(
        LoadState="loaded",
        ActiveState="inactive",
        Result="success",
        ExecMainStatus="0",
        ExecMainExitTimestamp="",
    )
    _stub_subprocess(
        monkeypatch,
        {
            "room-backup-ssd.service": _FakeProc(0, empty_exit),
            "room-backup-nas-copy.service": _FakeProc(0, empty_exit),
        },
        {
            "room-backup-ssd.service": _FakeProc(0, _journal_finished(3.0, "room-backup-ssd.service")),
            "room-backup-nas-copy.service": _FakeProc(
                0,
                _journal_failed(2.0, "room-backup-nas-copy.service")
                + _journal_finished(1.0, "room-backup-nas-copy.service"),
            ),
        },
    )

    resp = await nas_backup_health()
    assert resp["data"]["overall_ok"] is True
    assert resp["data"]["backups"]["ssd_nightly"]["status"] == "ok"
    assert resp["data"]["backups"]["nas_copy"]["status"] == "ok"
    assert resp["data"]["backups"]["nas_copy"]["last_result"] == "success"


@pytest.mark.asyncio
async def test_unreadable_unit_is_unknown_not_ok_even_with_recent_journal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    not_found = _props_stdout(
        LoadState="not-found",
        ActiveState="inactive",
        Result="success",
        ExecMainStatus="0",
        ExecMainExitTimestamp="",
    )
    no_bus = _FakeProc(1, b"", b"Failed to connect to bus: No medium found\n")
    calls = _stub_subprocess(
        monkeypatch,
        {
            "room-backup-ssd.service": no_bus,
            "room-backup-nas-copy.service": _FakeProc(0, not_found),
        },
        {
            "room-backup-ssd.service": _FakeProc(0, _journal_finished(1.0, "room-backup-ssd.service")),
            "room-backup-nas-copy.service": _FakeProc(0, _journal_finished(1.0, "room-backup-nas-copy.service")),
        },
    )

    resp = await nas_backup_health()
    assert resp["data"]["overall_ok"] is False
    backups = resp["data"]["backups"]
    assert backups["ssd_nightly"]["status"] == "unknown"
    assert "Failed to connect to bus" in backups["ssd_nightly"]["error"]
    assert backups["nas_copy"]["status"] == "unknown"
    assert "not-found" in backups["nas_copy"]["error"]
    # Must not fall back to the journal when systemd could not read a loaded unit.
    assert [cmd for cmd, _ in calls if cmd[0] == "journalctl"] == []


@pytest.mark.asyncio
async def test_timeout_or_empty_systemctl_output_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_subprocess(
        monkeypatch,
        {
            "room-backup-ssd.service": TimeoutError(),
            "room-backup-nas-copy.service": _FakeProc(0, b""),
        },
    )

    resp = await nas_backup_health()
    assert resp["data"]["overall_ok"] is False
    assert resp["data"]["backups"]["ssd_nightly"]["status"] == "unknown"
    assert resp["data"]["backups"]["nas_copy"]["status"] == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result_prop", "exit_ts", "journal_stdout"),
    [
        ("success", "", b""),
        ("exit-code", _systemd_ts(24.0), b""),
        ("success", "", _journal_failed(24.0, "room-backup-nas-copy.service")),
    ],
    ids=["first_run_in_progress", "prior_run_failed_in_systemd", "prior_run_failed_in_journal"],
)
async def test_activating_run_in_progress_is_running_not_failed(
    monkeypatch: pytest.MonkeyPatch,
    result_prop: str,
    exit_ts: str,
    journal_stdout: bytes,
) -> None:
    ok_props = _props_stdout(
        LoadState="loaded",
        ActiveState="inactive",
        Result="success",
        ExecMainStatus="0",
        ExecMainExitTimestamp=_systemd_ts(1.0),
    )
    activating_props = _props_stdout(
        LoadState="loaded",
        ActiveState="activating",
        Result=result_prop,
        ExecMainStatus="0",
        ExecMainExitTimestamp=exit_ts,
    )
    _stub_subprocess(
        monkeypatch,
        {
            "room-backup-ssd.service": _FakeProc(0, ok_props),
            "room-backup-nas-copy.service": _FakeProc(0, activating_props),
        },
        {
            "room-backup-nas-copy.service": _FakeProc(0, journal_stdout),
        },
    )

    resp = await nas_backup_health()
    assert resp["data"]["overall_ok"] is True
    assert resp["data"]["backups"]["ssd_nightly"]["status"] == "ok"
    assert resp["data"]["backups"]["nas_copy"]["status"] == "running"


@pytest.mark.asyncio
async def test_stale_and_failed_units_mark_overall_not_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stale_props = _props_stdout(
        LoadState="loaded",
        ActiveState="inactive",
        Result="success",
        ExecMainStatus="0",
        ExecMainExitTimestamp=_systemd_ts(35.0),
    )
    failed_props = _props_stdout(
        LoadState="loaded",
        ActiveState="failed",
        Result="exit-code",
        ExecMainStatus="1",
        ExecMainExitTimestamp=_systemd_ts(1.0),
    )
    _stub_subprocess(
        monkeypatch,
        {
            "room-backup-ssd.service": _FakeProc(0, stale_props),
            "room-backup-nas-copy.service": _FakeProc(0, failed_props),
        },
    )

    resp = await nas_backup_health()
    assert resp["data"]["overall_ok"] is False
    assert resp["data"]["backups"]["ssd_nightly"]["status"] == "stale"
    assert resp["data"]["backups"]["nas_copy"]["status"] == "failed"


@pytest.mark.asyncio
async def test_failed_active_state_without_exit_timestamp_stays_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ok_props = _props_stdout(
        LoadState="loaded",
        ActiveState="inactive",
        Result="success",
        ExecMainStatus="0",
        ExecMainExitTimestamp=_systemd_ts(1.0),
    )
    failed_no_exit = _props_stdout(
        LoadState="loaded",
        ActiveState="failed",
        Result="start-limit-hit",
        ExecMainStatus="0",
        ExecMainExitTimestamp="",
    )
    _stub_subprocess(
        monkeypatch,
        {
            "room-backup-ssd.service": _FakeProc(0, ok_props),
            "room-backup-nas-copy.service": _FakeProc(0, failed_no_exit),
        },
        {
            "room-backup-nas-copy.service": _FakeProc(0, _journal_finished(2.0, "room-backup-nas-copy.service")),
        },
    )

    resp = await nas_backup_health()
    assert resp["data"]["overall_ok"] is False
    assert resp["data"]["backups"]["nas_copy"]["status"] == "failed"
    assert resp["data"]["backups"]["nas_copy"]["last_result"] == "start-limit-hit"


@pytest.mark.asyncio
async def test_loaded_unit_with_no_exit_and_empty_journal_is_never_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    never_ran = _props_stdout(
        LoadState="loaded",
        ActiveState="inactive",
        Result="success",
        ExecMainStatus="0",
        ExecMainExitTimestamp="",
    )
    _stub_subprocess(
        monkeypatch,
        {
            "room-backup-ssd.service": _FakeProc(0, never_ran),
            "room-backup-nas-copy.service": _FakeProc(0, never_ran),
        },
        {
            "room-backup-ssd.service": _FakeProc(0, b""),
            "room-backup-nas-copy.service": _FakeProc(0, b""),
        },
    )

    resp = await nas_backup_health()
    assert resp["data"]["overall_ok"] is False
    assert resp["data"]["backups"]["ssd_nightly"]["status"] == "never_run"
    assert resp["data"]["backups"]["ssd_nightly"]["last_result"] == "unknown"
    assert resp["data"]["backups"]["nas_copy"]["status"] == "never_run"


def test_user_systemd_env_sets_default_and_preserves_existing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "getuid", lambda: 2020)

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    assert nas_storage._user_systemd_env()["XDG_RUNTIME_DIR"] == "/run/user/2020"

    monkeypatch.setenv("XDG_RUNTIME_DIR", "")
    assert nas_storage._user_systemd_env()["XDG_RUNTIME_DIR"] == "/run/user/2020"

    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/9999")
    assert nas_storage._user_systemd_env()["XDG_RUNTIME_DIR"] == "/run/user/9999"

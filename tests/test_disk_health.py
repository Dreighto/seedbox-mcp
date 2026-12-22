from __future__ import annotations

import json
from typing import Any

import pytest

from seedbox_mcp.runtime import Services
from seedbox_mcp.tools import host_health

HEALTHY_SDA = {
    "device": {"name": "/dev/sda"},
    "smart_status": {"passed": True},
    "ata_smart_attributes": {"table": [{"id": 5, "raw": {"value": 0}}]},
}


def _nas(monkeypatch: pytest.MonkeyPatch, smart_read: tuple[int, str, str]) -> None:
    async def fake(_services: Services, command: str, timeout: float = 30.0) -> tuple[int, str, str]:
        return (0, "/dev/sda\n/dev/sdb\n", "") if "--scan" in command else smart_read

    monkeypatch.setattr(host_health, "_run_on_nas", fake)


def _verdicts(result: dict[str, Any]) -> dict[str, str]:
    return {disk["device"]: disk["verdict"] for disk in result["data"]["disks"]}


@pytest.mark.asyncio
async def test_disk_health_is_unknown_when_the_smart_read_times_out(
    services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    _nas(monkeypatch, (124, "", "timeout"))
    result = await host_health.nas_disk_health(services)
    assert result["data"]["overall"] == "unknown"
    assert _verdicts(result) == {"/dev/sda": "unknown", "/dev/sdb": "unknown"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sdb",
    [
        '{"device": {"name": "/dev/s',
        # smartctl -j on a disk it can't open: valid JSON that doesn't even name the disk.
        json.dumps({"smartctl": {"exit_status": 2}}),
        # The disk passes its own check, but its counters or health log could not be read.
        json.dumps({"device": {"name": "/dev/sdb", "protocol": "ATA"}, "smart_status": {"passed": True}}),
        json.dumps({"device": {"name": "/dev/sdb", "protocol": "NVMe"}, "smart_status": {"passed": True}}),
    ],
    ids=["truncated", "open_failed", "ata_counters_unread", "nvme_log_unread"],
)
async def test_disk_health_names_the_one_disk_it_could_not_read(
    services: Services, monkeypatch: pytest.MonkeyPatch, sdb: str
) -> None:
    _nas(monkeypatch, (2, f"===DEV===\n{json.dumps(HEALTHY_SDA)}\n===DEV===\n{sdb}\n", ""))
    result = await host_health.nas_disk_health(services)
    assert result["data"]["overall"] == "unknown"
    assert _verdicts(result) == {"/dev/sda": "ok", "/dev/sdb": "unknown"}


@pytest.mark.asyncio
async def test_disk_health_ignores_the_exit_code_when_every_disk_was_read(
    services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    # smartctl exits non-zero for old logged errors (bits 5-7) on a disk it read fine.
    # A SAS disk reports a self-assessment but no ATA attribute table.
    sas = {"device": {"name": "/dev/sdb", "protocol": "SCSI"}, "smart_status": {"passed": True}}
    _nas(monkeypatch, (64, f"===DEV===\n{json.dumps(HEALTHY_SDA)}\n===DEV===\n{json.dumps(sas)}\n", ""))
    result = await host_health.nas_disk_health(services)
    assert result["data"]["overall"] == "ok"
    assert _verdicts(result) == {"/dev/sda": "ok", "/dev/sdb": "ok"}


@pytest.mark.asyncio
async def test_disk_health_replace_now_outranks_an_unread_disk(
    services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing = {**HEALTHY_SDA, "smart_status": {"passed": False}}
    _nas(monkeypatch, (2, f"===DEV===\n{json.dumps(failing)}\n===DEV===\n", ""))
    result = await host_health.nas_disk_health(services)
    assert result["data"]["overall"] == "replace_now"
    assert _verdicts(result) == {"/dev/sda": "replace_now", "/dev/sdb": "unknown"}

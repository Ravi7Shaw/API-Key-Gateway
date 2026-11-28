"""quotesctl drives the same admin API. Secrets go to a 0600 file, not the command line (design 6.7)."""

import os
import stat
from pathlib import Path

import pytest
from conftest import ADMIN_TOKEN, Cluster
from typer.testing import CliRunner

from quotes_api.cli import app

runner = CliRunner()


def test_cli_creates_an_org_and_writes_the_key_to_a_private_file(
    cluster: Cluster, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUOTESCTL_API_URL", cluster.url(0))
    monkeypatch.setenv("QUOTESCTL_ADMIN_TOKEN", ADMIN_TOKEN)
    created = runner.invoke(app, ["org", "create", "CLI Co", "--plan", "pro", "--json"])
    assert created.exit_code == 0, created.output
    id_line = next(line for line in created.output.splitlines() if '"id"' in line)
    org_id = id_line.split(":", 1)[1].strip().strip('",')

    target = tmp_path / "key.txt"
    issued = runner.invoke(app, ["key", "create", "--org", org_id, "--label", "cli", "--out", str(target)])
    assert issued.exit_code == 0, issued.output
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    secret = target.read_text(encoding="utf-8").strip()
    assert secret.startswith("qk_")
    assert ADMIN_TOKEN not in issued.output and secret not in issued.output

    usage = runner.invoke(app, ["usage", "show", "--org", org_id, "--json"])
    assert usage.exit_code == 0 and '"used": 0' in usage.output


def test_cli_refuses_a_token_on_the_command_line(cluster: Cluster, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QUOTESCTL_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("QUOTESCTL_API_URL", cluster.url(0))
    result = runner.invoke(app, ["org", "show", "org_missing"])
    assert result.exit_code == 2
    assert "never taken from the command line" in result.output


def test_cli_reports_unreachable_service_with_its_own_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QUOTESCTL_API_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("QUOTESCTL_ADMIN_TOKEN", ADMIN_TOKEN)
    result = runner.invoke(app, ["org", "show", "org_x"])
    assert result.exit_code == 3


def test_wait_tcp_gives_up_on_a_closed_port_with_exit_code_one() -> None:
    result = CliRunner().invoke(app, ["wait-tcp", "127.0.0.1", "9", "--timeout", "3"])
    assert result.exit_code == 1
    assert "did not accept connections" in result.output

"""The command line in both modes, run as a person would run it, against a live cluster (design 4.5)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import httpx
from conftest import ADMIN_TOKEN, Cluster, new_org

CLI = Path(__file__).resolve().parents[1] / "client" / "quotes_cli.py"


def _run(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CLI), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )


def _env(cluster: Cluster, config_dir: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("QUOTES_")}
    env.update(
        {
            "QUOTES_WEBSITE_URL": cluster.url(0),
            "QUOTES_ADMIN_CREDENTIAL": ADMIN_TOKEN,
            "HOME": str(config_dir.parent),
        }
    )
    return env


def test_admin_mode_creates_lists_and_deletes_keys(
    cluster: Cluster, admin: httpx.Client, tmp_path: Path
) -> None:
    env = _env(cluster, tmp_path / "home")
    org = new_org(admin, "pro", "CLI admin org")

    created = _run(["admin", "create-key", org, "--label", "cli-one", "--ttl", "1h"], env)
    assert created.returncode == 0, created.stderr
    secret = re.search(r"qk_[a-z0-9]{12}\.[A-Za-z0-9_-]{43}", created.stdout)
    assert secret is not None, "the key is printed once, for the customer"
    key_id = secret.group(0)[len("qk_") :].split(".")[0]
    assert "expires at:" in created.stdout

    summary = _run(["admin", "summary"], env)
    assert summary.returncode == 0 and "live keys:" in summary.stdout

    listing = _run(["admin", "customers", "--limit", "500"], env)
    assert listing.returncode == 0 and "CLI admin org" in listing.stdout
    assert key_id in listing.stdout and "expires in" in listing.stdout

    no_choice = _run(["admin", "delete-key", key_id], env)
    assert no_choice.returncode == 1 and "choose one" in no_choice.stderr, (
        "no question is asked; the flag decides"
    )

    replaced = _run(["admin", "delete-key", key_id, "--replace", "--overlap", "300"], env)
    assert replaced.returncode == 0 and "replacement requested" in replaced.stdout

    bad_overlap = _run(["admin", "delete-key", key_id, "--replace", "--overlap", "5"], env)
    assert bad_overlap.returncode == 1 and "between 300 and 3600" in bad_overlap.stderr

    second = _run(["admin", "create-key", org, "--label", "cli-two", "--ttl", "none"], env)
    second_id = re.search(r"key id:\s+(\S+)", second.stdout)
    assert second_id is not None
    revoked = _run(["admin", "delete-key", second_id.group(1), "--revoke"], env)
    assert revoked.returncode == 0 and "stops working now" in revoked.stdout


def test_developer_mode_sets_up_then_quotes_checks_renews_and_reports(
    cluster: Cluster, admin: httpx.Client, tmp_path: Path
) -> None:
    env = _env(cluster, tmp_path / "home")
    config_dir = tmp_path / "dev-config"
    org = new_org(admin, "pro", "CLI developer org")
    created = _run(["admin", "create-key", org, "--label", "dev", "--ttl", "1h"], env)
    key = re.search(r"qk_[a-z0-9]{12}\.[A-Za-z0-9_-]{43}", created.stdout)
    assert key is not None

    setup = _run(
        [
            "dev",
            "setup",
            "--api-key",
            key.group(0),
            "--config-dir",
            str(config_dir),
            "--website",
            cluster.url(0),
        ],
        env,
    )
    assert setup.returncode == 0, setup.stdout + setup.stderr
    assert "All 9 checks passed" in setup.stdout

    dev = ["dev", "--config-dir", str(config_dir)]
    status = _run([*dev, "status"], env)
    assert status.returncode == 0 and "key state:   active" in status.stdout
    assert "expires at:" in status.stdout and "never" not in status.stdout

    quote = _run([*dev, "quote"], env)
    assert quote.returncode == 0 and "request id:" in quote.stdout

    usage = _run([*dev, "usage"], env)
    assert usage.returncode == 0 and "paise" in usage.stdout and "remaining:" in usage.stdout

    before = json.loads((config_dir / "config.json").read_text())["api_key"]
    rotated = _run([*dev, "rotate"], env)
    assert rotated.returncode == 0 and "rotated" in rotated.stdout
    after = json.loads((config_dir / "config.json").read_text())["api_key"]
    assert after != before, "the new key is saved, and the secret is never printed"
    assert before not in rotated.stdout and after not in rotated.stdout


def test_developer_mode_without_a_saved_key_says_what_to_do(cluster: Cluster, tmp_path: Path) -> None:
    env = _env(cluster, tmp_path / "home")
    result = _run(["dev", "--config-dir", str(tmp_path / "empty"), "status"], env)
    assert result.returncode == 1 and "Run setup.py" in result.stderr


def test_admin_mode_refuses_a_wrong_credential_in_plain_words(cluster: Cluster, tmp_path: Path) -> None:
    env = _env(cluster, tmp_path / "home")
    env["QUOTES_ADMIN_CREDENTIAL"] = "qop_not-the-right-one"
    result = _run(["admin", "summary"], env)
    assert result.returncode == 1 and "refused" in result.stderr

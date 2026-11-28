"""quotesctl: operator command line. It calls the same admin API as every other client (design 6.7)."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Annotated, Any

import httpx
import typer
import uvicorn
from websockets.sync.client import connect
from websockets.typing import Subprotocol

from quotes_api.config import load_settings
from quotes_api.seed import migrator_url, run_seed

app = typer.Typer(no_args_is_help=True, help="Operate the quotes API access control service.")
org_app = typer.Typer(no_args_is_help=True, help="Organisations.")
plan_app = typer.Typer(no_args_is_help=True, help="Plans.")
key_app = typer.Typer(no_args_is_help=True, help="API keys.")
usage_app = typer.Typer(no_args_is_help=True, help="Usage.")
abuse_app = typer.Typer(no_args_is_help=True, help="Abuse warnings and blocks.")
app.add_typer(org_app, name="org")
app.add_typer(plan_app, name="plan")
app.add_typer(key_app, name="key")
app.add_typer(usage_app, name="usage")
app.add_typer(abuse_app, name="abuse")

EXIT_REFUSED = 1
EXIT_UNREACHABLE = 3


def _api_url() -> str:
    return os.environ.get("QUOTESCTL_API_URL", "http://127.0.0.1:8000").rstrip("/")


def _token(token_file: Path | None) -> str:
    if token_file is not None:
        return token_file.read_text(encoding="utf-8").strip()
    token = os.environ.get("QUOTESCTL_ADMIN_TOKEN", "")
    if not token:
        typer.echo(
            "Set QUOTESCTL_ADMIN_TOKEN or pass --token-file. The token is never taken from the command line.",
            err=True,
        )
        raise typer.Exit(code=2)
    return token


def _call(
    method: str,
    path: str,
    token_file: Path | None,
    body: dict[str, Any] | None = None,
    params: dict[str, str] | None = None,
) -> Any:
    headers = {"X-Admin-Token": _token(token_file)}
    try:
        response = httpx.request(
            method, f"{_api_url()}{path}", headers=headers, json=body, params=params, timeout=30
        )
    except httpx.HTTPError as exc:
        typer.echo(f"The service cannot be reached at {_api_url()}: {exc}", err=True)
        raise typer.Exit(code=EXIT_UNREACHABLE) from exc
    if response.status_code >= 400:
        typer.echo(f"Refused ({response.status_code}): {response.text}", err=True)
        raise typer.Exit(code=EXIT_REFUSED)
    return response.json()


def _emit(data: Any, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(data, indent=2, sort_keys=True))
        return
    if isinstance(data, dict):
        for key, value in data.items():
            typer.echo(f"{key}: {value}")
    else:
        typer.echo(str(data))


TokenFile = typer.Option(None, "--token-file", help="File holding the admin token.")
AsJson = typer.Option(False, "--json", help="Print the raw JSON response.")


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8000, workers: int = 1) -> None:
    """Run one API process. Run several behind a load balancer for production."""
    uvicorn.run(
        "quotes_api.app:create_app",
        factory=True,
        host=host,
        port=port,
        workers=workers,
        timeout_graceful_shutdown=25,
        ws_ping_interval=20,
        ws_ping_timeout=20,
    )


@app.command("wait-tcp")
def wait_tcp(
    host: str, port: int, timeout: int = typer.Option(120, "--timeout", help="seconds to wait")
) -> None:
    """Wait until a TCP port accepts connections. Used before migrations on a separate database node."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=3):
                typer.echo(f"{host}:{port} is accepting connections")
                return
        except OSError:
            time.sleep(2)
    typer.echo(f"{host}:{port} did not accept connections within {timeout} seconds", err=True)
    raise typer.Exit(code=1)


@app.command()
def migrate() -> None:
    """Apply database migrations with the migration role from Vault. Run once at deploy time."""
    settings = load_settings()
    url = asyncio.run(migrator_url(settings))
    env = {**os.environ, "DATABASE_URL": url.render_as_string(hide_password=False)}
    result = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=False, env=env)
    raise typer.Exit(code=result.returncode)


@app.command()
def seed(demo: bool = typer.Option(False, "--demo", help="Also create five demo organisations.")) -> None:
    """Load the plan catalogue. Demo data is refused in production."""
    settings = load_settings()
    if demo and settings.environment == "production":
        typer.echo("Demo data is refused in the production configuration.", err=True)
        raise typer.Exit(code=2)
    report = asyncio.run(run_seed(settings, demo=demo))
    _emit(report, as_json=False)


@org_app.command("create")
def org_create(
    name: str,
    plan: Annotated[str, typer.Option("--plan")],
    token_file: Path | None = TokenFile,
    as_json: bool = AsJson,
) -> None:
    """Create an organisation on a plan."""
    _emit(_call("POST", "/admin/orgs", token_file, {"name": name, "plan": plan}), as_json)


@org_app.command("show")
def org_show(org_id: str, token_file: Path | None = TokenFile, as_json: bool = AsJson) -> None:
    """Show an organisation, its plan, usage this period and block state."""
    _emit(_call("GET", f"/admin/orgs/{org_id}", token_file), as_json)


@org_app.command("unblock")
def org_unblock(org_id: str, token_file: Path | None = TokenFile, as_json: bool = AsJson) -> None:
    """Lift an active abuse block early."""
    _emit(_call("POST", f"/admin/orgs/{org_id}/unblock", token_file), as_json)


@plan_app.command("set")
def plan_set(
    org_id: str,
    plan: str,
    confirm_over_quota: Annotated[bool, typer.Option("--confirm-over-quota")] = False,
    token_file: Path | None = TokenFile,
    as_json: bool = AsJson,
) -> None:
    """Change an organisation's plan. Takes effect on the next request."""
    body = {"plan": plan, "confirm_over_quota": confirm_over_quota}
    _emit(_call("PUT", f"/admin/orgs/{org_id}/plan", token_file, body), as_json)


@key_app.command("create")
def key_create(
    org: Annotated[str | None, typer.Option("--org", help="Existing organisation id.")] = None,
    org_name: Annotated[str | None, typer.Option("--org-name", help="Create the organisation first.")] = None,
    plan: Annotated[str | None, typer.Option("--plan", help="Plan for a new organisation.")] = None,
    label: Annotated[str, typer.Option("--label")] = "",
    out: Annotated[Path | None, typer.Option("--out", help="Write the key to this file (mode 0600).")] = None,
    token_file: Path | None = TokenFile,
    as_json: bool = AsJson,
) -> None:
    """Register a key. The secret is shown once, or written to --out with mode 0600."""
    body: dict[str, Any] = {"label": label, "org_id": org, "org_name": org_name, "plan": plan}
    data = _call("POST", "/admin/keys", token_file, {k: v for k, v in body.items() if v is not None})
    api_key = data.pop("api_key")
    if out is not None:
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(api_key + "\n")
        data["written_to"] = str(out)
        _emit(data, as_json)
        return
    data["api_key"] = api_key
    _emit(data, as_json)
    if not as_json:
        typer.echo("This secret is shown once. Store it now.", err=True)


@key_app.command("list")
def key_list(
    org: str = typer.Option(..., "--org"), token_file: Path | None = TokenFile, as_json: bool = AsJson
) -> None:
    """List an organisation's keys. Secrets are never shown."""
    _emit(_call("GET", "/admin/keys", token_file, params={"org_id": org}), as_json)


@key_app.command("rotate")
def key_rotate(
    key_id: str,
    out: Annotated[Path | None, typer.Option("--out")] = None,
    token_file: Path | None = TokenFile,
    as_json: bool = AsJson,
) -> None:
    """Issue a successor. The old key keeps working until its overlap ends."""
    data = _call("POST", f"/admin/keys/{key_id}/rotate", token_file)
    api_key = data.pop("api_key")
    if out is not None:
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(api_key + "\n")
        data["written_to"] = str(out)
        _emit(data, as_json)
        return
    data["api_key"] = api_key
    _emit(data, as_json)


@key_app.command("revoke")
def key_revoke(
    key_id: str,
    scope: Annotated[str, typer.Option("--scope", help="lineage or key")] = "lineage",
    token_file: Path | None = TokenFile,
    as_json: bool = AsJson,
) -> None:
    """Revoke a key, or its whole lineage. Takes effect on the next request."""
    _emit(_call("POST", f"/admin/keys/{key_id}/revoke", token_file, {"scope": scope}), as_json)


@usage_app.command("show")
def usage_show(
    org: Annotated[str, typer.Option("--org")],
    from_: Annotated[str | None, typer.Option("--from")] = None,
    to: Annotated[str | None, typer.Option("--to")] = None,
    granularity: Annotated[str, typer.Option("--granularity")] = "day",
    token_file: Path | None = TokenFile,
    as_json: bool = AsJson,
) -> None:
    """Usage over time and what is left this month."""
    params = {"org_id": org, "granularity": granularity}
    if from_:
        params["from"] = from_
    if to:
        params["to"] = to
    _emit(_call("GET", "/usage", token_file, params=params), as_json)


@usage_app.command("watch")
def usage_watch(org: str = typer.Option(..., "--org"), token_file: Path | None = TokenFile) -> None:
    """Print each usage update as it arrives. Reconnects read GET /usage first."""
    ticket = _call("POST", "/v1/usage/stream-ticket", token_file, params={"org_id": org})["ticket"]
    ws_url = _api_url().replace("http", "ws", 1) + "/v1/usage/stream"
    with connect(ws_url, subprotocols=[Subprotocol("quotes.v1"), Subprotocol(f"ticket.{ticket}")]) as ws:
        for message in ws:
            typer.echo(str(message))


@abuse_app.command("show")
def abuse_show(org: str, token_file: Path | None = TokenFile, as_json: bool = AsJson) -> None:
    """Strikes, warnings and blocks for an organisation."""
    _emit(_call("GET", f"/admin/orgs/{org}/abuse", token_file), as_json)


def main() -> None:
    app()


if __name__ == "__main__":
    main()

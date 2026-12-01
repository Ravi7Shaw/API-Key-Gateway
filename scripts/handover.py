#!/usr/bin/env python3
"""Create a fresh set of demonstration credentials on the running service, and write the mentor letter.

Run from the project folder, after ./deploy.sh or ./start-local.sh:

    python3 scripts/handover.py

Each run makes new, random credentials on the service:
  - an operator email and password, for signing in to the dashboard;
  - a company (organisation) with a developer key that expires in one day;
  - a developer email and password, for reference. A developer web sign-in is not built yet, so the
    developer uses the API key.

The letter is written to handover/letter.txt with owner-only permissions. That folder is not committed.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
from pathlib import Path

import httpx
from faker import Faker

ROOT = Path(__file__).resolve().parents[1]
LETTER = ROOT / "handover" / "letter.txt"
REPOSITORY = "https://github.com/Ravi7Shaw/API-Key-Gateway"


def website() -> str:
    if os.environ.get("QUOTES_WEBSITE_URL"):
        return os.environ["QUOTES_WEBSITE_URL"].rstrip("/")
    path = ROOT / "mentor" / "website.json"
    url = (
        str(json.loads(path.read_text(encoding="utf-8")).get("website_url", "")).rstrip("/")
        if path.exists()
        else ""
    )
    if not url:
        sys.exit("No website address. Set QUOTES_WEBSITE_URL, or run ./deploy.sh or ./start-local.sh first.")
    return url


def operator_credential() -> str:
    if os.environ.get("QUOTES_ADMIN_CREDENTIAL"):
        return os.environ["QUOTES_ADMIN_CREDENTIAL"].strip()
    env_file = Path.home() / ".quotes-mentor" / "env.sh"
    if env_file.exists():
        match = re.search(r"QUOTES_ADMIN_CREDENTIAL='([^']+)'", env_file.read_text(encoding="utf-8"))
        if match:
            return match.group(1)
    sys.exit("No admin credential. Set QUOTES_ADMIN_CREDENTIAL, or run mentor/setup_mentor.py first.")


def fake_person(fake: Faker) -> tuple[str, str]:
    first = re.sub(r"[^a-z]", "", fake.first_name().lower())
    last = re.sub(r"[^a-z]", "", fake.last_name().lower())
    email = f"{first}.{last}{secrets.randbelow(900) + 100}@example.com"
    return email, f"Demo-{secrets.token_urlsafe(10)}"


def post(client: httpx.Client, path: str, body: dict[str, object], expect: int = 201) -> dict[str, object]:
    response = client.post(path, json=body)
    if response.status_code != expect:
        detail = (
            response.json().get("error", {})
            if response.headers.get("content-type", "").startswith("application/json")
            else {}
        )
        sys.exit(f"{path} refused: {detail.get('code', response.status_code)} {detail.get('message', '')}")
    return dict(response.json())


def letter(values: dict[str, str]) -> str:
    return f"""Good evening Sir,

Here is the demo of my website.

website url:    {values["website"]}
dashboard:      {values["website"]}/admin/dashboard
admin_email:    {values["admin_email"]}
pass_word:      {values["admin_password"]}
api (admin):    {values["admin_credential"]}
dev_email:      {values["dev_email"]}
dev_pass:       {values["dev_password"]}
api (dev):      {values["dev_key"]}

To test it from the command line on your machine:

  git clone {REPOSITORY}
  cd API-Key-Gateway
  python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt

  export QUOTES_WEBSITE_URL="{values["website"]}"
  export QUOTES_ADMIN_CREDENTIAL="{values["admin_credential"]}"
  python3 client/quotes_cli.py admin summary
  python3 client/quotes_cli.py admin customers --limit 10

  python3 client/quotes_cli.py dev setup --api-key "{values["dev_key"]}" --website "{values["website"]}"
  python3 client/quotes_cli.py dev status
  python3 client/quotes_cli.py dev quote
  python3 client/quotes_cli.py dev usage

Notes:
- The admin email and password open the dashboard in a browser. The admin credential is the same access
  for the command line.
- The developer email and password are for reference. A developer web sign-in is not built yet. The
  developer uses the API key.
- The API key expires in one day. These credentials are generated for this demonstration and stop working
  when the service is removed.

Thank you Sir.
"""


def main() -> int:
    base = website()
    admin = httpx.Client(base_url=base, headers={"X-Admin-Token": operator_credential()}, timeout=30)
    fake = Faker("en_GB")

    admin_email = admin_password = ""
    for _ in range(5):
        admin_email, admin_password = fake_person(fake)
        response = admin.post("/admin/operators", json={"email": admin_email, "password": admin_password})
        if response.status_code == 201:
            break
    else:
        sys.exit("Could not create a unique operator email. Run the script again.")

    company = post(admin, "/admin/orgs", {"name": f"{fake.company()} (mentor demo)", "plan": "pro"})
    key = post(
        admin,
        "/admin/keys",
        {"org_id": company["id"], "label": "mentor-demo", "managed": True, "ttl_seconds": 86400},
    )
    dev_email, dev_password = fake_person(fake)

    values = {
        "website": base,
        "admin_email": admin_email,
        "admin_password": admin_password,
        "admin_credential": operator_credential(),
        "dev_email": dev_email,
        "dev_password": dev_password,
        "dev_key": str(key["api_key"]),
    }
    LETTER.parent.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(LETTER, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(letter(values))
    print(letter(values))
    print(f"Saved to {LETTER} (owner-only).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

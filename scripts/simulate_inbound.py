from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
from svix import Webhook

from roundthree.config import Settings

ROOT = Path(__file__).resolve().parents[1]


def resolve_fixture(value: str) -> Path:
    path = Path(value)
    if path.exists():
        return path
    path = ROOT / "tests" / "fixtures" / f"{value.removesuffix('.json')}.json"
    if not path.exists():
        raise FileNotFoundError(f"Unknown demo fixture: {value}")
    return path


def post_fixture(fixture: Path, url: str, secret: str) -> httpx.Response:
    payload = fixture.read_bytes()
    event = json.loads(payload)
    event_id = str(event.get("event_id") or event.get("id"))
    if not event_id or event_id == "None":
        raise ValueError("Fixture needs an event_id")
    timestamp = datetime.now(timezone.utc)
    headers = {
        "svix-id": event_id,
        "svix-timestamp": str(int(timestamp.timestamp())),
        "svix-signature": Webhook(secret).sign(event_id, timestamp, payload.decode()),
        "content-type": "application/json",
    }
    response = httpx.post(url, content=payload, headers=headers, timeout=30)
    response.raise_for_status()
    return response


def main() -> None:
    parser = argparse.ArgumentParser(description="Post a signed demo webhook to RoundThree")
    parser.add_argument("fixture", help="Fixture name or JSON path")
    parser.add_argument("--url", help="Webhook URL; defaults to RT_PUBLIC_BASE_URL/webhooks/agentmail")
    args = parser.parse_args()
    settings = Settings.from_env()
    secret_path = settings.data_dir / "webhook_secret"
    if not secret_path.exists():
        raise SystemExit("Run scripts/seed_demo.py --reset first to create the local webhook secret")
    response = post_fixture(resolve_fixture(args.fixture), args.url or f"{settings.public_base_url}/webhooks/agentmail", secret_path.read_text().strip())
    print(f"{response.status_code} {response.text}")


if __name__ == "__main__":
    main()

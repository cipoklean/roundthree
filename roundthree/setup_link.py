from __future__ import annotations

import asyncio

from .db import Database
from .security import create_action_token, get_action_token, token_hash


def ensure_setup_link(settings, db: Database) -> str:
    path = settings.data_dir / "setup_url"
    if path.exists():
        url = path.read_text().strip()
        token = url.rsplit("k=", 1)[-1]
        if get_action_token(db, token, "setup"):
            return url
    token = create_action_token(db, "setup", 0, hours=24)
    db.execute("DELETE FROM action_tokens WHERE action='setup' AND used_at IS NULL AND token_hash!=?", (token_hash(token),))
    url = f"{settings.public_base_url}/setup?k={token}"
    path.write_text(url + "\n")
    path.chmod(0o600)
    return url


def main() -> None:
    from .config import Settings

    settings = Settings.from_env()
    settings.prepare()
    print(ensure_setup_link(settings, Database(settings.database_path)))


if __name__ == "__main__":
    main()

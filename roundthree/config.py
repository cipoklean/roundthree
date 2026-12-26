from __future__ import annotations

import os
import secrets
import shlex
from dataclasses import dataclass
from pathlib import Path


DEFAULT_ENV_FILE = Path("/home/sprite/roundthree/.env")


def load_env_file() -> None:
    path = Path(os.getenv("RT_ENV_FILE", str(DEFAULT_ENV_FILE)))
    if not path.is_file():
        return
    for line_number, raw_line in enumerate(path.read_text().splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not key.isidentifier():
            raise ValueError(f"Invalid environment file entry on line {line_number}")
        value = value.strip()
        if value.startswith(("\'", "\"")):
            parts = shlex.split(value, comments=True)
            if len(parts) != 1:
                raise ValueError(f"Invalid quoted value on line {line_number}")
            value = parts[0]
        else:
            value = value.split(" #", 1)[0].strip()
        os.environ.setdefault(key, value)


@dataclass(slots=True)
class Settings:
    mode: str
    data_dir: Path
    public_base_url: str
    am_email: str
    am_name: str = ""
    agency_name: str = ""
    agent_username: str = "roundthree"
    timezone: str = "UTC"
    currency: str = "USD"
    llm_model: str = "anthropic/claude-sonnet-4.5"
    llm_model_cheap: str = "openai/gpt-4o-mini"
    secret_path: Path | None = None
    gw_agentmail: str | None = None
    gw_openrouter: str | None = None
    gw_assemblyai: str | None = None
    gw_box: str | None = None
    box_enabled: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        load_env_file()
        data_dir = Path(os.getenv("RT_DATA_DIR", "/home/sprite/roundthree/data"))
        mode = os.getenv("RT_MODE", "sprite" if Path("/.fly").exists() else "local")
        public_base_url = os.getenv("RT_PUBLIC_BASE_URL")
        if mode == "sprite" and not public_base_url:
            raise ValueError("RT_PUBLIC_BASE_URL is required in sprite mode")
        return cls(
            mode=mode,
            data_dir=data_dir,
            public_base_url=(public_base_url or "http://localhost:8080").rstrip("/"),
            am_email=os.getenv("RT_AM_EMAIL", "").strip().lower(),
            am_name=os.getenv("RT_AM_NAME", ""),
            agency_name=os.getenv("RT_AGENCY_NAME", ""),
            agent_username=os.getenv("RT_AGENT_USERNAME", "roundthree"),
            timezone=os.getenv("RT_TIMEZONE", "UTC"),
            currency=os.getenv("RT_CURRENCY", "USD"),
            llm_model=os.getenv("RT_LLM_MODEL", "anthropic/claude-sonnet-4.5"),
            llm_model_cheap=os.getenv("RT_LLM_MODEL_CHEAP", "openai/gpt-4o-mini"),
            secret_path=Path(os.getenv("RT_SECRET_PATH", str(data_dir / "app_secret"))),
            gw_agentmail=os.getenv("RT_GW_AGENTMAIL"),
            gw_openrouter=os.getenv("RT_GW_OPENROUTER"),
            gw_assemblyai=os.getenv("RT_GW_ASSEMBLYAI"),
            gw_box=os.getenv("RT_GW_BOX"),
            box_enabled=os.getenv("RT_BOX_ENABLED", "false").lower() == "true",
        )

    @property
    def database_path(self) -> Path:
        return self.data_dir / "roundthree.db"

    @property
    def agent_email(self) -> str:
        return f"{self.agent_username}@agentmail.to".lower()

    def prepare(self) -> None:
        if not self.am_email:
            raise ValueError("RT_AM_EMAIL is required")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "uploads").mkdir(exist_ok=True)
        if self.secret_path is None:
            self.secret_path = self.data_dir / "app_secret"
        if not self.secret_path.exists():
            self.secret_path.parent.mkdir(parents=True, exist_ok=True)
            self.secret_path.write_text(secrets.token_urlsafe(48))
            self.secret_path.chmod(0o600)

    @property
    def app_secret(self) -> str:
        if self.secret_path is None:
            raise RuntimeError("Settings.prepare() must run before reading the app secret")
        return self.secret_path.read_text().strip()

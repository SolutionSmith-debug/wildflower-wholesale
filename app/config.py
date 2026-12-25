"""Server settings. Everything secret or site-specific comes from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


class ConfigError(RuntimeError):
    """The server refuses to start with these settings."""


@dataclass(frozen=True)
class Config:
    base_url: str
    data_dir: Path
    secret: str
    timezone: str = "America/New_York"
    demo: bool = False
    worker: bool = True
    qbo_env: str = "off"  # off | sandbox | production
    qbo_client_id: str = ""
    qbo_client_secret: str = ""
    qbo_verifier_token: str = ""
    mail_mode: str = "file"  # file | graph
    graph_tenant: str = ""
    graph_client_id: str = ""
    graph_client_secret: str = ""
    client_ip_header: str = ""

    @property
    def db_path(self) -> Path:
        return self.data_dir / "portal.db"

    @property
    def secure_cookies(self) -> bool:
        return self.base_url.startswith("https://")

    @property
    def host(self) -> str:
        return urlsplit(self.base_url).hostname or ""

    @property
    def origin(self) -> str:
        parts = urlsplit(self.base_url)
        return f"{parts.scheme}://{parts.netloc}"


def _flag(name: str, default: str) -> bool:
    return os.environ.get(name, default).lower() in {"1", "true", "yes", "on"}


def load() -> Config:
    env = os.environ.get
    config = Config(
        base_url=env("WF_BASE_URL", "http://localhost:8000").rstrip("/"),
        data_dir=Path(env("WF_DATA_DIR", "data")),
        secret=env("WF_SECRET", ""),
        timezone=env("WF_TIMEZONE", "America/New_York"),
        demo=_flag("WF_DEMO", "0"),
        worker=_flag("WF_WORKER", "1"),
        qbo_env=env("WF_QBO_ENV", "off"),
        qbo_client_id=env("WF_QBO_CLIENT_ID", ""),
        qbo_client_secret=env("WF_QBO_CLIENT_SECRET", ""),
        qbo_verifier_token=env("WF_QBO_VERIFIER_TOKEN", ""),
        mail_mode=env("WF_MAIL_MODE", "file"),
        graph_tenant=env("WF_GRAPH_TENANT", ""),
        graph_client_id=env("WF_GRAPH_CLIENT_ID", ""),
        graph_client_secret=env("WF_GRAPH_CLIENT_SECRET", ""),
        client_ip_header=env("WF_CLIENT_IP_HEADER", ""),
    )
    check(config)
    return config


def check(config: Config) -> None:
    """Stop unsafe combinations before the server answers a single request."""
    if len(config.secret) < 32:
        raise ConfigError(
            "WF_SECRET must be at least 32 characters. Run python -m app.manage new-secret."
        )
    local = config.host in {"localhost", "127.0.0.1"}
    if not local and not config.secure_cookies:
        raise ConfigError("WF_BASE_URL must start with https:// on a public address.")
    if config.demo and (not local or config.qbo_env != "off" or config.mail_mode != "file"):
        raise ConfigError("Demo mode only runs on this computer, with nothing connected.")
    if config.qbo_env not in {"off", "sandbox", "production"}:
        raise ConfigError("WF_QBO_ENV must be off, sandbox or production.")
    if config.qbo_env != "off" and not (config.qbo_client_id and config.qbo_client_secret):
        raise ConfigError("QuickBooks needs WF_QBO_CLIENT_ID and WF_QBO_CLIENT_SECRET.")
    if config.mail_mode not in {"file", "graph"}:
        raise ConfigError("WF_MAIL_MODE must be file or graph.")
    graph = (config.graph_tenant, config.graph_client_id, config.graph_client_secret)
    if config.mail_mode == "graph" and not all(graph):
        raise ConfigError("Outlook mail needs the three WF_GRAPH_ settings.")

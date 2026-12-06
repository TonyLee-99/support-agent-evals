"""Service configuration from the environment, validated once at startup. Insecure settings fail closed.

SE_ENV=demo is the only mode that accepts the built-in development secrets, the demo login and the subscription
CLI backend (tests, the widget demo, `docker compose up`). Any other value, including unset, is treated as a real
deployment: the service refuses to start unless every secret is set, long enough and not a known default.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

DEV_SECRET = "dev-only-secret-change-me"
DEV_OPS_TOKEN = "ops-dev"


class ConfigError(RuntimeError):
    """Raised at startup; the process exits instead of serving with unsafe settings."""


@dataclass(frozen=True)
class Config:
    env: str
    session_secret: str
    ops_token: str
    demo_login: bool
    session_ttl_s: float
    llm_backend: str
    agent_version: str
    db_path: str
    cors_origins: tuple[str, ...]

    @property
    def demo(self) -> bool:
        return self.env == "demo"


def load_config(validate: bool = True) -> Config:
    env = os.environ.get("SE_ENV", "prod").strip().lower()
    demo = env == "demo"
    cfg = Config(
        env=env,
        session_secret=os.environ.get("SE_SESSION_SECRET", DEV_SECRET if demo else ""),
        ops_token=os.environ.get("SE_OPS_TOKEN", DEV_OPS_TOKEN if demo else ""),
        demo_login=os.environ.get("SE_DEMO_LOGIN", "1" if demo else "0") == "1",
        session_ttl_s=float(os.environ.get("SE_SESSION_TTL_S", str(8 * 3600))),
        llm_backend=os.environ.get("SE_LLM_BACKEND", "claude_cli" if demo else "anthropic"),
        agent_version=os.environ.get("SE_AGENT_VERSION", "v3"),
        db_path=os.environ.get("SE_DB", "data/service.sqlite"),
        cors_origins=tuple(o for o in os.environ.get("SE_CORS_ORIGINS", "").split(",") if o.strip()),
    )
    if validate:
        problems = check(cfg)
        if problems:
            raise ConfigError("refusing to start: " + "; ".join(problems))
    return cfg


def check(cfg: Config) -> list[str]:
    if cfg.demo:
        return []
    p = []
    if len(cfg.session_secret) < 32 or cfg.session_secret == DEV_SECRET:
        p.append("SE_SESSION_SECRET must be set to a random value of at least 32 characters")
    if len(cfg.ops_token) < 16 or cfg.ops_token == DEV_OPS_TOKEN:
        p.append("SE_OPS_TOKEN must be set to a random value of at least 16 characters")
    if cfg.demo_login:
        p.append("SE_DEMO_LOGIN=1 lets anyone sign in as any customer; it is only allowed with SE_ENV=demo")
    if cfg.llm_backend == "claude_cli":
        p.append("the claude_cli backend (one subprocess per step) is for evaluation runs, not for serving")
    if "*" in cfg.cors_origins:
        p.append("SE_CORS_ORIGINS must list origins, not '*'")
    if cfg.session_ttl_s <= 0 or cfg.session_ttl_s > 7 * 24 * 3600:
        p.append("SE_SESSION_TTL_S must be between 1 second and 7 days")
    return p

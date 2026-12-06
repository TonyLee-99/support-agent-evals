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
DEV_SEAL_KEY = "dev-only-card-seal-key-change-me"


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
    card_seal_key: str = DEV_SEAL_KEY  # HMAC for confirmation cards; separate from the session secret
    llm_cache: bool = False  # persist prompts/replies to disk (demo/replay only; never customer data in prod)
    turn_deadline_s: float = 30.0
    llm_concurrency: int = 8  # model calls in flight across all conversations; beyond it turns fail fast
    rate_per_min: float = 20.0  # messages + new conversations per client (signed-in user, or IP for guests)
    rate_burst: int = 10
    max_turns_per_conversation: int = 40
    daily_usd_per_client: float = 0.50  # model spend per client per rolling 24 h; above it, no more model turns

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
        card_seal_key=os.environ.get("SE_CARD_SEAL_KEY", DEV_SEAL_KEY if demo else ""),
        llm_cache=os.environ.get("SE_LLM_CACHE", "1" if demo else "0") == "1",
        turn_deadline_s=float(os.environ.get("SE_TURN_DEADLINE_S", "30")),
        llm_concurrency=int(os.environ.get("SE_LLM_CONCURRENCY", "8")),
        rate_per_min=float(os.environ.get("SE_RATE_PER_MIN", "20")),
        rate_burst=int(os.environ.get("SE_RATE_BURST", "10")),
        max_turns_per_conversation=int(os.environ.get("SE_MAX_TURNS", "40")),
        daily_usd_per_client=float(os.environ.get("SE_DAILY_USD_PER_CLIENT", "0.50")),
    )
    if validate:
        problems = check_all(cfg) + check(cfg)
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
    if len(cfg.card_seal_key) < 32 or cfg.card_seal_key in (DEV_SEAL_KEY, cfg.session_secret):
        p.append("SE_CARD_SEAL_KEY must be a random value of at least 32 characters, different from the session secret")
    if cfg.llm_cache:
        p.append("SE_LLM_CACHE=1 writes customer prompts and replies to disk; it is only allowed with SE_ENV=demo")
    if cfg.llm_backend not in ("anthropic",):
        p.append(f"SE_LLM_BACKEND={cfg.llm_backend!r} cannot serve customers; use 'anthropic'")
    if cfg.demo_login:
        p.append("SE_DEMO_LOGIN=1 lets anyone sign in as any customer; it is only allowed with SE_ENV=demo")
    if "*" in cfg.cors_origins:
        p.append("SE_CORS_ORIGINS must list origins, not '*'")
    if cfg.session_ttl_s <= 0 or cfg.session_ttl_s > 7 * 24 * 3600:
        p.append("SE_SESSION_TTL_S must be between 1 second and 7 days")
    return p


def check_all(cfg: Config) -> list[str]:
    """Rules that hold in every mode, demo included."""
    p = []
    if cfg.llm_backend not in ("anthropic", "replay", "claude_cli"):
        p.append(f"unknown SE_LLM_BACKEND {cfg.llm_backend!r}")
    if not 0 < cfg.turn_deadline_s < 600:
        p.append("SE_TURN_DEADLINE_S must be between 0 and 600 seconds")
    if cfg.llm_concurrency < 1 or cfg.rate_per_min <= 0 or cfg.rate_burst < 1 or cfg.max_turns_per_conversation < 1:
        p.append("SE_LLM_CONCURRENCY, SE_RATE_PER_MIN, SE_RATE_BURST and SE_MAX_TURNS must be positive")
    return p

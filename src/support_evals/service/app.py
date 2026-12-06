"""FastAPI chat service: conversations, confirmation cards, handoff queue, traces, widget.

Auth model (see docs/DESIGN.md section 9):
- Customers carry `X-Session-Token`, an HMAC-signed `user_id|issued_at` issued by the host site's login (here
  `/v1/demo/login`, which stands in for the retailer's real login and exists only in demo mode). Tokens expire
  (SE_SESSION_TTL_S). No token = guest: the conversation is bound to a `X-Guest-Token` returned once at creation;
  a guest may be identified by name+zip / email (tau2's policy - simulated identification) for read-only help with
  PII removed, never for writes.
- Ops endpoints (handoff queue, kill switch) need `X-Ops-Token` (env SE_OPS_TOKEN); `X-Ops-Actor` is audited.
- Config is validated at startup (service/config.py): outside SE_ENV=demo the service refuses to start with a
  default or short secret, the demo login, or the CLI backend.
Tokens travel in headers, not cookies, so there is no CSRF surface on /confirm.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from support_evals.service.agent import VERSIONS, Busy, Engine, Limited
from support_evals.service.config import Config, load_config
from support_evals.service.limits import RateLimiter
from support_evals.service.otel import to_otlp
from support_evals.service.store import Store, load_seed
from support_evals.service.tools import Conflict, Forbidden

WIDGET_DIR = Path(__file__).resolve().parents[3] / "web" / "widget"


def _secret() -> bytes:
    return load_config(validate=False).session_secret.encode()


def _mac(body: str) -> str:
    return hmac.new(_secret(), body.encode(), hashlib.sha256).hexdigest()[:32]


def sign(subject: str, issued_at: float | None = None) -> str:
    body = f"{subject}|{int(issued_at if issued_at is not None else time.time())}"
    return f"{body}.{_mac(body)}"


def verify(token: str | None, ttl_s: float | None = None) -> str | None:
    if not token:
        return None
    body, _, mac = token.rpartition(".")
    subject, _, iat = body.rpartition("|")
    if not subject or not iat.isdigit() or not hmac.compare_digest(mac, _mac(body)):
        raise HTTPException(401, "invalid session token")
    ttl = ttl_s if ttl_s is not None else load_config(validate=False).session_ttl_s
    if time.time() - int(iat) > ttl:
        raise HTTPException(401, "session expired")
    return subject


class NewConversation(BaseModel):
    pass  # the server picks the agent version (the one the regression gate passed); clients cannot choose


class WritesSwitch(BaseModel):
    enabled: bool
    reason: str = Field(min_length=3, max_length=500)


class UserText(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


class Claim(BaseModel):
    agent: str


class Resolve(BaseModel):
    resolution: str
    agent: str | None = None  # when given, must be the operator who claimed the ticket


class OperatorReply(BaseModel):
    agent: str
    text: str = Field(min_length=1, max_length=4000)


class Login(BaseModel):
    user_id: str


def create_app(store: Store | None = None, engine: Engine | None = None, config: Config | None = None) -> FastAPI:
    cfg = config or load_config()  # raises ConfigError on insecure settings outside demo mode
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    app = FastAPI(title="support-agent-evals service", version="0.2.0")
    if cfg.cors_origins:
        app.add_middleware(CORSMiddleware, allow_origins=list(cfg.cors_origins), allow_methods=["GET", "POST"],
                           allow_headers=["X-Session-Token", "X-Guest-Token", "Idempotency-Key", "Content-Type"])
    st = store or Store(cfg.db_path, seed=load_seed())
    eng = engine or Engine(st, config=cfg)
    limiter = RateLimiter(cfg.rate_per_min, cfg.rate_burst)
    if cfg.agent_version not in VERSIONS:
        raise ValueError(f"SE_AGENT_VERSION {cfg.agent_version!r} is not a registered agent version")

    def principal(x_session_token: str | None = Header(default=None)) -> str | None:
        who = verify(x_session_token, cfg.session_ttl_s)
        if who is not None and who.startswith("guest:"):
            raise HTTPException(401, "invalid session token")
        return who

    def client_key(request: Request, who: str | None) -> str:
        return who or f"ip:{request.client.host if request.client else 'unknown'}"

    def rate_limit(request: Request, who: str | None) -> str:
        key = client_key(request, who)
        wait = limiter.take(key)
        if wait > 0:  # refused before any model call or database write
            raise HTTPException(429, "too many requests; slow down", headers={"Retry-After": str(int(wait) + 1)})
        return key

    def ops(x_ops_token: str | None = Header(default=None)) -> None:
        if not x_ops_token or not hmac.compare_digest(x_ops_token, cfg.ops_token):
            raise HTTPException(401, "ops token required")

    def own(cid: str, who: str | None, guest_token: str | None) -> dict[str, Any]:
        try:
            conv = eng.conversation(cid)
        except KeyError:
            raise HTTPException(404, "conversation not found") from None
        if conv["principal"] is None:
            # a guest conversation is readable only with the guest token it was created with, never by its id
            ok = False
            try:
                ok = verify(guest_token, cfg.session_ttl_s) == f"guest:{cid}"
            except HTTPException:
                ok = False
            if who is not None or not ok:
                raise HTTPException(404, "conversation not found")
        elif conv["principal"] != who:  # conversations (and their traces) are only visible to their owner
            raise HTTPException(404, "conversation not found")
        return conv

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        st.conn().execute("SELECT 1")
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> dict[str, Any]:
        checks = {"database": True, "schema": True, "llm_backend": True}
        try:
            st.conn().execute("SELECT turn_lock, turn_lock_owner, client_key FROM conversations LIMIT 1")
        except Exception:
            checks["schema"] = False
        # report the client the engine really uses, not the config string (they once disagreed)
        try:
            served = getattr(eng.client(), "backend", "unknown")
        except Exception:
            served = "unavailable"
        checks["llm_backend"] = served == cfg.llm_backend
        if served == "anthropic":
            checks["llm_backend"] = checks["llm_backend"] and bool(os.environ.get("ANTHROPIC_API_KEY"))
        elif served == "claude_cli":
            checks["llm_backend"] = checks["llm_backend"] and shutil.which("claude") is not None
        body = {**checks, "llm": served, "agent_version": cfg.agent_version, "writes_enabled": st.writes_enabled()}
        if not all(checks.values()):
            raise HTTPException(503, {"ready": False, **body})
        return {"ready": True, **body}

    @app.post("/v1/demo/login")
    def demo_login(body: Login) -> dict[str, str]:
        if not cfg.demo_login:
            raise HTTPException(404)
        if st.user(body.user_id) is None:
            raise HTTPException(404, "unknown user")
        return {"session_token": sign(body.user_id)}

    def visible(cid: str) -> list[dict[str, Any]]:
        # the session-context system message and tool results are internal; customers see the dialogue only
        return [m for m in eng.messages(cid) if m["role"] in ("user", "assistant") and m.get("content")]

    @app.post("/v1/conversations")
    def new_conversation(request: Request, body: NewConversation | None = None,
                         who: str | None = Depends(principal)) -> dict[str, Any]:
        key = rate_limit(request, who)
        cid = eng.create_conversation(who, cfg.agent_version, sample=uuid.uuid4().hex[:8], client_key=key)
        out: dict[str, Any] = {"conversation_id": cid, "messages": visible(cid), "authenticated": who is not None}
        if who is None:
            out["guest_token"] = sign(f"guest:{cid}")  # returned once; required for every later guest request
        return out

    @app.get("/v1/conversations/{cid}")
    def get_conversation(cid: str, who: str | None = Depends(principal),
                         x_guest_token: str | None = Header(default=None)) -> dict[str, Any]:
        conv = own(cid, who, x_guest_token)
        # cards are durable: a reload or a lost response redraws them with their current status (pending,
        # executed, escalated, declined, expired, cancelled_by_handoff); confirm again with the same
        # Idempotency-Key and the stored result comes back, never a second effect
        return {"conversation_id": cid, "state": conv["state"], "messages": visible(cid),
                "actions": eng.tools.actions(cid)}

    @app.post("/v1/conversations/{cid}/messages")
    def post_message(cid: str, body: UserText, request: Request, who: str | None = Depends(principal),
                     x_guest_token: str | None = Header(default=None)) -> dict[str, Any]:
        own(cid, who, x_guest_token)
        rate_limit(request, who)
        try:
            out = eng.user_message(cid, body.text)
        except Busy as e:
            raise HTTPException(409, str(e)) from None
        except Limited as e:
            raise HTTPException(429, str(e), headers={"Retry-After": "3600"}) from None
        return {"replies": out, "state": eng.conversation(cid)["state"]}

    def _action(request: Request, cid: str, action_id: str, confirmed: bool, who: str | None, key: str | None,
                guest_token: str | None) -> dict[str, Any]:
        own(cid, who, guest_token)
        if who is None:
            raise HTTPException(401, "sign in to confirm actions")
        rate_limit(request, who)  # same bucket as messages; refused before anything executes
        if confirmed and not key:
            raise HTTPException(400, "Idempotency-Key header required")
        try:
            result, out = eng.action_event(cid, action_id, confirmed, key or "")
        except Forbidden as e:
            raise HTTPException(403, str(e)) from None
        except (Conflict, Busy) as e:
            raise HTTPException(409, str(e)) from None
        return {"action": result, "replies": out, "state": eng.conversation(cid)["state"]}

    @app.post("/v1/conversations/{cid}/actions/{action_id}/confirm")
    def confirm(cid: str, action_id: str, request: Request, who: str | None = Depends(principal),
                idempotency_key: str | None = Header(default=None),
                x_guest_token: str | None = Header(default=None)) -> dict[str, Any]:
        return _action(request, cid, action_id, True, who, idempotency_key, x_guest_token)

    @app.post("/v1/conversations/{cid}/actions/{action_id}/decline")
    def decline(cid: str, action_id: str, request: Request, who: str | None = Depends(principal),
                x_guest_token: str | None = Header(default=None)) -> dict[str, Any]:
        return _action(request, cid, action_id, False, who, None, x_guest_token)

    @app.get("/v1/conversations/{cid}/trace")
    def trace(cid: str, who: str | None = Depends(principal), x_guest_token: str | None = Header(default=None),
              format: str = "summary") -> dict[str, Any]:
        conv = own(cid, who, x_guest_token)
        if format == "otlp":  # stored spans rendered as OTLP/JSON (GenAI semantic conventions); not live export
            return to_otlp(eng.trace(cid), str(conv.get("agent_version", "")))
        return eng.trace(cid)

    # --- kill switch (ops) ------------------------------------------------------------------------------
    @app.post("/v1/ops/writes", dependencies=[Depends(ops)])
    def set_writes(body: WritesSwitch, x_ops_actor: str = Header(min_length=1)) -> dict[str, Any]:
        """Stop (or resume) every write, including cards already shown, without a restart; audited."""
        st.set_writes(body.enabled, x_ops_actor, body.reason)
        return {"writes_enabled": st.writes_enabled()}

    # --- handoff queue (ops) ----------------------------------------------------------------------------
    @app.get("/v1/handoffs", dependencies=[Depends(ops)])
    def list_handoffs(status: str = "open") -> list[dict[str, Any]]:
        rows = st.conn().execute("SELECT * FROM handoff_tickets WHERE status=? ORDER BY created_at", (status,))
        return [dict(r) for r in rows]

    @app.post("/v1/handoffs/{tid}/claim", dependencies=[Depends(ops)])
    def claim(tid: str, body: Claim) -> dict[str, Any]:
        cur = st.conn().execute("UPDATE handoff_tickets SET status='claimed', claimed_by=? WHERE ticket_id=? AND "
                                "status='open'", (body.agent, tid))
        if cur.rowcount != 1:
            raise HTTPException(409, "ticket not open")
        return {"ticket_id": tid, "status": "claimed", "claimed_by": body.agent}

    def ticket(tid: str) -> dict[str, Any]:
        row = st.conn().execute("SELECT * FROM handoff_tickets WHERE ticket_id=?", (tid,)).fetchone()
        if row is None:
            raise HTTPException(404, "ticket not found")
        return dict(row)

    @app.get("/v1/handoffs/{tid}/transcript", dependencies=[Depends(ops)])
    def handoff_transcript(tid: str) -> dict[str, Any]:
        t = ticket(tid)
        return {"ticket": t, "messages": visible(t["conversation_id"]),
                "state": eng.conversation(t["conversation_id"])["state"]}

    @app.post("/v1/handoffs/{tid}/reply", dependencies=[Depends(ops)])
    def operator_reply(tid: str, body: OperatorReply) -> dict[str, Any]:
        t = ticket(tid)
        if t["status"] != "claimed" or t["claimed_by"] != body.agent:
            raise HTTPException(409, "only the operator who claimed the open ticket can reply")
        return eng.operator_reply(t["conversation_id"], body.agent, body.text)

    @app.post("/v1/handoffs/{tid}/resolve", dependencies=[Depends(ops)])
    def resolve(tid: str, body: Resolve) -> dict[str, Any]:
        q = "UPDATE handoff_tickets SET status='resolved', resolution=? WHERE ticket_id=? AND status='claimed'"
        args: tuple[Any, ...] = (body.resolution, tid)
        if body.agent is not None:
            q, args = q + " AND claimed_by=?", (*args, body.agent)
        cur = st.conn().execute(q, args)
        if cur.rowcount != 1:
            raise HTTPException(409, "ticket must be claimed first (by this operator)")
        eng.close(ticket(tid)["conversation_id"])
        return {"ticket_id": tid, "status": "resolved"}

    # --- widget -------------------------------------------------------------------------------------------
    @app.get("/widget", response_class=HTMLResponse)
    def widget_page() -> str:
        return (WIDGET_DIR / "index.html").read_text()

    @app.get("/widget/{name}")
    def widget_asset(name: str) -> FileResponse:
        allowed = {"widget.js": WIDGET_DIR / "dist" / "widget.js", "widget.css": WIDGET_DIR / "widget.css"}
        if name not in allowed or not allowed[name].exists():
            raise HTTPException(404)
        return FileResponse(allowed[name])

    app.state.engine = eng
    app.state.store = st
    return app

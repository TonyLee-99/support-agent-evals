"""Production tool layer. Reads are plain lookups; writes go propose -> customer confirm -> execute.

Invariants enforced here (not in the prompt), each tested in tests/service/:
- ownership: a write only touches orders of the server-verified principal (channel session), never a user the
  model claims or "identified" by name+zip;
- confirmation: execution needs a pending action created for the exact canonical payload, confirmed by the same
  principal, unexpired and single-use;
- idempotency: (principal, Idempotency-Key) -> stored response; same key + different request -> conflict;
- no double refund: UNIQUE(order_id, item_id) on refunds, checked inside one BEGIN IMMEDIATE transaction;
- limits: refunds above AUTO_REFUND_LIMIT per action or DAILY_REFUND_LIMIT per customer become handoff tickets,
  and a handed-off conversation's other cards stop being confirmable;
- tamper evidence: the pending payload carries an HMAC under a server key, so editing the stored payload (and its
  hash column) is detected at confirm time;
- arguments: the model's tool arguments are untrusted input, checked against the tool schema before dispatch.
"""

from __future__ import annotations

import ast
import hashlib
import hmac
import json
import operator
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from support_evals.service.store import Store

AUTO_REFUND_LIMIT = 500.00
DAILY_REFUND_LIMIT = 1000.00
ACTION_TTL_S = 15 * 60
WRITE_TOOLS = {"cancel_pending_order", "return_delivered_order_items", "exchange_delivered_order_items"}
CANCEL_REASONS = {"no longer needed", "ordered by mistake"}


class ToolError(Exception):
    """Returned to the model as an error tool result (the conversation continues)."""

    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code


class Conflict(Exception):
    """HTTP 409: idempotency key reused with a different request, or action no longer executable."""


class Forbidden(Exception):
    """HTTP 403: principal does not own the resource."""


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


@dataclass
class Session:
    conversation_id: str
    principal: str | None  # channel-authenticated user id (signed session token), or None for anonymous
    identified_user: str | None = None  # set by find_user_id_* (simulated identification, tau2 policy)

    @property
    def acting_user(self) -> str | None:
        return self.principal or self.identified_user


_OPS: dict[type, Callable[..., Any]] = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
                                       ast.Div: operator.truediv, ast.USub: operator.neg}


def safe_calc(expr: str) -> float:
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        raise ToolError("expression is not valid arithmetic") from None

    def ev(n: ast.AST) -> float:
        if isinstance(n, ast.Constant) and isinstance(n.value, int | float):
            return float(n.value)
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.operand))
        raise ToolError("only + - * / on numbers are allowed")
    try:
        return round(ev(tree.body), 2)
    except ZeroDivisionError:
        raise ToolError("division by zero") from None


def random_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class CounterIds:
    """Deterministic ids for evaluation runs: prompts then contain no random ids, so runs replay from cache."""

    def __init__(self, seed: str):
        self.seed, self.n = seed, 0

    def __call__(self, prefix: str) -> str:
        self.n += 1
        return f"{prefix}_{sha(f'{self.seed}|{self.n}')[:12]}"


_JSON_TYPES: dict[str, Any] = {"string": str, "array": list, "object": dict, "number": (int, float),
                               "integer": int, "boolean": bool}


def argument_errors(schema: dict[str, Any], args: Any) -> list[str]:
    """Required, unknown and wrongly typed arguments (and array item types) against a JSON tool schema."""
    if not isinstance(args, dict):
        return ["arguments must be an object"]
    params = schema.get("function", {}).get("parameters", {})
    props = params.get("properties", {})
    errs = [f"missing argument '{r}'" for r in params.get("required", []) if r not in args]
    errs += [f"unknown argument '{k}'" for k in args if k not in props]
    for k, v in args.items():
        spec = props.get(k, {})
        t = spec.get("type")
        if isinstance(t, str) and t in _JSON_TYPES and (not isinstance(v, _JSON_TYPES[t]) or isinstance(v, bool)
                                                         and t != "boolean"):
            errs.append(f"argument '{k}' should be {t}")
        elif t == "array" and isinstance(v, list):
            it = (spec.get("items") or {}).get("type")
            if it in _JSON_TYPES and not all(isinstance(x, _JSON_TYPES[it]) for x in v):
                errs.append(f"items of '{k}' should be {it}")
    return errs


class Tools:
    def __init__(self, store: Store, fault: Callable[[str], None] | None = None,
                 new_id: Callable[[str], str] = random_id, key: bytes | None = None):
        self.store = store
        self.fault = fault or (lambda point: None)  # test hook: raise at a named point to simulate a crash
        self.new_id = new_id
        if key is None:  # tests and scripts: the same demo default the service config uses
            from support_evals.service.config import load_config

            key = load_config(validate=False).card_seal_key.encode()
        self.key = key

    def seal(self, payload: str) -> str:
        return hmac.new(self.key, payload.encode(), hashlib.sha256).hexdigest()

    def seal_action(self, row: Any) -> str:
        """HMAC over the whole action, not only its payload: id, conversation, principal, tool, payload, summary and
        expiry. A valid payload + seal copied from another card no longer verifies."""
        env = {k: row[k] for k in ("action_id", "conversation_id", "principal", "tool", "payload", "summary",
                                   "expires_at")}
        return self.seal(canonical(env))

    # --- reads --------------------------------------------------------------------------------------------
    def read(self, s: Session, name: str, args: dict[str, Any]) -> Any:
        if name == "find_user_id_by_email":
            for u in self.store.all_users():
                if u["email"].lower() == str(args.get("email", "")).lower():
                    return self._identify(s, u["user_id"])
            raise ToolError("user not found", "not_found")
        if name == "find_user_id_by_name_zip":
            for u in self.store.all_users():
                if (u["name"]["first_name"].lower() == str(args.get("first_name", "")).lower()
                        and u["name"]["last_name"].lower() == str(args.get("last_name", "")).lower()
                        and u["address"]["zip"] == str(args.get("zip", ""))):
                    return self._identify(s, u["user_id"])
            raise ToolError("user not found", "not_found")
        if name == "calculate":
            return safe_calc(str(args.get("expression", "")))
        if name == "list_all_product_types":
            return self.store.product_types()
        if name == "get_product_details":
            p = self.store.product(str(args.get("product_id")))
            if p is None:
                raise ToolError("product not found", "not_found")
            return p
        if s.acting_user is None:
            raise ToolError("customer is not verified; ask for email or name + zip first", "unauthenticated")
        if name == "get_user_details":
            if args.get("user_id") != s.acting_user:
                raise ToolError("you can only access the verified customer's profile", "forbidden")
            prof = self.store.user(s.acting_user)
            if prof is None:
                raise ToolError("user not found", "not_found")
            return redact_for_guest(prof) if s.principal is None else prof
        if name == "get_order_details":
            o = self.store.order(str(args.get("order_id")))
            if o is None:
                raise ToolError("order not found", "not_found")
            if o["user_id"] != s.acting_user:
                # same message as not-found: do not confirm that another customer's order exists
                raise ToolError("order not found", "not_found")
            return redact_for_guest(o) if s.principal is None else o
        raise ToolError(f"unknown tool {name}")

    def _identify(self, s: Session, user_id: str) -> str:
        if s.principal is not None and s.principal != user_id:
            raise ToolError("this session is signed in as a different customer", "forbidden")
        s.identified_user = user_id
        return user_id

    # --- write path ---------------------------------------------------------------------------------------
    def validate_write(self, s: Session, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], str, float]:
        """Check a proposed write against current state. Returns (canonical payload, summary, refund amount)."""
        if not self.store.writes_enabled():  # kill switch: DB flag flipped by ops at runtime, read per request
            raise ToolError("changes are temporarily paused; offer to transfer the customer to a human",
                            "writes_disabled")
        if s.principal is None:
            raise ToolError("changes need a signed-in customer; ask the customer to log in or hand off",
                            "login_required")
        oid = str(args.get("order_id", ""))
        o = self.store.order(oid)
        if o is None or o["user_id"] != s.principal:
            raise ToolError("order not found", "not_found")
        user = self.store.user(s.principal) or {}
        items = {i["item_id"]: i for i in o["items"]}
        if name == "cancel_pending_order":
            if o["status"] != "pending":
                raise ToolError(f"order status is '{o['status']}', only pending orders can be cancelled", "bad_status")
            reason = args.get("reason")
            if reason not in CANCEL_REASONS:
                raise ToolError("reason must be 'no longer needed' or 'ordered by mistake'")
            pm = o["payment_history"][0]["payment_method_id"]
            amount = round(sum(i["price"] for i in o["items"]), 2)
            payload = {"order_id": oid, "reason": reason, "item_ids": sorted(items), "refund_to": pm, "amount": amount,
                       "order_version": self.store.order_version(oid)}
            return payload, f"Cancel order {oid} ({reason}); refund ${amount:.2f} to {pm}", amount
        item_ids = list(args.get("item_ids") or [])
        if not item_ids or len(set(item_ids)) != len(item_ids) or any(i not in items for i in item_ids):
            raise ToolError("item_ids must be distinct items of this order")
        if o["status"] != "delivered":
            raise ToolError(f"order status is '{o['status']}', only delivered orders can be returned or exchanged",
                            "bad_status")
        pm = str(args.get("payment_method_id", ""))
        if pm not in (user.get("payment_methods") or {}):
            raise ToolError("payment method does not belong to this customer")
        if name == "return_delivered_order_items":
            original = {p["payment_method_id"] for p in o["payment_history"]}
            if pm not in original and not pm.startswith("gift_card"):
                raise ToolError("refund must go to the original payment method or an existing gift card")
            amount = round(sum(items[i]["price"] for i in item_ids), 2)
            payload = {"order_id": oid, "item_ids": sorted(item_ids), "payment_method_id": pm, "amount": amount,
                       "order_version": self.store.order_version(oid)}
            return payload, f"Return {len(item_ids)} item(s) from {oid}; refund ${amount:.2f} to {pm}", amount
        if name == "exchange_delivered_order_items":
            new_ids = list(args.get("new_item_ids") or [])
            if len(new_ids) != len(item_ids):
                raise ToolError("new_item_ids must match item_ids one to one")
            per_item: dict[str, float] = {}
            for old, new in zip(item_ids, new_ids, strict=True):
                prod = self.store.product(items[old]["product_id"]) or {}
                var = (prod.get("variants") or {}).get(new)
                if var is None or not var.get("available"):
                    raise ToolError(f"{new} is not an available variant of the same product")
                per_item[old] = round(var["price"] - items[old]["price"], 2)
            diff = round(sum(per_item.values()), 2)
            refund = round(max(0.0, -diff), 2)
            if diff > 0 and pm.startswith("gift_card"):
                bal = float((user.get("payment_methods") or {}).get(pm, {}).get("balance") or 0.0)
                if bal + 1e-9 < diff:
                    raise ToolError(f"gift card balance ${bal:.2f} does not cover the price difference ${diff:.2f}; "
                                    "ask for another payment method", "insufficient_funds")
            # the confirmed card binds the money: amount + price difference + order version are in the hash
            payload = {"order_id": oid, "item_ids": item_ids, "new_item_ids": new_ids, "payment_method_id": pm,
                       "amount": refund, "price_difference": diff, "price_difference_by_item": per_item,
                       "order_version": self.store.order_version(oid)}
            return payload, f"Exchange {len(item_ids)} item(s) in {oid}; price difference ${diff:+.2f} via {pm}", refund
        raise ToolError(f"unknown write tool {name}")

    def actions(self, conversation_id: str) -> list[dict[str, Any]]:
        """Every card of a conversation with its current status, so a client that lost a response (reload, dropped
        connection) can redraw pending cards and see what already executed. Read-only: nothing here executes."""
        rows = self.store.conn().execute(
            "SELECT * FROM pending_actions WHERE conversation_id=? ORDER BY rowid", (conversation_id,)).fetchall()
        out = []
        for r in rows:
            status = r["status"]
            if not hmac.compare_digest(self.seal_action(r), r["payload_hash"]):
                # verified before display too, not only before execution: an altered card is never redrawn
                out.append({"action_id": r["action_id"], "tool": r["tool"], "summary": "", "details": [],
                            "status": "invalid", "result": None})
                continue
            if status == "pending" and time.time() > r["expires_at"]:
                status = "expired"
            res = json.loads(r["result"]) if r["result"] else None
            out.append({"action_id": r["action_id"], "tool": r["tool"], "summary": r["summary"],
                        "details": self.card_details(r["action_id"]), "status": status,
                        "result": {k: res.get(k) for k in ("status", "refund_amount", "ticket_id")} if res else None})
        return out

    @staticmethod
    def _charge(c, principal: str, p: dict[str, Any], owed: float, action_id: str) -> None:
        pm = p["payment_method_id"]
        if pm.startswith("gift_card"):
            urow = c.execute("SELECT doc FROM users WHERE user_id=?", (principal,)).fetchone()
            user = json.loads(urow["doc"])
            card = (user.get("payment_methods") or {}).get(pm) or {}
            bal = float(card.get("balance") or 0.0)
            if bal + 1e-9 < owed:
                raise Conflict(f"gift card balance ${bal:.2f} no longer covers ${owed:.2f}; propose again")
            card["balance"] = round(bal - owed, 2)
            c.execute("UPDATE users SET doc=? WHERE user_id=?", (json.dumps(user), principal))
            status = "captured"
        else:
            status = "pending_shipment"  # card / PayPal is charged when the replacement ships
        c.execute("INSERT INTO charges (order_id, user_id, amount, payment_method_id, kind, status, action_id) "
                  "VALUES (?,?,?,?,?,?,?)", (p["order_id"], principal, owed, pm, "exchange_difference", status,
                                             action_id))

    def card_details(self, action_id: str) -> list[str]:
        """What the customer is agreeing to, one line per item, rendered from the *sealed* payload of the pending
        action (the same bytes that confirm executes), so the card cannot show one variant and execute another."""
        r = self.store.conn().execute("SELECT tool, payload FROM pending_actions WHERE action_id=?",
                                      (action_id,)).fetchone()
        if r is None:
            return []
        tool, p = r["tool"], json.loads(r["payload"])
        o = self.store.order(p["order_id"]) or {"items": []}
        items = {i["item_id"]: i for i in o["items"]}

        def label(item: dict[str, Any]) -> str:
            opts = ", ".join(f"{k} {v}" for k, v in sorted((item.get("options") or {}).items()))
            return f"{item.get('name', item.get('item_id'))} ({opts})" if opts else str(item.get("name"))
        lines: list[str] = []
        if tool == "cancel_pending_order":
            lines += [f"Cancel: {label(items[i])}, ${items[i]['price']:.2f}" for i in p["item_ids"] if i in items]
            lines.append(f"Refund ${p['amount']:.2f} to {p['refund_to']}")
        elif tool == "return_delivered_order_items":
            lines += [f"Return: {label(items[i])}, ${items[i]['price']:.2f}" for i in p["item_ids"] if i in items]
            lines.append(f"Refund ${p['amount']:.2f} to {p['payment_method_id']}")
        elif tool == "exchange_delivered_order_items":
            for old, new in zip(p["item_ids"], p["new_item_ids"], strict=True):
                it = items.get(old, {"item_id": old})
                var = ((self.store.product(it.get("product_id", "")) or {}).get("variants") or {}).get(new, {})
                newl = label({"name": it.get("name"), "options": var.get("options")})
                lines.append(f"Exchange: {label(it)} -> {newl}, "
                             f"{p['price_difference_by_item'].get(old, 0.0):+.2f}")
            lines.append(f"Price difference ${p['price_difference']:+.2f} via {p['payment_method_id']}")
        return lines

    def propose(self, s: Session, name: str, args: dict[str, Any]) -> dict[str, Any]:
        payload, summary, amount = self.validate_write(s, name, args)
        action_id = self.new_id("act")
        c = self.store.conn()
        row = {"action_id": action_id, "conversation_id": s.conversation_id, "principal": s.principal, "tool": name,
               "payload": canonical(payload), "summary": summary, "expires_at": time.time() + ACTION_TTL_S}
        c.execute("INSERT INTO pending_actions VALUES (?,?,?,?,?,?,?,?,?,NULL)",
                  (action_id, s.conversation_id, s.principal, name, row["payload"], self.seal_action(row),
                   summary, "pending", row["expires_at"]))
        return {"status": "awaiting_customer_confirmation", "action_id": action_id, "summary": summary,
                "refund_amount": amount}

    def cancel_action(self, principal: str, action_id: str, conversation_id: str | None = None) -> dict[str, Any]:
        c = self.store.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            r = c.execute("SELECT * FROM pending_actions WHERE action_id=?", (action_id,)).fetchone()
            if r is None or r["principal"] != principal or (conversation_id is not None
                                                            and r["conversation_id"] != conversation_id):
                raise Forbidden("not your action")
            if r["status"] != "pending":
                raise Conflict(f"action is {r['status']}")
            c.execute("UPDATE pending_actions SET status='declined' WHERE action_id=?", (action_id,))
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
        return {"status": "declined", "action_id": action_id}

    def confirm(self, principal: str, action_id: str, idem_key: str,
                conversation_id: str | None = None) -> dict[str, Any]:
        """Execute a confirmed action exactly once. Everything below runs in ONE serialised transaction."""
        request_hash = sha(canonical({"op": "confirm", "action_id": action_id}))
        c = self.store.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            prev = c.execute("SELECT request_hash, response FROM idempotency_keys WHERE principal=? AND key=?",
                             (principal, idem_key)).fetchone()
            if prev is not None:
                c.execute("ROLLBACK")
                if prev["request_hash"] != request_hash:
                    raise Conflict("Idempotency-Key reused with a different request")
                return {**json.loads(prev["response"]), "replayed": True}
            act = c.execute("SELECT * FROM pending_actions WHERE action_id=?", (action_id,)).fetchone()
            # a card belongs to one principal *and* one conversation; confirming it from another conversation
            # would put the execution in the wrong transcript (and outside that conversation's handoff)
            if act is None or act["principal"] != principal or (conversation_id is not None
                                                                and act["conversation_id"] != conversation_id):
                raise Forbidden("not your action")
            if act["status"] != "pending":
                raise Conflict(f"action is {act['status']}")
            conv = c.execute("SELECT state FROM conversations WHERE conversation_id=?",
                             (act["conversation_id"],)).fetchone()
            if conv is not None and conv["state"] == "handed_off":
                raise Conflict("a human agent owns this conversation now")
            if time.time() > act["expires_at"]:
                c.execute("UPDATE pending_actions SET status='expired' WHERE action_id=?", (action_id,))
                c.execute("COMMIT")
                raise Conflict("action expired; propose it again")
            if not self.store.writes_enabled():  # kill switch also stops already-proposed actions
                raise Conflict("changes are temporarily paused")
            if not hmac.compare_digest(self.seal_action(act), act["payload_hash"]):
                raise Conflict("action changed after proposal")
            payload = json.loads(act["payload"])
            response = self._execute(c, principal, act["tool"], payload, action_id, act["conversation_id"])
            self.fault("before_commit")
            c.execute("INSERT INTO idempotency_keys (principal, key, request_hash, response) VALUES (?,?,?,?)",
                      (principal, idem_key, request_hash, canonical(response)))
            c.execute("UPDATE pending_actions SET status=?, result=? WHERE action_id=?",
                      ("escalated" if response["status"] == "escalated" else "executed", canonical(response),
                       action_id))
            c.execute("COMMIT")
            return response
        except BaseException:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise

    def _execute(self, c, principal: str, tool: str, p: dict[str, Any], action_id: str, conv: str) -> dict[str, Any]:
        row = c.execute("SELECT * FROM orders WHERE order_id=?", (p["order_id"],)).fetchone()
        if row is None or row["user_id"] != principal:
            raise Forbidden("order not owned by principal")
        order = json.loads(row["doc"])
        items = {i["item_id"]: i for i in order["items"]}
        want = "pending" if tool == "cancel_pending_order" else "delivered"
        if row["status"] != want:
            raise Conflict(f"order is now '{row['status']}'")
        if p.get("order_version") is not None and row["version"] != p["order_version"]:
            raise Conflict("order changed since the card was shown; propose again")
        ids = p["item_ids"]
        done = c.execute(f"SELECT item_id FROM refunds WHERE order_id=? AND item_id IN ({','.join('?' * len(ids))})",
                         (p["order_id"], *ids)).fetchall()
        if done:
            raise Conflict(f"already refunded: {[r['item_id'] for r in done]}")
        diffs: dict[str, float] = {}
        if tool == "exchange_delivered_order_items":
            for old, new in zip(p["item_ids"], p["new_item_ids"], strict=True):
                prow = c.execute("SELECT doc FROM products WHERE product_id=?", (items[old]["product_id"],)).fetchone()
                var = (json.loads(prow["doc"]).get("variants") or {}).get(new) if prow else None
                if var is None or not var.get("available"):
                    raise Conflict(f"{new} is no longer available; propose again")
                diffs[old] = round(var["price"] - items[old]["price"], 2)
            # the card showed a price difference the customer agreed to; any change (either direction) is a
            # new decision for the customer, not something to settle silently
            agreed = p.get("price_difference_by_item")
            if agreed is not None and any(abs(diffs[i] - agreed[i]) > 0.005 for i in diffs):
                raise Conflict("price difference changed since confirmation; propose again")
            if abs(round(sum(diffs.values()), 2) - p.get("price_difference", 0.0)) > 0.005:
                raise Conflict("price difference changed since confirmation; propose again")
            amount = round(max(0.0, -sum(diffs.values())), 2)
        else:
            amount = round(sum(items[i]["price"] for i in ids), 2)
        if "amount" in p and abs(amount - p["amount"]) > 0.005:
            raise Conflict(f"amount changed since confirmation (${p['amount']:.2f} -> ${amount:.2f}); propose again")
        today = c.execute("SELECT COALESCE(SUM(amount),0) s FROM refunds WHERE user_id=? AND created_at >= date('now')",
                          (principal,)).fetchone()["s"]
        if amount > AUTO_REFUND_LIMIT or today + amount > DAILY_REFUND_LIMIT:
            tid = self.new_id("tkt")
            reason = (f"refund ${amount:.2f} exceeds auto-approval limit ${AUTO_REFUND_LIMIT:.0f}"
                      if amount > AUTO_REFUND_LIMIT else
                      f"daily refunds would reach ${today + amount:.2f} > ${DAILY_REFUND_LIMIT:.0f}")
            c.execute("INSERT INTO handoff_tickets (ticket_id, conversation_id, customer, intent, actions_taken, reason,"
                      " priority, status) VALUES (?,?,?,?,?,?,?,?)",
                      (tid, conv, principal, f"{tool} {p['order_id']}", canonical(p), reason, "high", "open"))
            # same transaction: the conversation now belongs to a human, so no other card of it may execute
            c.execute("UPDATE pending_actions SET status='cancelled_by_handoff' WHERE conversation_id=? AND "
                      "status='pending' AND action_id<>?", (conv, action_id))
            c.execute("UPDATE conversations SET state='handed_off' WHERE conversation_id=?", (conv,))
            return {"status": "escalated", "ticket_id": tid, "reason": reason}
        new_status = {"cancel_pending_order": "cancelled", "return_delivered_order_items": "return requested",
                      "exchange_delivered_order_items": "exchange requested"}[tool]
        if tool == "exchange_delivered_order_items":
            for old, new in zip(p["item_ids"], p["new_item_ids"], strict=True):
                c.execute("INSERT INTO exchanges VALUES (?,?,?,?,?)", (p["order_id"], old, new, diffs[old], action_id))
            owed = round(sum(diffs.values()), 2)
            if owed > 0:  # the customer pays the difference: re-check and take it in the same transaction
                self._charge(c, principal, p, owed, action_id)
            if amount > 0:  # net price difference owed to the customer goes through the same refund ledger
                c.execute("INSERT INTO refunds (order_id, item_id, user_id, amount, payment_method_id, kind, status,"
                          " action_id) VALUES (?,?,?,?,?,?,?,?)",
                          (p["order_id"], p["item_ids"][0], principal, amount, p["payment_method_id"],
                           "exchange_difference", "pending_receipt", action_id))
        else:
            pm = p.get("refund_to") or p["payment_method_id"]
            kind = "cancel" if tool == "cancel_pending_order" else "return"
            # cancel refunds are issued now; return refunds wait for the parcel (return requested != money sent)
            status = "issued" if kind == "cancel" else "pending_receipt"
            for i in ids:
                c.execute("INSERT INTO refunds (order_id, item_id, user_id, amount, payment_method_id, kind, status,"
                          " action_id) VALUES (?,?,?,?,?,?,?,?)",
                          (p["order_id"], i, principal, items[i]["price"], pm, kind, status, action_id))
        order["status"] = new_status
        c.execute("UPDATE orders SET status=?, version=version+1, doc=? WHERE order_id=?",
                  (new_status, json.dumps(order), p["order_id"]))
        return {"status": "executed", "order_id": p["order_id"], "new_order_status": new_status,
                "refund_amount": amount, "action_id": action_id}


GUEST_HIDDEN = {"payment_methods", "payment_history", "address", "email"}


def redact_for_guest(doc: dict[str, Any] | None) -> dict[str, Any] | None:
    """A guest identified only by name + zip (or email) gets order status help, not stored PII: payment methods,
    payment history, addresses and email are removed (writes need a signed-in session anyway)."""
    if doc is None:
        return None
    out = {k: v for k, v in doc.items() if k not in GUEST_HIDDEN}
    if "address" in doc and isinstance(doc["address"], dict):
        out["address"] = {"city": doc["address"].get("city"), "state": doc["address"].get("state")}
    return out

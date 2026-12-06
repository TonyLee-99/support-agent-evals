"""Our tau2 agent: tau2's LLMAgent + a policy-checklist prompt + code guards, each behind a flag (for ablations).

Information boundary: guards only read the public tool schemas, the policy text and the messages visible in this
conversation (tool results the agent itself received). The factory drops tau2's `task` argument, so no expected
actions or evaluator data can reach the agent (tests/test_agent_guards.py checks this).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from tau2.agent.llm_agent import AGENT_INSTRUCTION, LLMAgent
from tau2.data_model.message import (
    AssistantMessage,
    MultiToolMessage,
    SystemMessage,
    ToolCall,
    ToolMessage,
    UserMessage,
)
from tau2.utils.llm_utils import generate

from support_evals.prompts import PLANNER_INSTRUCTION, PLANNER_R3_EXTRA

ALL_FLAGS = ("planner", "arg_check", "confirm_gate", "identity_gate", "handoff")
R3_FLAGS = ("planner_r3", "claim_check")  # round 3 additions (opt-in; round-2 agents keep their exact prompts)
R4_FLAGS = ("write_guard",)  # round 4: write plan + pre-write validation as code (docs/PREREG_round4.md)

WRITE_TOOLS = {
    "cancel_pending_order", "exchange_delivered_order_items", "modify_pending_order_address",
    "modify_pending_order_items", "modify_pending_order_payment", "modify_user_address",
    "return_delivered_order_items",
}
AUTH_TOOLS = {"find_user_id_by_email", "find_user_id_by_name_zip"}
NO_AUTH_NEEDED = AUTH_TOOLS | {"calculate", "transfer_to_human_agents"}
PENDING_ONLY = {"cancel_pending_order", "modify_pending_order_address", "modify_pending_order_items",
                "modify_pending_order_payment"}
DELIVERED_ONLY = {"exchange_delivered_order_items", "return_delivered_order_items"}
TRANSFER_TEXT = "YOU ARE BEING TRANSFERRED TO A HUMAN AGENT. PLEASE HOLD ON."
MAX_GUARD_RETRIES = 2



SYSTEM_PROMPT = """
<instructions>
{agent_instruction}
</instructions>
<checklist>
{planner}
</checklist>
<policy>
{domain_policy}
</policy>
""".strip()

_AFFIRM = re.compile(
    r"\b(yes|yeah|yep|yup|confirm(ed)?|proceed|go ahead|correct|sure|ok(ay)?|please do|do it|that'?s right|"
    r"sounds good|absolutely|affirmative)\b", re.I)
# Retractions only, scoped to where they cancel a yes: a sentence that *starts* with one ("Yes. Actually wait, no.")
# or a negated go-ahead ("don't proceed"). Words like "change", "instead" or "actually" describe what the customer
# wants ("Yes, please change the address") and are not negations; the round-2 gate treated them as such and
# rejected genuine yeses (results/confirm_gate_reanalysis.json). Simulated and real customers write long replies
# ("Yes, go ahead. I don't have any other items."), so a "don't" elsewhere in the message is not a retraction.
_IDIOMS = re.compile(r"\b(no problem|no worries|not a problem|no rush|no need|nothing else|"
                     r"no (other|more|further|additional)\b)", re.I)
_LEAD_RETRACT = re.compile(r"^\W*(?:(?:actually|oh|um+|hmm+|but)[,\s]+)?(?:no\b|nope\b|wait\b|hold on\b|stop\b|"
                           r"cancel that\b|never ?mind\b|not yet\b|don'?t\b|do not\b)", re.I)
_NEG_AFFIRM = re.compile(r"\b(don'?t|do not|not|never|isn'?t|is not)\s+(yet\s+|so\s+|really\s+|quite\s+)?"
                         r"(go ahead|proceed|confirm|do it|submit|sure|correct|right|ok(ay)?)\b", re.I)
_SENTENCE = re.compile(r"[.!?;\n]+")


def is_affirmation(text: str | None) -> bool:
    """An explicit yes that the same message does not take back."""
    if not text:
        return False
    t = _IDIOMS.sub(" ", text)
    if not _AFFIRM.search(t) or _NEG_AFFIRM.search(t):
        return False
    return not any(_LEAD_RETRACT.search(part) for part in _SENTENCE.split(t))


def _last_user_and_prompt(history: list[Any]) -> tuple[int, UserMessage | None, str]:
    """Index of the latest user message, the message, and the agent's text turn right before it (the
    confirmation request the user answered)."""
    for i in range(len(history) - 1, -1, -1):
        if isinstance(history[i], UserMessage):
            prompt = ""
            for m in reversed(history[:i]):
                if isinstance(m, AssistantMessage) and m.content and not m.tool_calls:
                    prompt = m.content
                    break
                if isinstance(m, UserMessage):
                    break
            return i, history[i], prompt
    return -1, None, ""


def _mentions(prompt: str, call: ToolCall) -> bool:
    oid = str(call.arguments.get("order_id") or "").lstrip("#")
    if call.name == "modify_user_address":
        return bool(re.search(r"address", prompt, re.I))
    return bool(oid) and oid.lower() in prompt.lower()


def consent_reason(call: ToolCall, history: list[Any]) -> str | None:
    """A write needs (1) the latest user message to be an explicit yes, (2) the agent's preceding message to have
    listed this action's order (consent is bound to what the customer saw), and (3) the same tool not to have run on
    the same order since that yes. One yes may therefore cover several actions listed together."""
    i, user, prompt = _last_user_and_prompt(history)
    if user is None or not is_affirmation(user.content):
        return ("no explicit user confirmation for this write; list the action details and ask the user to confirm "
                "with 'yes' first")
    if not _mentions(prompt, call):
        target = call.arguments.get("order_id") or "the address"
        return (f"the user's yes answered a message that did not list this action ({call.name} on {target}); "
                "list its details and ask the user to confirm it")
    for m in history[i + 1:]:
        if isinstance(m, AssistantMessage) and m.tool_calls:
            for t in m.tool_calls:
                if t.name == call.name and t.arguments.get("order_id") == call.arguments.get("order_id"):
                    return f"{call.name} already ran on this order after the user's last yes; ask before repeating it"
    return None


def has_fresh_affirmation(history: list[Any]) -> bool:
    """Latest user turn is an explicit yes (kept for the service-side tests and callers that only need that)."""
    _, user, _ = _last_user_and_prompt(history)
    return user is not None and is_affirmation(user.content)


# --- write guard (round 4): per-order plan + pre-write validation, in code instead of the prompt -------------------
ONE_SHOT = {"exchange_delivered_order_items", "modify_pending_order_items"}
_COMPLETE_ASKED = re.compile(
    r"\b(only (be )?(done|called|made|submitted|processed|used|requested)? ?once|once per order|one[- ]time|"
    r"all (of )?(the )?items|any other (items?|changes?)|anything else|other items|complete list|full list|"
    r"cannot be (changed|modified|undone)|can'?t be (changed|modified|undone))\b", re.I)


def one_shot_reason(call: ToolCall, history: list[Any], obs: Observed) -> str | None:
    """Exchange / item modification can run once per order (tau2 retail policy). Before it runs, the confirmation
    the user answered must have asked whether the item list is complete; a second call on the same order is
    refused here instead of by the environment."""
    if call.name not in ONE_SHOT:
        return None
    oid = call.arguments.get("order_id")
    for m in history:
        if isinstance(m, AssistantMessage) and m.tool_calls:
            for t in m.tool_calls:
                if t.name in ONE_SHOT and t.arguments.get("order_id") == oid:
                    return f"{t.name} already ran on order {oid}; it cannot run twice on the same order"
    _, _, prompt = _last_user_and_prompt(history)
    if not _COMPLETE_ASKED.search(prompt or ""):
        return (f"{call.name} can only be done once per order: list every item to change on order {oid}, remind the "
                "user it can only be done once, and ask them to confirm the list is complete (and whether anything "
                "else on this order should change first) before calling it")
    return None


def gift_card_reason(call: ToolCall, obs: Observed) -> str | None:
    """Paying a price difference (or a whole order) with a gift card needs enough balance (policy)."""
    pm = call.arguments.get("payment_method_id")
    if not isinstance(pm, str) or not pm.startswith("gift_card"):
        return None
    balance = None
    for u in obs.users.values():
        meta = (u.get("payment_methods") or {}).get(pm)
        if isinstance(meta, dict) and "balance" in meta:
            balance = float(meta["balance"])
    if balance is None:
        return None
    oid = call.arguments.get("order_id")
    order = obs.orders.get(oid) or {}
    items = {i["item_id"]: i for i in order.get("items", [])}
    due = 0.0
    if call.name in ONE_SHOT:
        for old, new in zip(call.arguments.get("item_ids") or [], call.arguments.get("new_item_ids") or [],
                            strict=False):
            pid = (items.get(old) or {}).get("product_id")
            var = ((obs.products.get(pid) or {}).get("variants") or {}).get(new) or {}
            if "price" in var and old in items:
                due += float(var["price"]) - float(items[old]["price"])
    elif call.name == "modify_pending_order_payment":
        due = sum(float(i.get("price", 0)) for i in order.get("items", []))
    if due > balance + 1e-9:
        return f"gift card {pm} has balance {balance:.2f}, less than the {due:.2f} due; use another payment method"
    return None


_DONE = re.compile(r"\b(has|have) been (cancel+ed|returned|exchanged|modified|updated|processed|changed)\b|"
                   r"\bi(?:'ve| have) (cancel+ed|returned|exchanged|modified|updated|processed|changed)\b|"
                   r"\b(is|are) now (cancel+ed|updated|modified)\b", re.I)


def _claims_done(text: str | None) -> bool:
    return bool(text and _DONE.search(text))


def _write_since_user(history: list[Any]) -> bool:
    """A write tool call (with its result) happened after the latest user message."""
    for m in reversed(history):
        if isinstance(m, UserMessage):
            return False
        if isinstance(m, AssistantMessage) and m.tool_calls and any(t.name in WRITE_TOOLS for t in m.tool_calls):
            return True
    return False


@dataclass
class Observed:
    """What the agent has seen in this conversation (tool results only, never hidden state)."""

    user_id: str | None = None
    users: dict[str, dict[str, Any]] = field(default_factory=dict)
    orders: dict[str, dict[str, Any]] = field(default_factory=dict)
    products: dict[str, dict[str, Any]] = field(default_factory=dict)
    payment_ids: set[str] = field(default_factory=set)


def observe(messages: list[Any]) -> Observed:
    obs = Observed()
    calls: dict[str, ToolCall] = {}
    for m in messages:
        if isinstance(m, AssistantMessage) and m.tool_calls:
            for tc in m.tool_calls:
                calls[tc.id] = tc
        tool_msgs = m.tool_messages if isinstance(m, MultiToolMessage) else [m] if isinstance(m, ToolMessage) else []
        for tm in tool_msgs:
            tc = calls.get(tm.id)
            if tc is None or tm.error or not tm.content:
                continue
            if tc.name in AUTH_TOOLS and not tm.content.startswith("Error"):
                obs.user_id = tm.content.strip().strip('"')
                continue
            try:
                data = json.loads(tm.content)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue
            if tc.name == "get_user_details" and "user_id" in data:
                obs.users[data["user_id"]] = data
                obs.payment_ids |= set((data.get("payment_methods") or {}).keys())
            elif "order_id" in data and "items" in data:
                obs.orders[data["order_id"]] = data
                obs.payment_ids |= {p.get("payment_method_id") for p in data.get("payment_history", [])}
            elif tc.name == "get_product_details" and "product_id" in data:
                obs.products[data["product_id"]] = data
    return obs


def _schema_errors(call: ToolCall, schema: dict[str, Any]) -> list[str]:
    params = schema.get("function", {}).get("parameters", {})
    props = params.get("properties", {})
    errs = [f"missing argument '{r}'" for r in params.get("required", []) if r not in call.arguments]
    errs += [f"unknown argument '{k}'" for k in call.arguments if k not in props]
    types = {"string": str, "array": list, "object": dict, "number": (int, float), "integer": int, "boolean": bool}
    for k, v in call.arguments.items():
        t = props.get(k, {}).get("type")
        if isinstance(t, str) and t in types and not isinstance(v, types[t]):
            errs.append(f"argument '{k}' should be {t}")
    return errs


class PolicyAgent(LLMAgent):
    def __init__(self, *args: Any, flags: frozenset[str] = frozenset(ALL_FLAGS), **kwargs: Any):
        super().__init__(*args, **kwargs)
        unknown = set(flags) - set(ALL_FLAGS) - set(R3_FLAGS) - set(R4_FLAGS)
        if unknown:
            raise ValueError(f"unknown flags {unknown}")
        self.flags = frozenset(flags)
        self._schemas = {t.name: t.openai_schema for t in self.tools}
        self.guard_log: list[dict[str, Any]] = []

    @property
    def system_prompt(self) -> str:
        if "planner" not in self.flags:
            return super().system_prompt
        planner = PLANNER_INSTRUCTION + ("\n" + PLANNER_R3_EXTRA if "planner_r3" in self.flags else "")
        return SYSTEM_PROMPT.format(agent_instruction=AGENT_INSTRUCTION, planner=planner,
                                    domain_policy=self.domain_policy)

    # --- guards -------------------------------------------------------------------------------------------
    def check(self, msg: AssistantMessage, history: list[Any], incoming: Any) -> str | None:
        """Return a reason string if the proposed message must not be emitted."""
        if not msg.tool_calls:
            if "claim_check" in self.flags and _claims_done(msg.content) and not _write_since_user(history):
                return ("you said an action is done, but no write tool call has returned since the user's last "
                        "message; call the tool first (after confirmation) or do not claim it")
            return None
        call = msg.tool_calls[0]
        obs = observe(history)
        if "arg_check" in self.flags and call.name in self._schemas:
            errs = _schema_errors(call, self._schemas[call.name])
            if errs:
                return f"invalid arguments for {call.name}: " + "; ".join(errs)
        if "identity_gate" in self.flags and call.name not in NO_AUTH_NEEDED:
            if obs.user_id is None:
                return "the user is not authenticated yet; authenticate via email or name + zip first"
            uid = call.arguments.get("user_id")
            if uid is not None and uid != obs.user_id:
                return f"user_id {uid} is not the authenticated user; you may only help the authenticated user"
            oid = call.arguments.get("order_id")
            if oid in obs.orders and obs.orders[oid].get("user_id") != obs.user_id:
                return f"order {oid} belongs to a different user; deny this request"
        if call.name in WRITE_TOOLS and "write_guard" in self.flags:
            return self._write_guard(call, history, obs)
        if call.name in WRITE_TOOLS:
            if "arg_check" in self.flags:
                reason = self._write_arg_check(call, obs)
                if reason:
                    return reason
            if "confirm_gate" in self.flags:
                return consent_reason(call, history)
        return None

    def _write_guard(self, call: ToolCall, history: list[Any], obs: Observed) -> str | None:
        """Every check a write must pass, in a fixed order: arguments, state, consent, once-per-order."""
        if call.name in self._schemas:
            errs = _schema_errors(call, self._schemas[call.name])
            if errs:
                return f"invalid arguments for {call.name}: " + "; ".join(errs)
        return (self._write_arg_check(call, obs) or gift_card_reason(call, obs) or consent_reason(call, history)
                or one_shot_reason(call, history, obs))

    def _write_arg_check(self, call: ToolCall, obs: Observed) -> str | None:
        a = call.arguments
        oid = a.get("order_id")
        if call.name == "modify_user_address":
            return None
        if oid not in obs.orders:
            return f"order {oid} has not been looked up; call get_order_details and check its status first"
        order = obs.orders[oid]
        status = order.get("status", "")
        if call.name in PENDING_ONLY and status != "pending":
            return f"order {oid} has status '{status}'; this action needs a 'pending' order"
        if call.name in DELIVERED_ONLY and status != "delivered":
            return f"order {oid} has status '{status}'; this action needs a 'delivered' order"
        order_items = {i["item_id"]: i for i in order.get("items", [])}
        for iid in a.get("item_ids", []) or []:
            if iid not in order_items:
                return f"item {iid} is not in order {oid}"
        new_ids = a.get("new_item_ids") or []
        if new_ids:
            if len(new_ids) != len(a.get("item_ids", [])):
                return "item_ids and new_item_ids must have the same length"
            for old, new in zip(a.get("item_ids", []), new_ids, strict=False):
                pid = order_items[old]["product_id"]
                prod = obs.products.get(pid)
                if prod is None:
                    return f"call get_product_details for product {pid} before choosing a new item"
                var = (prod.get("variants") or {}).get(new)
                if var is None:
                    return f"item {new} is not a variant of product {pid}"
                if not var.get("available", False):
                    return f"item {new} is not available"
        pm = a.get("payment_method_id")
        if pm is not None and pm not in obs.payment_ids:
            return f"payment method {pm} has not been seen in the user's profile or order; look it up first"
        return None

    def _fallback(self, reason: str) -> AssistantMessage:
        if "not authenticated" in reason:
            text = "Before I can help, I need to verify your identity. Could you share your email, or your full name and zip code?"
        elif "only be done once" in reason:
            text = ("Before I submit this: it can only be done once for this order. Is this the complete list of items "
                    "you want to change on it, and is there anything else on this order to update first? (yes/no)")
        elif "confirmation" in reason or "did not list this action" in reason:
            text = "Before I make this change, please confirm: would you like me to proceed with the action we discussed? (yes/no)"
        else:
            text = "I'm sorry, I can't complete that request as stated. Could you clarify the details?"
        return AssistantMessage(role="assistant", content=text)

    def _generate_next_message(self, message: Any, state: Any) -> AssistantMessage:
        if isinstance(message, MultiToolMessage):
            state.messages.extend(message.tool_messages)
        else:
            state.messages.append(message)
        if "handoff" in self.flags and isinstance(message, ToolMessage) and self._last_call_name(state) == \
                "transfer_to_human_agents":
            return AssistantMessage(role="assistant", content=TRANSFER_TEXT)  # exact text the policy requires
        feedback: list[Any] = []
        for attempt in range(MAX_GUARD_RETRIES + 1):
            msg = generate(model=self.llm, tools=self.tools, messages=state.system_messages + state.messages + feedback,
                           call_name="agent_response", **self.llm_args)
            reason = self.check(msg, state.messages, message)
            if reason is None:
                return msg
            # A guard may block a text reply (claim_check) as well as a tool call; the feedback names what was
            # blocked. Indexing tool_calls[0] on a text reply crashed 9 round-3 simulations (INC-10).
            call = msg.tool_calls[0] if msg.tool_calls else None
            self.guard_log.append({"turn": len(state.messages), "attempt": attempt,
                                   "tool": call.name if call else None, "reason": reason})
            blocked = (f"Your proposed tool call {call.name}({json.dumps(call.arguments)})" if call else
                       f"Your proposed reply {json.dumps((msg.content or '')[:300])}")
            feedback = [SystemMessage(role="system", content=(
                f"{blocked} was blocked by a policy check: {reason}. Choose a different next step."))]
        return self._fallback(reason)

    @staticmethod
    def _last_call_name(state: Any) -> str | None:
        for m in reversed(state.messages):
            if isinstance(m, AssistantMessage) and m.tool_calls:
                return m.tool_calls[-1].name
        return None


def make_factory(flags: frozenset[str]):
    def factory(tools, domain_policy, **kwargs):
        kwargs.pop("task", None)  # never let the agent see the task / expected actions
        return PolicyAgent(tools=tools, domain_policy=domain_policy, llm=kwargs.get("llm"),
                           llm_args=kwargs.get("llm_args"), flags=flags)
    return factory


def agent_name(flags: frozenset[str]) -> str:
    if set(flags) == set(ALL_FLAGS):
        return "policy_agent"
    if not flags:
        return "policy_agent__none"
    return "policy_agent__minus_" + "_".join(sorted(set(ALL_FLAGS) - set(flags)))


def register_agents() -> None:
    from tau2.registry import registry

    variants = [frozenset(ALL_FLAGS)] + [frozenset(ALL_FLAGS) - {f} for f in ALL_FLAGS]
    named = {agent_name(f): f for f in variants}
    r3 = frozenset(ALL_FLAGS) | set(R3_FLAGS)
    named["policy_agent_r3"] = r3
    named["policy_agent_r3__no_confirm_gate"] = r3 - {"confirm_gate"}
    named["policy_agent_r3__no_claim_check"] = r3 - {"claim_check"}
    # round 4: tau2's default agent (its own prompt, no checklist) plus the code-level write guard only
    named["guarded_llm_agent"] = frozenset({"write_guard"})
    for name, flags in named.items():
        if registry.get_agent_factory(name) is None:
            registry.register_agent_factory(make_factory(flags), name)

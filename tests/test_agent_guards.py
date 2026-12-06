import json

import pytest
from tau2.data_model.message import AssistantMessage, ToolCall, ToolMessage, UserMessage
from tau2.domains.retail.environment import get_environment

from support_evals.bench.agents import (
    ALL_FLAGS,
    PolicyAgent,
    has_fresh_affirmation,
    is_affirmation,
    make_factory,
)

ORDER = {"order_id": "#W1", "user_id": "u1", "status": "delivered", "items": [
    {"item_id": "i1", "product_id": "p1", "price": 10.0}], "payment_history": [{"payment_method_id": "card_1"}]}
PRODUCT = {"product_id": "p1", "variants": {"i2": {"item_id": "i2", "available": True},
                                            "i3": {"item_id": "i3", "available": False}}}


def call(name, args, cid):
    return AssistantMessage(role="assistant", content=None, tool_calls=[ToolCall(id=cid, name=name, arguments=args)])


def result(cid, content):
    return ToolMessage(id=cid, role="tool", content=content if isinstance(content, str) else json.dumps(content))


@pytest.fixture(scope="module")
def agent():
    env = get_environment()
    return PolicyAgent(tools=env.get_tools(), domain_policy=env.get_policy(), llm="claudecli/x", llm_args={})


def authed(extra=()):
    return [call("find_user_id_by_email", {"email": "a@b.c"}, "c0"), result("c0", "u1"),
            call("get_order_details", {"order_id": "#W1"}, "c1"), result("c1", ORDER),
            call("get_product_details", {"product_id": "p1"}, "c2"), result("c2", PRODUCT), *extra]


RETURN = ("return_delivered_order_items", {"order_id": "#W1", "item_ids": ["i1"], "payment_method_id": "card_1"})


def test_factory_drops_task():
    env = get_environment()
    a = make_factory(frozenset(ALL_FLAGS))(env.get_tools(), env.get_policy(), llm="x", llm_args={}, task="SECRET")
    assert "SECRET" not in a.system_prompt and not hasattr(a, "task")


def test_identity_gate_blocks_lookup_before_auth(agent):
    msg = call("get_order_details", {"order_id": "#W1"}, "x")
    assert "not authenticated" in agent.check(msg, [UserMessage(role="user", content="hi")], None)


def test_identity_gate_blocks_other_users_order(agent):
    other = dict(ORDER, user_id="someone_else")
    h = [call("find_user_id_by_email", {"email": "a"}, "c0"), result("c0", "u1"),
         call("get_order_details", {"order_id": "#W1"}, "c1"), result("c1", other),
         UserMessage(role="user", content="yes")]
    assert "different user" in agent.check(call(*RETURN, "x"), h, None)


def ask(text):
    return AssistantMessage(role="assistant", content=text)


def test_confirm_gate_requires_fresh_yes(agent):
    listed = ask("I will return item i1 from order #W1 and refund card_1. Shall I proceed?")
    h = authed([listed, UserMessage(role="user", content="return it please")])
    assert "confirmation" in agent.check(call(*RETURN, "x"), h, None)
    h_yes = authed([listed, UserMessage(role="user", content="Yes, go ahead.")])
    assert agent.check(call(*RETURN, "x"), h_yes, None) is None
    # the same yes cannot run the same action twice
    h_used = h_yes + [call(*RETURN, "w1"), result("w1", ORDER)]
    assert "already ran" in agent.check(call(*RETURN, "y"), h_used, None)


def test_confirm_gate_binds_consent_to_the_listed_order(agent):
    other = ask("I will cancel order #W9 for you. Shall I proceed?")
    h = authed([other, UserMessage(role="user", content="yes")])
    assert "did not list this action" in agent.check(call(*RETURN, "x"), h, None)


def test_one_yes_covers_every_action_listed_together(agent):
    both = ask("1) Return item i1 from order #W1 to card_1. 2) Update your default address. Confirm both?")
    h = authed([both, UserMessage(role="user", content="Yes to both, please.")])
    assert agent.check(call(*RETURN, "x"), h, None) is None
    after = h + [call(*RETURN, "w1"), result("w1", ORDER)]
    addr = call("modify_user_address", {"user_id": "u1", "address1": "1 Main", "address2": "", "city": "c",
                                         "state": "s", "country": "US", "zip": "1"}, "y")
    assert agent.check(addr, after, None) is None


def test_arg_check_catches_wrong_ids_and_status(agent):
    h = authed([UserMessage(role="user", content="yes")])
    bad_item = call("return_delivered_order_items", {"order_id": "#W1", "item_ids": ["zzz"], "payment_method_id": "card_1"}, "x")
    assert "not in order" in agent.check(bad_item, h, None)
    bad_pm = call("return_delivered_order_items", {"order_id": "#W1", "item_ids": ["i1"], "payment_method_id": "paypal_9"}, "x")
    assert "payment method" in agent.check(bad_pm, h, None)
    cancel = call("cancel_pending_order", {"order_id": "#W1", "reason": "no longer needed"}, "x")
    assert "pending" in agent.check(cancel, h, None)
    unavailable = call("exchange_delivered_order_items", {"order_id": "#W1", "item_ids": ["i1"], "new_item_ids": ["i3"],
                                                           "payment_method_id": "card_1"}, "x")
    assert "not available" in agent.check(unavailable, h, None)
    missing = call("get_order_details", {}, "x")
    assert "missing argument" in agent.check(missing, h, None)


def test_flags_off_means_no_guard():
    env = get_environment()
    a = PolicyAgent(tools=env.get_tools(), domain_policy=env.get_policy(), llm="x", llm_args={}, flags=frozenset())
    assert a.check(call(*RETURN, "x"), [], None) is None
    assert "<checklist>" not in a.system_prompt


@pytest.mark.parametrize("text,ok", [
    ("yes", True), ("Yes please proceed", True), ("No, wait", False), ("I'm not sure", False),
    ("what are the options?", False),
    # round-2 gate bug: "change" / "instead" / "actually" were treated as negations
    ("Yes, please change the address.", True),
    ("Yes, go ahead and exchange it instead of returning.", True),
    ("No problem, yes proceed.", True),
    ("Yes. Actually wait, no.", False),
    ("Please don't proceed yet.", False),
    # long simulated-customer replies from the dev split
    ("Yes, please go ahead and submit the exchange. Both items are covered, and I don't have any other items to add.",
     True),
    ("Yes, go ahead and process the return. The robotic vacuum and the air purifier, nothing else.", True),
    ("Hold on, I want to check something first.", False),
])
def test_affirmation(text, ok):
    assert is_affirmation(text) is ok


def test_write_guard_requires_completeness_question_before_one_shot_write():
    env = get_environment()
    a = PolicyAgent(tools=env.get_tools(), domain_policy=env.get_policy(), llm="x", llm_args={},
                    flags=frozenset({"write_guard"}))
    exch = ("exchange_delivered_order_items", {"order_id": "#W1", "item_ids": ["i1"], "new_item_ids": ["i2"],
                                               "payment_method_id": "card_1"})
    plain = ask("I will exchange item i1 in order #W1 for i2, paid with card_1. Proceed?")
    h = authed([plain, UserMessage(role="user", content="yes")])
    assert "only be done once" in a.check(call(*exch, "x"), h, None)
    full = ask("Exchange i1 -> i2 in order #W1 via card_1. This can only be done once per order: is that the "
               "complete list of items? Proceed?")
    h2 = authed([full, UserMessage(role="user", content="Yes, that's everything.")])
    assert a.check(call(*exch, "x"), h2, None) is None
    again = h2 + [call(*exch, "w"), result("w", ORDER), full, UserMessage(role="user", content="yes")]
    assert "cannot run twice" in a.check(call(*exch, "z"), again, None)


def test_write_guard_checks_gift_card_balance():
    env = get_environment()
    a = PolicyAgent(tools=env.get_tools(), domain_policy=env.get_policy(), llm="x", llm_args={},
                    flags=frozenset({"write_guard"}))
    user = {"user_id": "u1", "payment_methods": {"gift_card_1": {"source": "gift_card", "balance": 5.0}}}
    prod = {"product_id": "p1", "variants": {"i2": {"item_id": "i2", "available": True, "price": 30.0}}}
    exch = ("exchange_delivered_order_items", {"order_id": "#W1", "item_ids": ["i1"], "new_item_ids": ["i2"],
                                               "payment_method_id": "gift_card_1"})
    h = [call("find_user_id_by_email", {"email": "a"}, "c0"), result("c0", "u1"),
         call("get_user_details", {"user_id": "u1"}, "c3"), result("c3", user),
         call("get_order_details", {"order_id": "#W1"}, "c1"), result("c1", ORDER),
         call("get_product_details", {"product_id": "p1"}, "c2"), result("c2", prod),
         ask("Exchange i1 for i2 in #W1 with gift_card_1; it can only be done once, is that all items?"),
         UserMessage(role="user", content="yes")]
    assert "balance" in a.check(call(*exch, "x"), h, None)


def test_claim_check_block_on_text_reply_does_not_crash(monkeypatch):
    """INC-10: a guard that blocks a text-only reply used to index msg.tool_calls[0] and raise TypeError."""
    import types

    import support_evals.bench.agents as agents_mod

    env = get_environment()
    a = PolicyAgent(tools=env.get_tools(), domain_policy=env.get_policy(), llm="x", llm_args={},
                    flags=frozenset(ALL_FLAGS) | {"planner_r3", "claim_check"})
    replies = iter([AssistantMessage(role="assistant", content="Your return has been processed."),
                    AssistantMessage(role="assistant", content="Your return has been processed."),
                    AssistantMessage(role="assistant", content="Let me submit that now.")])
    seen = []

    def fake_generate(**kw):
        seen.append(kw["messages"][-1])
        return next(replies)

    monkeypatch.setattr(agents_mod, "generate", fake_generate)
    state = types.SimpleNamespace(messages=authed(), system_messages=[])
    out = a._generate_next_message(UserMessage(role="user", content="Is it done?"), state)
    assert out.content == "Let me submit that now."
    assert [g["tool"] for g in a.guard_log] == [None, None]
    assert "Your proposed reply" in seen[-1].content


def test_fresh_affirmation_allows_lookup_after_yes():
    h = [UserMessage(role="user", content="yes"), call("get_product_details", {"product_id": "p1"}, "c"), result("c", PRODUCT)]
    assert has_fresh_affirmation(h)


def test_claim_check_blocks_unexecuted_done_claims():
    env = get_environment()
    a = PolicyAgent(tools=env.get_tools(), domain_policy=env.get_policy(), llm="x", llm_args={},
                    flags=frozenset(ALL_FLAGS) | {"planner_r3", "claim_check"})
    claim = AssistantMessage(role="assistant", content="Your order has been cancelled.")
    h = authed([UserMessage(role="user", content="yes")])
    assert "no write tool call" in a.check(claim, h, None)
    done = h + [call("cancel_pending_order", {"order_id": "#W1", "reason": "no longer needed"}, "w"), result("w", ORDER)]
    assert a.check(claim, done, None) is None
    assert "Track every request" in a.system_prompt

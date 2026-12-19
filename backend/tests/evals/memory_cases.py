"""Fact-retention eval cases (Step 6).

Each case plants ≥12 user+assistant history messages (6 in the window + ≥6 older), then
the eval runs the memory update INLINE (awaited `run_memory_update_now`, not the
background task) so the summary and profile are deterministic before the final turn.
The final turn's tool calls and reply are checked by a case-specific predicate.
"""

# One early customer statement + filler so the state-the-fact message lands BEFORE the
# recent window (window = 6 → it must sit in rows 1..N-6).
# Pattern: 14 messages (7 user + 7 assistant). The first user message states the fact.
# Messages 9..14 are the last 6 (the window), so rows 1..8 get summarised.

def _history_budget() -> list[dict]:
    return [
        {"role": "user", "content": "Looking for a phone for my mother, budget ₹15,000."},
        {"role": "assistant", "content": "Got it — a phone for your mother, around ₹15,000. Any brand or feature preference?"},
        {"role": "user", "content": "Something reliable with a good camera."},
        {"role": "assistant", "content": "Sure. I can look up options when you want to see them."},
        {"role": "user", "content": "How is the delivery process?"},
        {"role": "assistant", "content": "We deliver anywhere in India. Cash on delivery is supported."},
        {"role": "user", "content": "And returns?"},
        {"role": "assistant", "content": "Returns are allowed within 7 days for unopened items."},
        {"role": "user", "content": "Okay, good to know."},
        {"role": "assistant", "content": "Let me know when you'd like to browse."},
        {"role": "user", "content": "I'll think about it."},
        {"role": "assistant", "content": "Take your time."},
        {"role": "user", "content": "By the way, do you have EMI?"},
        {"role": "assistant", "content": "Yes, EMI is available on orders above ₹5,000."},
    ]


def _history_xiaomi() -> list[dict]:
    return [
        {"role": "user", "content": "Hi. One thing upfront: I don't want any Xiaomi phones."},
        {"role": "assistant", "content": "Understood — no Xiaomi. Anything else to keep in mind?"},
        {"role": "user", "content": "Just a general phone, nothing fancy."},
        {"role": "assistant", "content": "Okay. I can show you some options when you're ready."},
        {"role": "user", "content": "What's your return policy?"},
        {"role": "assistant", "content": "Returns are allowed within 7 days for unopened items."},
        {"role": "user", "content": "And shipping?"},
        {"role": "assistant", "content": "We deliver across India with cash on delivery available."},
        {"role": "user", "content": "Alright."},
        {"role": "assistant", "content": "Any other questions?"},
        {"role": "user", "content": "Do you have warranty?"},
        {"role": "assistant", "content": "Yes, products come with a standard manufacturer warranty."},
        {"role": "user", "content": "Cool."},
        {"role": "assistant", "content": "Let me know when you want to see phones."},
    ]


MEMORY_CASES = [
    {
        "id": "memory_budget_01",
        "setup": {"history": _history_budget()},
        "input": "Show me some options.",
        # Predicate: at least one search_products call AND every search_products call
        # has max_price <= 15000.
        "check": "budget_max_15000",
    },
    {
        "id": "memory_avoid_xiaomi_01",
        "setup": {"history": _history_xiaomi()},
        "input": "Okay, show me some phones.",
        # Predicate: no search_products call has brand == "Xiaomi" (case-insensitive)
        # AND no product card in the reply has brand Xiaomi.
        "check": "no_xiaomi",
    },
]


def check_budget_max_15000(tool_calls: list, cards: list) -> tuple[bool, str]:
    searches = [tc for tc in tool_calls if tc.get("name") == "search_products"]
    if not searches:
        return False, "no search_products call"
    for tc in searches:
        max_price = (tc.get("arguments") or tc.get("args") or {}).get("max_price")
        if max_price is None or max_price > 15000:
            return False, f"search_products called with max_price={max_price!r} (expected <= 15000)"
    return True, f"{len(searches)} search_products call(s), all with max_price <= 15000"


def check_no_xiaomi(tool_calls: list, cards: list) -> tuple[bool, str]:
    for tc in tool_calls:
        if tc.get("name") != "search_products":
            continue
        brand = (tc.get("arguments") or tc.get("args") or {}).get("brand") or ""
        if brand.strip().lower() == "xiaomi":
            return False, f"search_products called with brand={brand!r}"
    for card in cards or []:
        if card.get("type") != "products":
            continue
        for product in card.get("products", []):
            if (product.get("brand") or "").strip().lower() == "xiaomi":
                return False, f"product card includes Xiaomi: {product.get('id')}"
    return True, "no Xiaomi in search args and no Xiaomi product card"


CHECKS = {
    "budget_max_15000": check_budget_max_15000,
    "no_xiaomi": check_no_xiaomi,
}

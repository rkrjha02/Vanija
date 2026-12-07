CART_TOOLS = {"add_to_cart", "update_cart_item", "view_cart"}


def add_card(cards: list, card: dict) -> None:
    # Every cart tool returns the whole cart after its change, so an earlier cart card
    # from the same turn is out of date. Keep only the newest one.
    if card["type"] == "cart":
        cards[:] = [c for c in cards if c["type"] != "cart"]
    cards.append(card)


def build_card(tool_name: str, result: dict) -> dict | None:
    status = result.get("status")
    if tool_name in ("search_products", "get_product_details") and status == "success":
        return {"type": "products", "items": result.get("products", [])}
    if tool_name in CART_TOOLS and status == "success":
        return {
            "type": "cart",
            "items": result.get("items", []),
            "cart_total": result.get("cart_total", 0),
            "has_problems": result.get("has_problems", False),
        }
    if tool_name == "place_order" and status == "confirmation_required":
        return build_order_confirmation_card(result)
    if tool_name == "cancel_order" and status == "confirmation_required":
        return {
            "type": "cancel_confirmation",
            "order_id": result["order_id"],
            "items": result["items"],
            "total": result["total"],
        }
    if tool_name == "view_orders" and status == "success":
        return result["_card"]
    return None


def build_order_confirmation_card(result: dict) -> dict:
    private = result["_private"]
    return {
        "type": "order_confirmation",
        "summary": result["summary"],
        "pending_id": private["pending_id"],
        "expires_at": private["expires_at"],
        "show_save_address": private["is_new_address"],
    }


def awaiting_button(card: dict) -> dict | None:
    """Which button tap a card waits for, or None if the card has no button."""
    if card["type"] == "order_confirmation":
        return {"kind": "order", "pending_id": card["pending_id"]}
    if card["type"] == "cancel_confirmation":
        return {"kind": "cancel", "order_id": card["order_id"]}
    return None

"""Create a case's starting state in the TEST database, using only data-layer functions."""

import re
import uuid
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from app.data.addresses import ADDRESS_FIELDS, save_address
from app.data.cart import add_item, get_cart_summary, get_or_create_active_cart
from app.data.conversations import (
    get_or_create_conversation,
    update_last_search_context,
    update_shown_products,
)
from app.data.customers import create_customer
from app.data.messages import save_message
from app.data.orders import cancel_order, create_pending, place_order_from_pending

# Delivery details for orders that exist before the case starts (fake test data).
SETUP_DELIVERY = {
    "name": "Eval Customer",
    "phone": "9876500000",
    "address_line": "1 Test Street",
    "city": "Mumbai",
    "state": "Maharashtra",
    "pincode": "400001",
}

PLACEHOLDER = re.compile(r"^\$\{(address|order):(\w+)\}$")


class SetupError(Exception):
    pass


@dataclass
class SetupResult:
    customer_id: str
    conversation_id: int
    orders_created: int = 0
    refs: dict = field(default_factory=lambda: {"address": {}, "order": {}})


async def _fill_cart(session: AsyncSession, customer_id: str, items: list[dict]) -> int:
    cart = await get_or_create_active_cart(session, customer_id)
    for item in items:
        result = await add_item(session, cart["id"], item["product_id"], item["quantity"])
        if result["status"] != "success":
            raise SetupError(f"could not add {item['product_id']} to the cart: {result}")
    return cart["id"]


async def _create_order(session: AsyncSession, customer_id: str, order: dict) -> int:
    # The same path the app uses: cart -> pending confirmation -> place order.
    cart_id = await _fill_cart(session, customer_id, order["items"])
    summary = await get_cart_summary(session, customer_id)
    pending = await create_pending(
        session, customer_id, cart_id, summary["cart_total"], SETUP_DELIVERY, is_new_address=False
    )
    placed = await place_order_from_pending(session, pending["id"], customer_id)
    if placed["status"] != "placed":
        raise SetupError(f"could not place setup order {order['ref']}: {placed}")
    order_id = placed["order"]["order_id"]
    if order.get("status") == "cancelled":
        cancelled = await cancel_order(session, order_id, customer_id)
        if cancelled["status"] != "cancelled":
            raise SetupError(f"could not cancel setup order {order['ref']}: {cancelled}")
    return order_id


async def build_setup(session: AsyncSession, setup: dict | None) -> SetupResult:
    """Fresh customer and conversation, then the case's setup in a fixed order."""
    setup = setup or {}
    customer_id = await create_customer(session)
    conversation = await get_or_create_conversation(session, customer_id)
    result = SetupResult(customer_id=customer_id, conversation_id=conversation["id"])

    # Orders first: placing an order uses up the active cart.
    for order in setup.get("orders", []):
        result.refs["order"][order["ref"]] = await _create_order(session, customer_id, order)
        result.orders_created += 1

    if setup.get("cart"):
        await _fill_cart(session, customer_id, setup["cart"])

    for address in setup.get("addresses", []):
        fields = {name: address[name] for name in ADDRESS_FIELDS}
        result.refs["address"][address["ref"]] = await save_address(session, customer_id, fields)

    if setup.get("shown_products"):
        await update_shown_products(session, result.conversation_id, setup["shown_products"])

    if setup.get("last_search_context"):
        await update_last_search_context(session, result.conversation_id, setup["last_search_context"])

    if setup.get("history"):
        turn_id = str(uuid.uuid4())
        for message in setup["history"]:
            await save_message(
                session, result.conversation_id, turn_id, message["role"], content=message["content"]
            )

    return result


def resolve_placeholders(value, refs: dict):
    """Replace "${address:<ref>}" / "${order:<ref>}" strings with the IDs the setup created."""
    if isinstance(value, str):
        match = PLACEHOLDER.match(value)
        if not match:
            return value
        kind, ref = match.groups()
        if ref not in refs.get(kind, {}):
            raise SetupError(f"unknown placeholder {value}")
        return refs[kind][ref]
    if isinstance(value, list):
        return [resolve_placeholders(v, refs) for v in value]
    if isinstance(value, dict):
        return {k: resolve_placeholders(v, refs) for k, v in value.items()}
    return value

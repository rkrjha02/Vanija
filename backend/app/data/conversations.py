from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.models import Conversation


async def get_or_create_conversation(
    session: AsyncSession, customer_id: str
) -> dict:
    result = await session.execute(
        select(Conversation).where(Conversation.customer_id == customer_id)
    )
    conv = result.scalar_one_or_none()

    if conv is None:
        conv = Conversation(customer_id=customer_id, shown_products=[])
        session.add(conv)
        await session.commit()
        await session.refresh(conv)

    return {
        "id": conv.id,
        "customer_id": conv.customer_id,
        "shown_products": conv.shown_products or [],
        "last_search_context": conv.last_search_context,
    }


async def update_shown_products(
    session: AsyncSession, conversation_id: int, shown_products: list
) -> None:
    await session.execute(
        update(Conversation)
        .where(Conversation.id == conversation_id)
        .values(shown_products=shown_products)
    )
    await session.commit()


async def update_last_search_context(
    session: AsyncSession, conversation_id: int, search_context: dict
) -> None:
    await session.execute(
        update(Conversation)
        .where(Conversation.id == conversation_id)
        .values(last_search_context=search_context)
    )
    await session.commit()


async def get_summary_state(
    session: AsyncSession, conversation_id: int
) -> tuple[str | None, int | None]:
    """Current summary text and summary_upto_message_id for this conversation."""
    result = await session.execute(
        select(Conversation.summary, Conversation.summary_upto_message_id)
        .where(Conversation.id == conversation_id)
    )
    row = result.one_or_none()
    if row is None:
        return None, None
    return row[0], row[1]


async def update_summary_if_unchanged(
    session: AsyncSession,
    conversation_id: int,
    seen_upto: int | None,
    new_summary: str,
    new_upto: int,
) -> bool:
    """Optimistic update: only write if summary_upto_message_id is still `seen_upto`.

    Returns True when the row was updated. False means another run already advanced the
    summary, and the caller should NOT save the profile (to keep summary and profile
    consistent with each other).
    """
    # COALESCE so NULL compares equal to -1 (the "never summarised" sentinel).
    seen_match = -1 if seen_upto is None else seen_upto
    result = await session.execute(
        update(Conversation)
        .where(
            Conversation.id == conversation_id,
            func.coalesce(Conversation.summary_upto_message_id, -1) == seen_match,
        )
        .values(summary=new_summary, summary_upto_message_id=new_upto)
    )
    await session.commit()
    return result.rowcount == 1

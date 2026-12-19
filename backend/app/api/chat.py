import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.errors import classify_error, masked_detail, message_for
from app.agent.loop import run_agent_loop
from app.agent.memory import maybe_run_memory_update
from app.auth.dependencies import get_current_customer
from app.config import settings
from app.data.conversations import get_or_create_conversation
from app.data.customers import get_customer
from app.data.database import get_db
from app.data.locking import LockTimeoutError, customer_lock
from app.data.products import check_and_reset_daily_stock
from app.data.rate_limits import (
    check_and_increment_customer_rate,
    check_and_increment_global_daily,
)

logger = logging.getLogger(__name__)

LOCK_BUSY_REPLY = "I'm still working on your previous message. Please send your message again in a moment."

router = APIRouter()


class ChatRequest(BaseModel):
    message: str


@router.post("/chat")
async def send_message(
    req: ChatRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    current: dict = Depends(get_current_customer),
    session: AsyncSession = Depends(get_db),
):
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty")

    await check_and_reset_daily_stock(session)

    if len(req.message) > settings.max_message_length:
        raise HTTPException(
            status_code=400,
            detail=f"Message is too long. Please keep it under {settings.max_message_length:,} characters.",
        )

    customer_id = current["customer_id"]
    customer = await get_customer(session, customer_id)
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")

    if not await check_and_increment_global_daily(
        session, max_messages=settings.global_daily_message_limit,
    ):
        return JSONResponse(
            status_code=429,
            content={
                "reply_text": "Our demo has reached its daily limit. Please try again tomorrow.",
                "cards": [],
            },
        )

    if not await check_and_increment_customer_rate(
        session, customer_id,
        max_messages=settings.customer_hourly_message_limit,
    ):
        return JSONResponse(
            status_code=429,
            content={
                "reply_text": "You've sent a lot of messages. Please wait before continuing.",
                "cards": [],
            },
        )

    store = getattr(request.app.state, "store", None) if settings.memory_enabled else None

    try:
        async with customer_lock(customer_id):
            result = await run_agent_loop(session, customer_id, req.message.strip(), store=store)
            # Schedule the memory update AFTER the reply has been saved and before
            # the session closes, so the conversation id is known. The task opens
            # its own DB session; it never touches this one.
            if store is not None:
                conv = await get_or_create_conversation(session, customer_id)
                background_tasks.add_task(
                    maybe_run_memory_update, customer_id, conv["id"], store,
                )
    except LockTimeoutError:
        return {"reply_text": LOCK_BUSY_REPLY, "cards": []}
    except Exception as e:
        # Last resort: a failure outside the agent loop (the lock, the guardrail,
        # the database). run_agent_loop answers and saves its own failures, so
        # nothing is saved here: the session may be unusable.
        category = classify_error(e)
        logger.error("Chat request failed (%s): %s", category, masked_detail(e))
        return {"reply_text": message_for(category), "cards": []}

    return result

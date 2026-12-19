from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.loop import resume_after_button
from app.agent.memory import maybe_run_memory_update
from app.auth.dependencies import get_current_customer
from app.config import settings
from app.data.conversations import get_or_create_conversation
from app.data.customers import get_customer
from app.data.database import get_db
from app.data.locking import customer_lock

router = APIRouter()


class ConfirmOrderRequest(BaseModel):
    pending_id: int
    save_address: bool = False


class ConfirmCancelRequest(BaseModel):
    order_id: int


async def _require_customer(session: AsyncSession, customer_id: str) -> None:
    if not await get_customer(session, customer_id):
        raise HTTPException(status_code=404, detail="Customer not found")


async def _schedule_memory_update(
    request: Request,
    background_tasks: BackgroundTasks,
    session: AsyncSession,
    customer_id: str,
) -> None:
    if not settings.memory_enabled:
        return
    store = getattr(request.app.state, "store", None)
    if store is None:
        return
    conv = await get_or_create_conversation(session, customer_id)
    background_tasks.add_task(maybe_run_memory_update, customer_id, conv["id"], store)


@router.post("/orders/confirm")
async def confirm_order_endpoint(
    req: ConfirmOrderRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    current: dict = Depends(get_current_customer),
    session: AsyncSession = Depends(get_db),
):
    customer_id = current["customer_id"]
    await _require_customer(session, customer_id)
    async with customer_lock(customer_id):
        result = await resume_after_button(session, customer_id, {
            "kind": "order", "pending_id": req.pending_id, "save_address": req.save_address,
        })
        await _schedule_memory_update(request, background_tasks, session, customer_id)
        return result


@router.post("/orders/cancel")
async def confirm_cancel_endpoint(
    req: ConfirmCancelRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    current: dict = Depends(get_current_customer),
    session: AsyncSession = Depends(get_db),
):
    customer_id = current["customer_id"]
    await _require_customer(session, customer_id)
    async with customer_lock(customer_id):
        result = await resume_after_button(session, customer_id, {
            "kind": "cancel", "order_id": req.order_id,
        })
        await _schedule_memory_update(request, background_tasks, session, customer_id)
        return result

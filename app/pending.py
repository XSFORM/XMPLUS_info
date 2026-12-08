"""Заявки дилеров, ожидающие обработки: закреп сообщения, напоминания, раздел «📥 Заявки»."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from sqlalchemy import select

from app.config import settings
from app.db import SessionLocal, PendingRequest, DealerOrder, Payment, Item
from app.utils import now_tz

log = logging.getLogger(__name__)

KIND_TITLES = {"order": "📦 Заказ ключей", "renew": "📩 Продление", "payment": "💵 Оплата"}

# Напоминать, если заявка висит дольше REMIND_AFTER; повторять каждые REMIND_EVERY;
# только в «дневные» часы [QUIET_END, QUIET_START).
REMIND_AFTER = timedelta(hours=2)
REMIND_EVERY = timedelta(hours=2)
QUIET_START = 23
QUIET_END = 9


def _now_local() -> datetime:
    return now_tz().replace(tzinfo=None)


def _owner() -> int | None:
    return int(settings.OWNER_CHAT_ID) if settings.OWNER_CHAT_ID else None


def action_kb(kind: str, ref_id: int) -> InlineKeyboardMarkup:
    """Те же кнопки, что и в исходной заявке."""
    if kind == "order":
        rows = [[InlineKeyboardButton(text="▶️ Выполнить", callback_data=f"oful:{ref_id}")]]
    elif kind == "renew":
        rows = [[
            InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"rreq:ok:{ref_id}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rreq:no:{ref_id}"),
        ]]
    else:
        rows = [[
            InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"pay:ok:{ref_id}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"pay:no:{ref_id}"),
        ]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def age_text(created: datetime) -> str:
    mins = int((_now_local() - created).total_seconds() // 60)
    if mins < 60:
        return f"{max(mins, 0)} мин"
    h, m = divmod(mins, 60)
    if h < 24:
        return f"{h} ч {m} мин" if m else f"{h} ч"
    d, h = divmod(h, 24)
    return f"{d} дн {h} ч" if h else f"{d} дн"


async def track_request(bot: Bot, kind: str, ref_id: int, dealer_title: str, summary: str, msg) -> None:
    """Запомнить новую заявку и закрепить её сообщение у админа."""
    msg_id = getattr(msg, "message_id", None)
    try:
        async with SessionLocal() as session:
            session.add(PendingRequest(
                kind=kind, ref_id=ref_id, dealer_title=dealer_title, summary=summary[:1024],
                admin_msg_id=msg_id, created_at=_now_local(),
            ))
            await session.commit()
    except Exception as e:
        log.warning("track_request failed: %s", e)
    owner = _owner()
    if owner and msg_id:
        try:
            await bot.pin_chat_message(owner, msg_id, disable_notification=True)
        except Exception as e:
            log.warning("pin failed: %s", e)


async def resolve_request(bot: Bot, kind: str, ref_id: int) -> None:
    """Заявка обработана: снять отметку и открепить сообщение."""
    try:
        async with SessionLocal() as session:
            rows = (await session.execute(
                select(PendingRequest).where(
                    PendingRequest.kind == kind, PendingRequest.ref_id == ref_id, PendingRequest.done == 0,
                )
            )).scalars().all()
            msg_ids = [r.admin_msg_id for r in rows if r.admin_msg_id]
            for r in rows:
                r.done = 1
            await session.commit()
    except Exception as e:
        log.warning("resolve_request failed: %s", e)
        return
    owner = _owner()
    for mid in msg_ids:
        try:
            await bot.unpin_chat_message(owner, message_id=mid)
        except Exception:
            pass


async def _still_pending(r: PendingRequest) -> bool:
    """Проверка по исходной таблице — вдруг заявку уже закрыли другим путём."""
    async with SessionLocal() as session:
        if r.kind == "order":
            return (await session.get(DealerOrder, r.ref_id)) is not None
        if r.kind == "payment":
            p = await session.get(Payment, r.ref_id)
            return bool(p and p.status == "pending")
        return (await session.get(Item, r.ref_id)) is not None


async def list_pending(bot: Bot | None = None) -> list[PendingRequest]:
    async with SessionLocal() as session:
        rows = (await session.execute(
            select(PendingRequest).where(PendingRequest.done == 0).order_by(PendingRequest.created_at.asc())
        )).scalars().all()
    alive = []
    for r in rows:
        if await _still_pending(r):
            alive.append(r)
        elif bot:
            await resolve_request(bot, r.kind, r.ref_id)
    return alive


async def remind_pending(bot: Bot) -> None:
    """Планировщик: повторно присылает зависшие заявки (внизу чата, со звуком)."""
    if settings.BOT_MODE == "dealer":
        return
    owner = _owner()
    if not owner:
        return
    now = _now_local()
    if not (QUIET_END <= now.hour < QUIET_START):
        return
    for r in await list_pending(bot):
        if now - r.created_at < REMIND_AFTER:
            continue
        if r.last_reminded_at and now - r.last_reminded_at < REMIND_EVERY:
            continue
        try:
            await bot.send_message(
                owner,
                f"⏰ Заявка ждёт уже {age_text(r.created_at)}!\n\n{r.summary}",
                reply_markup=action_kb(r.kind, r.ref_id),
            )
        except Exception as e:
            log.warning("remind_pending send failed: %s", e)
            continue
        async with SessionLocal() as session:
            row = await session.get(PendingRequest, r.id)
            if row:
                row.last_reminded_at = now
                await session.commit()

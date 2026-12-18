from __future__ import annotations

import asyncio, logging, html, calendar
from datetime import datetime, timezone, timedelta

from aiogram import Router, Bot, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext
from sqlalchemy import select, delete

from app.db import SessionLocal, Item, Dealer, get_price, apply_balance_change, MAIN_CODE, get_dealer
from app.config import settings
from app.states import RenewStates, DeleteStates
from app.keyboards import confirm_kb, choose_by_due_kb, main_menu_kb
from app.utils import parse_datetime_human, fmt_dt_human, now_tz, to_tz, tz_offset_str
from app.bot import _notify_fail
from app.pricing import log_client_income
from app.pending import resolve_request
from app.apps import app_icon, app_short, uid_str


log = logging.getLogger(__name__)

router = Router()

# ==== Продление (/renew) — только админ ====

def add_months(dt: datetime, months: int = 1) -> datetime:
    y = dt.year + (dt.month - 1 + months) // 12
    m = (dt.month - 1 + months) % 12 + 1
    last_day = calendar.monthrange(y, m)[1]
    d = min(dt.day, last_day)
    return dt.replace(year=y, month=m, day=d)


@router.message(Command("renew"))
@router.message(F.text.in_(["/renew", "🔄 Продлить"]))
async def renew_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(RenewStates.waiting_userid)

    # Показать просроченных для быстрого выбора
    now = now_tz()
    async with SessionLocal() as session:
        result = await session.execute(
            select(Item).order_by(Item.due_date.asc())
        )
        items = result.scalars().all()
    expired = [it for it in items if to_tz(it.due_date) <= now]

    if expired:
        show = expired[:30]
        # Ровная таблица в <pre> + кнопки для быстрого выбора
        w_uid = max(len(uid_str(it)) for it in show)
        w_un = max(len(it.username or "") for it in show)
        w_cl = max(len(it.note or "") for it in show)
        rows = []
        buttons = []
        for it in show:
            uid = uid_str(it).ljust(w_uid)
            un = (it.username or "").ljust(w_un)
            cl = (it.note or "").ljust(w_cl)
            rows.append(f"{uid} | {un} | {cl}")
            # Кнопка — компактная
            btn_parts = [f"🔄 {app_icon(getattr(it, 'app', None))} {uid_str(it)}"]
            if it.username:
                btn_parts.append(it.username)
            if it.note:
                btn_parts.append(it.note)
            buttons.append([InlineKeyboardButton(
                text=" • ".join(btn_parts),
                callback_data=f"rnexp:{it.id}",
            )])
        table = "\n".join(rows)
        tail = f"\n(первые 30 из {len(expired)})" if len(expired) > 30 else ""
        kb = InlineKeyboardMarkup(inline_keyboard=buttons)
        await message.answer(
            f"⛔ Просроченные ({len(expired)}):{tail}\n"
            f"<pre>{html.escape(table)}</pre>\n"
            "Нажмите для продления:",
            parse_mode="HTML",
            reply_markup=kb,
        )

    await message.answer("Или введите USERID клиента вручную:")


@router.callback_query(F.data.startswith("rnexp:"))
async def renew_from_expired(cb: CallbackQuery, state: FSMContext) -> None:
    """Быстрое продление из списка просроченных."""
    await cb.answer()
    try:
        item_id = int(cb.data.split(":")[1])
    except Exception:
        return
    async with SessionLocal() as session:
        it = await session.get(Item, item_id)
    if not it:
        await cb.message.answer("Запись не найдена. Попробуйте /renew.")
        return
    await state.update_data(
        item_id=it.id, user_id=it.user_id,
        username=it.username, old_due=fmt_dt_human(it.due_date),
    )
    await state.set_state(RenewStates.waiting_new_due)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Подставить текущую", callback_data=f"renew:prefill:current:{it.id}")],
        [InlineKeyboardButton(text="Подставить +1 месяц", callback_data=f"renew:prefill:plus1m:{it.id}")],
    ])
    await cb.message.answer(
        "Клиент:\n"
        f"USERID: {uid_str(it)}\n"
        f"USERNAME: {it.username}\n"
        f"Текущая дата отключения: {fmt_dt_human(it.due_date)}",
        reply_markup=kb,
    )
    await cb.message.answer("Отправьте новую дату в формате:\nYYYY-MM-DD HH:MM:SS")

@router.message(RenewStates.waiting_userid)
async def renew_find_by_userid(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if not text.isdigit():
        await message.answer("USERID должен быть числом. Введите ещё раз или /cancel.")
        return
    uid = int(text)
    async with SessionLocal() as session:
        result = await session.execute(select(Item).where(Item.user_id == uid).order_by(Item.due_date.asc()))
        items = result.scalars().all()
    if not items:
        await message.answer("Записей с таким USERID не найдено. Проверьте число или /cancel.")
        return
    if len(items) == 1:
        it = items[0]
        await state.update_data(item_id=it.id, user_id=it.user_id, username=it.username, old_due=fmt_dt_human(it.due_date))
        await state.set_state(RenewStates.waiting_new_due)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Подставить текущую", callback_data=f"renew:prefill:current:{it.id}")],
            [InlineKeyboardButton(text="Подставить +1 месяц", callback_data=f"renew:prefill:plus1m:{it.id}")],
        ])
        await message.answer(
            "Клиент:\n"
            f"USERID: {uid_str(it)}\n"
            f"USERNAME: {it.username}\n"
            f"Текущая дата отключения: {fmt_dt_human(it.due_date)}",
            reply_markup=kb,
        )
        await message.answer("Отправьте новую дату в формате:\nYYYY-MM-DD HH:MM:SS")
        return
    kb = choose_by_due_kb("renew", items)
    await message.answer("Найдено несколько записей по этому USERID. Выберите запись по дате:", reply_markup=kb)

@router.callback_query(F.data.startswith("renew:choose:"))
async def renew_choose_item(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    try:
        item_id = int(cb.data.split(":")[-1])
    except Exception:
        return
    async with SessionLocal() as session:
        it = await session.get(Item, item_id)
    if not it:
        await cb.message.answer("Запись не найдена. Попробуйте снова /renew.")
        return
    await state.update_data(item_id=it.id, user_id=it.user_id, username=it.username, old_due=fmt_dt_human(it.due_date))
    await state.set_state(RenewStates.waiting_new_due)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Подставить текущую", callback_data=f"renew:prefill:current:{it.id}")],
        [InlineKeyboardButton(text="Подставить +1 месяц", callback_data=f"renew:prefill:plus1m:{it.id}")],
    ])
    await cb.message.answer(
        "Клиент:\n"
        f"USERID: {uid_str(it)}\n"
        f"USERNAME: {it.username}\n"
        f"Текущая дата отключения: {fmt_dt_human(it.due_date)}",
        reply_markup=kb,
    )
    await cb.message.answer("Отправьте новую дату в формате:\nYYYY-MM-DD HH:MM:SS")

@router.callback_query(F.data.startswith("renew:prefill:"))
async def renew_prefill(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    try:
        _, _, kind, item_id_str = cb.data.split(":")
        item_id = int(item_id_str)
    except Exception:
        await cb.message.answer("Ошибка выбора записи. Повторите /renew.")
        return

    async with SessionLocal() as session:
        it = await session.get(Item, item_id)
    if not it:
        await cb.message.answer("Запись не найдена. Повторите /renew.")
        return

    base_dt = to_tz(it.due_date)
    if kind == "plus1m":
        new_dt = add_months(base_dt, 1)
    else:
        new_dt = base_dt

    await state.clear()
    await cb.message.answer(
        _confirm_text(it, base_dt, new_dt),
        reply_markup=_renew_confirm_kb(it, new_dt),
    )


# ---- Подтверждение продления ----
# Всё нужное (ID записи, старая и новая дата) зашито прямо в кнопку, а не в FSM-состояние.
# Поэтому можно открыть несколько подтверждений подряд — каждая кнопка продлит именно
# свою запись. Если запись уже изменилась (повторное нажатие), продление не выполнится.

_renew_lock = asyncio.Lock()


def _ts(dt: datetime) -> int:
    return int(to_tz(dt).timestamp())


def _from_ts(ts: int) -> datetime:
    return to_tz(datetime.fromtimestamp(ts, timezone.utc))


def _confirm_text(it: Item, old_dt: datetime, new_dt: datetime) -> str:
    return (
        f"Подтвердите продление ({app_short(getattr(it, 'app', None))}):\n"
        f"USERID: {uid_str(it)}\n"
        f"USERNAME: {it.username}\n"
        f"Было: {fmt_dt_human(old_dt)}\n"
        f"Станет: {fmt_dt_human(new_dt)}"
    )


def _renew_confirm_kb(it: Item, new_dt: datetime) -> InlineKeyboardMarkup:
    old_ts, new_ts = _ts(it.due_date), _ts(new_dt)
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"cfr:ok:{it.id}:{new_ts}:{old_ts}"),
        InlineKeyboardButton(text="✏️ Изменить", callback_data=f"cfr:edit:{it.id}:{new_ts}"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="cfr:cancel"),
    ]])


async def _drop_buttons(cb: CallbackQuery) -> None:
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


@router.message(RenewStates.waiting_new_due)
async def renew_get_new_due(message: Message, state: FSMContext) -> None:
    s = (message.text or "").strip()
    dt = parse_datetime_human(s)
    if not dt:
        await message.answer("Неверный формат даты. Используйте YYYY-MM-DD HH:MM:SS.\nПопробуйте ещё раз или /cancel.")
        return
    data = await state.get_data()
    await state.clear()
    async with SessionLocal() as session:
        it = await session.get(Item, int(data["item_id"]))
    if not it:
        await message.answer("Запись не найдена. Повторите /renew.")
        return
    await message.answer(_confirm_text(it, it.due_date, dt), reply_markup=_renew_confirm_kb(it, dt))


@router.callback_query(F.data.startswith("cfr:edit:"))
async def renew_confirm_edit(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    _, _, sid, new_ts = cb.data.split(":")
    async with SessionLocal() as session:
        it = await session.get(Item, int(sid))
    if not it:
        await cb.message.answer("Запись не найдена. Повторите /renew.")
        return
    await _drop_buttons(cb)
    await state.set_state(RenewStates.waiting_new_due)
    await state.update_data(item_id=it.id, user_id=it.user_id, username=it.username,
                            old_due=fmt_dt_human(it.due_date))
    await cb.message.answer(
        f"USERID {uid_str(it)} ({it.username}).\nОтправьте новую дату в формате:\n"
        f"YYYY-MM-DD HH:MM:SS\nПодсказка: {fmt_dt_human(_from_ts(int(new_ts)))}",
    )


@router.callback_query(F.data == "cfr:cancel")
async def renew_confirm_cancel(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    await _drop_buttons(cb)
    await cb.message.answer("Отменено.")


@router.callback_query(F.data.in_(["cfr:ok", "cfr:edit"]))
async def renew_confirm_legacy(cb: CallbackQuery) -> None:
    """Кнопки из сообщений до обновления — без ID записи, их нельзя выполнить безопасно."""
    await cb.answer("Кнопка устарела", show_alert=False)
    await _drop_buttons(cb)
    await cb.message.answer("Эта кнопка устарела. Начните продление заново: 🔄 Продлить.")


@router.callback_query(F.data.startswith("cfr:ok:"))
async def renew_confirm(cb: CallbackQuery, bot: Bot) -> None:
    _, _, sid, new_ts, old_ts = cb.data.split(":")
    item_id, new_dt = int(sid), _from_ts(int(new_ts))
    new_due_str = fmt_dt_human(new_dt)
    async with _renew_lock:  # проверка + запись без вклинивания второго нажатия
        async with SessionLocal() as session:
            item = await session.get(Item, item_id)
            if not item:
                await cb.answer()
                await _drop_buttons(cb)
                await cb.message.answer("Запись не найдена.")
                return
            if _ts(item.due_date) != int(old_ts):
                await cb.answer("Уже продлено", show_alert=True)
                await _drop_buttons(cb)
                await cb.message.answer(
                    f"⚠️ USERID={uid_str(item)} уже изменён (сейчас до {fmt_dt_human(item.due_date)}).\n"
                    "Повторное продление не выполнено, деньги не начислены."
                )
                return
            item.due_date = new_dt
            item.notified_count = 0
            item.last_notified_at = None
            await session.commit()
            dealer_code = item.dealer
            item_user_id = uid_str(item)
            item_username = item.username
    await cb.answer()
    await _drop_buttons(cb)
    await resolve_request(bot, "renew", item_id)
    income = ""
    if not dealer_code or dealer_code == MAIN_CODE:
        income = await log_client_income(item, "key", f"Продление: USERID={item_user_id}")
    await cb.message.answer(
        f"✅ Продлено: USERID={item_user_id}, USERNAME={item_username}\nНовая дата DUE={new_due_str}" + income,
    )
    # Начислить долг дилеру за продление и уведомить его
    if dealer_code and dealer_code != MAIN_CODE:
        price = await get_price()
        new_balance = await apply_balance_change(
            dealer_code, price, "renewal", f"Продление: USERID={item_user_id}"
        )
        d = await get_dealer(dealer_code)
        if d and d.chat_id is not None:
            charge_line = ""
            if new_balance is not None:
                charge_line = f"\n\nНачислено: ${price:g}\nВаш долг: ${new_balance:g}"
            try:
                await bot.send_message(
                    d.chat_id,
                    "🔄 Клиент продлён\n\n"
                    f"USERID: {item_user_id}\n"
                    f"USERNAME: {item_username}\n"
                    f"Новая дата отключения: {new_due_str}"
                    + charge_line,
                )
            except Exception as e:
                await _notify_fail(bot, f"дилер {d.title}", e)

# ==== Удаление — только админ ====

@router.message(Command("delete"))
@router.message(F.text.in_(["/delete", "🗑 Удалить"]))
async def delete_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(DeleteStates.waiting_userid)
    await message.answer(
        "Укажи USERID клиента, которого нужно удалить.\n"
        "Если по USERID несколько записей — предложу выбрать по дате или удалить все сразу.",
    )

@router.message(DeleteStates.waiting_userid)
async def delete_by_userid(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if not text.isdigit():
        await message.answer("USERID должен быть числом. Введите ещё раз или /cancel.")
        return
    uid = int(text)
    async with SessionLocal() as session:
        result = await session.execute(select(Item).where(Item.user_id == uid).order_by(Item.due_date.asc()))
        items = result.scalars().all()
    if not items:
        await message.answer("По этому USERID записей нет. Проверьте число или /cancel.")
        return
    if len(items) == 1:
        it = items[0]
        preview = f"USERID={uid_str(it)}, USERNAME={it.username}, DUE={fmt_dt_human(it.due_date)}"
        await state.update_data(action="one", item_id=it.id, user_id=it.user_id)
        await state.set_state(DeleteStates.waiting_confirm)
        await message.answer("Удалить запись?\n" + preview, reply_markup=confirm_kb("cfd", show_edit=False))
        return
    extra = [InlineKeyboardButton(text="🗑 Удалить все записи этого USERID", callback_data=f"delete:all:{uid}")]
    kb = choose_by_due_kb("delete", items, extra_row=extra)
    await message.answer("Найдено несколько записей. Выберите запись по дате или удалите все:", reply_markup=kb)

@router.callback_query(F.data.startswith("delete:choose:"))
async def delete_choose_one(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    try:
        item_id = int(cb.data.split(":")[-1])
    except Exception:
        return
    async with SessionLocal() as session:
        it = await session.get(Item, item_id)
    if not it:
        await cb.message.answer("Запись не найдена. Попробуйте снова /delete.")
        return
    preview = f"USERID={uid_str(it)}, USERNAME={it.username}, DUE={fmt_dt_human(it.due_date)}"
    await state.update_data(action="one", item_id=it.id, user_id=it.user_id)
    await state.set_state(DeleteStates.waiting_confirm)
    await cb.message.answer("Удалить запись?\n" + preview, reply_markup=confirm_kb("cfd", show_edit=False))

@router.callback_query(F.data.startswith("delete:all:"))
async def delete_choose_all(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    try:
        uid = int(cb.data.split(":")[-1])
    except Exception:
        return
    await state.update_data(action="all", user_id=uid)
    await state.set_state(DeleteStates.waiting_confirm)
    await cb.message.answer(f"Удалить ВСЕ записи для USERID={uid}?", reply_markup=confirm_kb("cfd", show_edit=False))

@router.callback_query(F.data == "cfd:cancel")
async def delete_confirm_cancel(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    await state.clear()
    await cb.message.answer("Отменено.")


@router.callback_query(F.data == "cfd:ok", DeleteStates.waiting_confirm)
async def delete_confirm(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    data = await state.get_data()
    async with SessionLocal() as session:
        if data.get("action") == "one":
            await session.execute(delete(Item).where(Item.id == int(data["item_id"])))
            await session.commit()
            msg = f"🗑️ Удалено: запись USERID={data['user_id']}"
        else:
            await session.execute(delete(Item).where(Item.user_id == int(data["user_id"])))
            await session.commit()
            msg = f"🗑️ Удалены все записи для USERID={data['user_id']}"
    await state.clear()
    await cb.message.answer(msg)

from __future__ import annotations

import asyncio
import logging


from datetime import datetime, timezone, timedelta
import csv, io, html, json, os, re, signal, calendar, zipfile, shutil
from pathlib import Path
from typing import List

from aiogram import Router, Bot, F
from aiogram.filters import CommandStart, Command, BaseFilter
from aiogram.types import (
    Message,
    CallbackQuery,
    BotCommand,
    BotCommandScopeDefault,
    BotCommandScopeChat,
    ReplyKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardRemove,
    MenuButtonCommands,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BufferedInputFile,
)
from aiogram.fsm.state import StatesGroup, State

from app.states import (
    EditStates, DealerEditStates, DealerOrderStates,
    DealerRenewStates, DealerPayStates, OrderFulfillStates, RenewStates,
)
from app.keyboards import main_menu_kb, choose_by_due_kb, dealer_user_menu_kb
from app.pricing import price_for, fmt_money
from app.apps import (
    APPS, HAPP, SYS, app_code, app_label, app_short, app_icon,
    guess_app_by_uid, normalize_sys_code, sys_download_url, uid_str, APP_TAG,
)
from app.pending import track_request, resolve_request, list_pending, action_kb, age_text, KIND_TITLES as PENDING_TITLES
from aiogram.fsm.context import FSMContext

from sqlalchemy import select, delete, update

from aiogram.exceptions import TelegramForbiddenError, TelegramBadRequest

from app.db import (
    SessionLocal, engine, Item, RouterItem, Dealer, DealerOrder, BalanceTxn, PaymentMethod, PaymentVariant, Payment,
    get_price, set_price, apply_balance_change, MAIN_CODE, list_dealers, get_dealer,
    list_payment_methods, get_payment_method,
    list_payment_variants, get_payment_variant,
)
from app.config import settings
from app.utils import (
    parse_amount,
    parse_datetime_human,
    fmt_dt_human,
    now_tz,
    to_tz,
    tz_offset_str,
    get_active_timezone_name,
    set_active_timezone_name,
)

router = Router()

log = logging.getLogger(__name__)


async def _get_order(oid: str):
    """Fetch DealerOrder by id, return dict-like or None."""
    try:
        order_id = int(oid)
    except (ValueError, TypeError):
        return None
    async with SessionLocal() as session:
        row = (await session.execute(
            select(DealerOrder).where(DealerOrder.id == order_id)
        )).scalars().first()
        if not row:
            return None
        return {
            "id": row.id,
            "dealer_code": row.dealer_code,
            "dealer_title": row.dealer_title,
            "dealer_chat_id": row.dealer_chat_id,
            "names": json.loads(row.names_json),
            "fulfilled": row.fulfilled,
            "app": app_code(getattr(row, "app", None)),
        }


async def _update_order_fulfilled(oid: str, fulfilled: int) -> None:
    """Update fulfilled counter in DB."""
    async with SessionLocal() as session:
        await session.execute(
            update(DealerOrder).where(DealerOrder.id == int(oid)).values(fulfilled=fulfilled)
        )
        await session.commit()


async def _delete_order(oid: str) -> None:
    """Delete completed order from DB."""
    async with SessionLocal() as session:
        await session.execute(
            delete(DealerOrder).where(DealerOrder.id == int(oid))
        )
        await session.commit()


async def _notify_fail(bot: Bot, dest_name: str, err: Exception) -> None:
    """Логировать ошибку отправки и уведомить админа."""
    log.warning("send_message to %s failed: %s", dest_name, err)
    owner = int(settings.OWNER_CHAT_ID) if settings.OWNER_CHAT_ID else None
    if owner:
        try:
            await bot.send_message(
                owner,
                f"\u26a0\ufe0f \u041d\u0435 \u0443\u0434\u0430\u043b\u043e\u0441\u044c \u043e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u044c \u0441\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435: {dest_name}\n\u041f\u0440\u0438\u0447\u0438\u043d\u0430: {err}",
            )
        except Exception:
            pass


# Команды меню в зависимости от режима
BOT_COMMANDS_ADMIN = [
    BotCommand(command="start", description="Запуск бота"),
    BotCommand(command="help", description="Справка по командам"),
    BotCommand(command="add", description="Добавить (мастер: USERID → USERNAME → дата/время)"),
    BotCommand(command="renew", description="Продлить по USERID"),
    BotCommand(command="delete", description="Удалить по USERID (с подтверждением)"),
    BotCommand(command="list", description="Список (отсортировано по дате)"),
    BotCommand(command="disabled", description="Список отключённых (просроченных)"),
    BotCommand(command="next", description="Ближайшие истечения"),
    BotCommand(command="dealers", description="Раздел диллеры"),
    BotCommand(command="balance", description="Балансы и долги дилеров"),
    BotCommand(command="pay", description="Методы оплаты"),
    BotCommand(command="edit", description="Редактировать ключ"),
    BotCommand(command="status", description="Статус бота"),
    BotCommand(command="backup", description="Бэкап базы данных"),
    BotCommand(command="services", description="Сервисы (VPS, домены) — напоминания об оплате"),
    BotCommand(command="income", description="Доходы и расходы"),
    BotCommand(command="requests", description="Необработанные заявки дилеров"),
    BotCommand(command="topay", description="Сервисы, которые пора оплатить"),
    BotCommand(command="timezone", description="Показать/сменить локальное время (TZ)"),
    BotCommand(command="cancel", description="Отменить текущий ввод"),
    BotCommand(command="menu", description="Показать клавиатуру"),
    BotCommand(command="hide", description="Скрыть клавиатуру"),
]
BOT_COMMANDS_DEALER = [
    BotCommand(command="start", description="Запуск бота"),
    BotCommand(command="help", description="Справка по командам"),
    BotCommand(command="list", description="Список (только ваши записи)"),
    BotCommand(command="disabled", description="Список отключённых (только ваши)"),
    BotCommand(command="next", description="Ближайшие 3 дня (только ваши)"),
    BotCommand(command="renew", description="Запрос на продление клиента"),
    BotCommand(command="order", description="Заказать новые ключи"),
    BotCommand(command="edit", description="Изменить имя клиента"),
    BotCommand(command="balance", description="Ваш баланс (долг)"),
    BotCommand(command="pay", description="Оплата и реквизиты"),
    BotCommand(command="status", description="Статус"),
]

def is_dealer_mode() -> bool:
    return settings.BOT_MODE == "dealer"


# ====== Роли пользователей и контроль доступа (единый бот) ======

async def resolve_role(user_id: int) -> str:
    """
    Роль: 'owner' (администратор), 'dealer' (дилер из БД) или 'none' (нет доступа).
    В legacy dealer-контейнере владелец = сам дилер, остальные — 'none'.
    """
    if settings.OWNER_CHAT_ID and str(user_id) == str(settings.OWNER_CHAT_ID):
        return "owner"
    if is_dealer_mode():
        return "none"
    async with SessionLocal() as session:
        found = (await session.execute(select(Dealer.id).where(Dealer.chat_id == user_id))).first()
    return "dealer" if found else "none"


async def dealer_by_chat(user_id: int) -> Dealer | None:
    """Дилер по его Telegram chat_id."""
    async with SessionLocal() as session:
        return (await session.execute(select(Dealer).where(Dealer.chat_id == user_id))).scalars().first()


class IsOwner(BaseFilter):
    """Пропускает только администратора."""
    async def __call__(self, event) -> bool:
        u = getattr(event, "from_user", None)
        return u is not None and (await resolve_role(u.id)) == "owner"


class IsDealer(BaseFilter):
    """Пропускает только дилеров."""
    async def __call__(self, event) -> bool:
        u = getattr(event, "from_user", None)
        return u is not None and (await resolve_role(u.id)) == "dealer"


class IsGuest(BaseFilter):
    """Пропускает тех, у кого нет доступа."""
    async def __call__(self, event) -> bool:
        u = getattr(event, "from_user", None)
        return u is not None and (await resolve_role(u.id)) == "none"


# Основной router — только администратор. Дилеры и гости — отдельные роутеры.
dealer_router = Router()
guest_router = Router()

router.message.filter(IsOwner())
router.callback_query.filter(IsOwner())
dealer_router.message.filter(IsDealer())
dealer_router.callback_query.filter(IsDealer())
guest_router.message.filter(IsGuest())
guest_router.callback_query.filter(IsGuest())

# Sub-router: admin-mode-only handlers (not registered in dealer mode)
_admin = Router()
if not is_dealer_mode():
    router.include_router(_admin)
else:
    # In dealer mode, answer any stray admin-only callback
    @router.callback_query()
    async def _dealer_cb_fallback(cb: CallbackQuery) -> None:
        await cb.answer()


# ---- helpers: длинный текст, CSV-экспорт и аккуратные таблицы без ID ----

MESSAGE_LIMIT = 3900  # запас к лимиту 4096

def split_text_chunks(header: str, lines: list[str]) -> list[str]:
    chunks = []
    current = header + "\n"
    for ln in lines:
        add = ln + "\n"
        if len(current) + len(add) > MESSAGE_LIMIT:
            chunks.append(current.rstrip())
            current = "(продолжение)\n" + add
        else:
            current += add
    if current.strip():
        chunks.append(current.rstrip())
    return chunks

async def build_items_csv_bytes(items) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["app", "user_id", "username", "note", "due_date"])
    for it in items:
        w.writerow([APP_TAG[app_code(getattr(it, "app", None))], uid_str(it), it.username, getattr(it, "note", "") or "", fmt_dt_human(it.due_date)])
    data = buf.getvalue().encode("utf-8")
    buf.close()
    return data

# Вариант A: фиксированные ширины колонок
UID_W = 6
UNAME_W = 8

def _trunc(s: str, width: int) -> str:
    return s if len(s) <= width else (s[: max(0, width - 1)] + "…")

NOTE_W = 10

def make_table_lines_without_id(items) -> tuple[str, list[str]]:
    header = f"{'APP'.ljust(4)} | {'USERID'.rjust(UID_W)} | {'USERNAME'.ljust(UNAME_W)} | {'КЛИЕНТ'.ljust(NOTE_W)} | DUE DATE"
    rows: list[str] = []
    for it in items:
        tag = APP_TAG[app_code(getattr(it, "app", None))].ljust(4)
        uid = f"{tag} | " + uid_str(it).rjust(UID_W)
        uname = _trunc(it.username, UNAME_W).ljust(UNAME_W)
        note = _trunc(getattr(it, "note", "") or "", NOTE_W).ljust(NOTE_W)
        due = fmt_dt_human(it.due_date)
        rows.append(f"{uid} | {uname} | {note} | {due}")
    return header, rows

def send_pre_chunk(message: Message, text: str):
    return message.answer(f"<pre>{html.escape(text, quote=False)}</pre>", parse_mode="HTML")

def dealer_filter(query):
    if is_dealer_mode():
        return query.where(Item.dealer == settings.DEALER_NAME)
    return query

async def set_bot_commands(bot: Bot) -> None:
    commands = BOT_COMMANDS_DEALER if is_dealer_mode() else BOT_COMMANDS_ADMIN
    await bot.set_my_commands(commands=commands, scope=BotCommandScopeDefault())
    # В admin-боте каждому дилеру показываем только его набор команд
    if not is_dealer_mode():
        try:
            for d in await list_dealers():
                if d.chat_id is not None:
                    try:
                        await bot.set_my_commands(
                            commands=BOT_COMMANDS_DEALER,
                            scope=BotCommandScopeChat(chat_id=d.chat_id),
                        )
                    except Exception:
                        pass
        except Exception:
            pass
    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except Exception:
        pass

@router.message(CommandStart())
@router.message(F.text == "/start")
async def on_start(message: Message) -> None:
    role = "dealer" if is_dealer_mode() else "admin"
    who = f" ({settings.DEALER_NAME})" if is_dealer_mode() else ""
    await message.answer(
        f"✅ XMPLUS запущен [{role}{who}].\n"
        "Команды — в меню (кнопка с квадратами) и на клавиатуре ниже.",
        reply_markup=main_menu_kb(),
    )

@router.message(Command("help"))
@router.message(F.text.in_(["/help", "ℹ️ Помощь"]))
async def on_help(message: Message) -> None:
    commands = BOT_COMMANDS_DEALER if is_dealer_mode() else BOT_COMMANDS_ADMIN
    text = "Доступные команды:\n" + "\n".join([f"/{c.command} — {c.description}" for c in commands])
    await message.answer(text)

@router.message(Command("menu"))
@router.message(F.text == "/menu")
async def show_menu(message: Message) -> None:
    await message.answer("Клавиатура показана.", reply_markup=main_menu_kb())

@router.message(Command("hide"))
@router.message(F.text.in_(["/hide", "👁 Скрыть"]))
async def hide_menu(message: Message) -> None:
    await message.answer("Клавиатура скрыта.", reply_markup=ReplyKeyboardRemove())

@router.message(Command("status"))
@router.message(F.text.in_(["/status", "📊 Статус"]))
async def on_status(message: Message) -> None:
    async with SessionLocal() as session:
        q = dealer_filter(select(Item))
        total = (await session.execute(q)).scalars().unique().all()
    role = "dealer" if is_dealer_mode() else "admin"
    who = f" ({settings.DEALER_NAME})" if is_dealer_mode() else ""
    await message.answer(
        f"Бот работает ✅\nРежим: {role}{who}\nВ базе записей (в пределах вашей видимости): {len(total)}\n"
        f"ACTIVE_TZ: {get_active_timezone_name()} (UTC{tz_offset_str()})",
    )

# ==== Таймзона ====

def tz_switch_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="GMT+5 • Ashgabat", callback_data="tz:set:Asia/Ashgabat"),
            InlineKeyboardButton(text="GMT+8 • Singapore", callback_data="tz:set:Asia/Singapore"),
        ]
    ])

# ---- Git Pull + Docker Rebuild ----

@_admin.message(Command("requests"))
@_admin.message(F.text.in_(["📥 Заявки", "/requests"]))
async def show_pending_requests(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    rows = await list_pending(bot)
    if not rows:
        await message.answer("📥 Необработанных заявок нет ✅", reply_markup=main_menu_kb())
        return
    await message.answer(f"📥 Необработанные заявки: {len(rows)}")
    for r in rows:
        await message.answer(
            f"{PENDING_TITLES.get(r.kind, r.kind)} • ждёт {age_text(r.created_at)}\n\n{r.summary}",
            reply_markup=action_kb(r.kind, r.ref_id),
        )


@_admin.message(F.text == "⬇️ Git Pull")
async def git_pull_start(message: Message) -> None:
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Да, обновить", callback_data="deploy:confirm"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="deploy:cancel"),
    ]])
    await message.answer(
        "Выполнить git pull + пересборку Docker?\n"
        "Бот перезапустится через пару секунд.",
        reply_markup=kb,
    )


@_admin.callback_query(F.data == "deploy:cancel")
async def deploy_cancel(cb: CallbackQuery) -> None:
    await cb.answer()
    await cb.message.answer("Отменено.", reply_markup=main_menu_kb())


@_admin.callback_query(F.data == "deploy:confirm")
async def deploy_confirm(cb: CallbackQuery, bot: Bot) -> None:
    await cb.answer()
    project_dir = settings.PROJECT_DIR

    await cb.message.answer("⏳ git checkout + pull...")

    try:
        # git checkout -- . (сброс локальных изменений)
        proc = await asyncio.create_subprocess_exec(
            "git", "-C", project_dir, "checkout", "--", ".",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        await proc.communicate()

        # git pull
        proc = await asyncio.create_subprocess_exec(
            "git", "-C", project_dir, "pull",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
        pull_text = out.decode(errors="replace").strip() or "(пусто)"

        await cb.message.answer(
            f"📥 git pull:\n<pre>{html.escape(pull_text)}</pre>",
            parse_mode="HTML",
        )

        if proc.returncode != 0:
            await cb.message.answer("❌ git pull завершился с ошибкой.")
            return

        await cb.message.answer("🔄 Перезапуск бота...")
        await asyncio.sleep(0.5)  # дать Telegram доставить сообщение

        # Код уже обновлён (volume mount .:/app).
        # Убиваем процесс — Docker restart:always перезапустит.
        os.kill(os.getpid(), signal.SIGTERM)
    except Exception as e:
        log.exception("deploy error")
        await cb.message.answer(f"❌ Ошибка: {html.escape(str(e))}")


@_admin.message(Command("timezone"))
@_admin.message(F.text.in_(["/timezone", "🌐 Часовой пояс"]))
async def show_timezone(message: Message) -> None:
    local_now = now_tz()
    utc_now = datetime.now(timezone.utc)
    text = (
        f"Активный часовой пояс: {get_active_timezone_name()} (UTC{tz_offset_str()})\n"
        f"Локальное время: {local_now.strftime('%Y-%m-%d %H:%M:%S %Z')}\n"
        f"UTC:            {utc_now.strftime('%Y-%m-%d %H:%M:%S UTC')}\n\n"
        "Переключить:"
    )
    await message.answer(text, reply_markup=tz_switch_kb())

@_admin.callback_query(F.data.startswith("tz:set:"))
async def tz_set(cb: CallbackQuery) -> None:
    await cb.answer()
    tz_name = cb.data.split(":", 2)[-1]
    ok = set_active_timezone_name(tz_name)
    if ok:
        await cb.message.answer(f"✅ Часовой пояс установлен: {tz_name} (UTC{tz_offset_str()})")
    else:
        await cb.message.answer("❌ Не удалось установить часовой пояс. Проверьте логи.")

@_admin.message(Command("cancel"))
@_admin.message(F.text.in_(["/cancel", "❌ Отмена"]))
async def on_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено.", reply_markup=main_menu_kb())
async def list_export_csv(cb: CallbackQuery) -> None:
    async with SessionLocal() as session:
        q = dealer_filter(select(Item).order_by(Item.due_date.asc()))
        items = (await session.execute(q)).scalars().all()
    data = await build_items_csv_bytes(items)
    await cb.message.answer_document(
        BufferedInputFile(data, filename="clients_export.csv"),
        caption=f"Экспорт: {len(items)} записей"
    )


# ==== Редактирование ключей (админ) ====


def _item_card(it) -> str:
    note = getattr(it, "note", "") or ""
    note_line = f"Клиент: {note}\n" if note else ""
    return (
        f"USERID: {uid_str(it)}\n"
        f"USERNAME: {it.username}\n"
        f"{note_line}"
        f"DUE: {fmt_dt_human(it.due_date)}\n"
        f"Приложение: {app_label(getattr(it, 'app', None))}\n"
        f"Дилер: {it.dealer}"
    )


@router.callback_query(F.data.startswith("edit:app:"))
async def edit_app_ask(cb: CallbackQuery) -> None:
    await cb.answer()
    item_id = int(cb.data.split(":")[2])
    await cb.message.answer(
        "Приложение для этого ключа:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=app_label(HAPP), callback_data=f"edit:appset:{item_id}:{HAPP}"),
            InlineKeyboardButton(text=app_label(SYS), callback_data=f"edit:appset:{item_id}:{SYS}"),
        ]]),
    )


@router.callback_query(F.data.startswith("edit:appset:"))
async def edit_app_set(cb: CallbackQuery) -> None:
    await cb.answer()
    _, _, sid, app = cb.data.split(":")
    async with SessionLocal() as session:
        it = await session.get(Item, int(sid))
        if not it:
            await cb.message.answer("Запись не найдена.")
            return
        it.app = app_code(app)
        await session.commit()
        await session.refresh(it)
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await cb.message.answer(f"✅ Приложение изменено\n\n📋 {_item_card(it)}", reply_markup=_edit_kb(it.id))


def _edit_kb(item_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="\u270f\ufe0f USERID", callback_data=f"edit:f:{item_id}:user_id"),
            InlineKeyboardButton(text="\u270f\ufe0f USERNAME", callback_data=f"edit:f:{item_id}:username"),
        ],
        [
            InlineKeyboardButton(text="\u270f\ufe0f \u041a\u043b\u0438\u0435\u043d\u0442", callback_data=f"edit:f:{item_id}:note"),
            InlineKeyboardButton(text="\u270f\ufe0f \u0414\u0430\u0442\u0430", callback_data=f"edit:f:{item_id}:due_date"),
        ],
        [
            InlineKeyboardButton(text="📲 Приложение", callback_data=f"edit:app:{item_id}"),
            InlineKeyboardButton(text="💰 Категория", callback_data=f"pcask:k:{item_id}"),
        ],
        [InlineKeyboardButton(text="\u25c0 \u041d\u0430\u0437\u0430\u0434", callback_data="edit:back")],
    ])


FIELD_LABELS = {
    "user_id": "USERID",
    "username": "USERNAME",
    "note": "\u0417\u0430\u043c\u0435\u0442\u043a\u0430 (\u0438\u043c\u044f \u043a\u043b\u0438\u0435\u043d\u0442\u0430)",
    "due_date": "\u0414\u0430\u0442\u0430 \u043e\u0442\u043a\u043b\u044e\u0447\u0435\u043d\u0438\u044f",
}


@_admin.message(Command("edit"))
@_admin.message(F.text.in_(["/edit", "✏️ Редактор"]))
async def edit_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(EditStates.waiting_search)
    await message.answer(
        "\u270f\ufe0f \u0420\u0435\u0434\u0430\u043a\u0442\u043e\u0440 \u043a\u043b\u044e\u0447\u0435\u0439\n\n"
        "\u0412\u0432\u0435\u0434\u0438\u0442\u0435 USERID \u0438\u043b\u0438 \u0438\u043c\u044f \u043a\u043b\u0438\u0435\u043d\u0442\u0430 \u0434\u043b\u044f \u043f\u043e\u0438\u0441\u043a\u0430:",
    )


@router.message(EditStates.waiting_search)
async def edit_search(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if not text:
        await message.answer("\u0412\u0432\u0435\u0434\u0438\u0442\u0435 USERID \u0438\u043b\u0438 \u0438\u043c\u044f \u043a\u043b\u0438\u0435\u043d\u0442\u0430:")
        return
    async with SessionLocal() as session:
        if text.isdigit():
            q = select(Item).where(Item.user_id == int(text))
        else:
            from sqlalchemy import or_
            q = select(Item).where(or_(
                Item.username.ilike(f"%{text}%"),
                Item.note.ilike(f"%{text}%"),
            ))
        items = (await session.execute(q)).scalars().all()
    if not items:
        await message.answer("\u041d\u0438\u0447\u0435\u0433\u043e \u043d\u0435 \u043d\u0430\u0439\u0434\u0435\u043d\u043e. \u041f\u043e\u043f\u0440\u043e\u0431\u0443\u0439\u0442\u0435 \u0435\u0449\u0451 \u0440\u0430\u0437 \u0438\u043b\u0438 /cancel.")
        return
    if len(items) == 1:
        it = items[0]
        await state.clear()
        await message.answer(
            f"\U0001f4cb {_item_card(it)}",
            reply_markup=_edit_kb(it.id),
        )
        return
    # Multiple results - show list with buttons
    rows = []
    for it in items[:10]:
        note = getattr(it, "note", "") or ""
        label = f"{uid_str(it)} | {it.username}"
        if note:
            label += f" | {note}"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"edit:pick:{it.id}")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    await state.clear()
    await message.answer(f"\u041d\u0430\u0439\u0434\u0435\u043d\u043e {len(items)} \u0437\u0430\u043f\u0438\u0441\u0435\u0439. \u0412\u044b\u0431\u0435\u0440\u0438\u0442\u0435:", reply_markup=kb)


@router.callback_query(F.data.startswith("edit:pick:"))
async def edit_pick(cb: CallbackQuery) -> None:
    await cb.answer()
    item_id = int(cb.data.split(":")[-1])
    async with SessionLocal() as session:
        it = (await session.execute(select(Item).where(Item.id == item_id))).scalars().first()
    if not it:
        await cb.message.answer("\u0417\u0430\u043f\u0438\u0441\u044c \u043d\u0435 \u043d\u0430\u0439\u0434\u0435\u043d\u0430.")
        return
    if (it.dealer or MAIN_CODE) == MAIN_CODE:
        p = await price_for(it)
        cat = f"\nКатегория: {p[2]} — {fmt_money(p[0], p[1])}" if p else "\nКатегория: не указана"
    else:
        cat = ""
    await cb.message.answer(
        f"\U0001f4cb {_item_card(it)}{cat}",
        reply_markup=_edit_kb(it.id),
    )


@router.callback_query(F.data.startswith("edit:f:"))
async def edit_field_start(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    parts = cb.data.split(":")
    item_id = int(parts[2])
    field = parts[3]
    label = FIELD_LABELS.get(field, field)
    await state.set_state(EditStates.waiting_value)
    await state.update_data(edit_item_id=item_id, edit_field=field)
    if field == "due_date":
        await cb.message.answer(
            f"\u0412\u0432\u0435\u0434\u0438\u0442\u0435 \u043d\u043e\u0432\u0443\u044e \u0434\u0430\u0442\u0443 (YYYY-MM-DD HH:MM:SS):"
        )
    elif field == "user_id":
        await cb.message.answer(f"\u0412\u0432\u0435\u0434\u0438\u0442\u0435 \u043d\u043e\u0432\u044b\u0439 USERID (\u0447\u0438\u0441\u043b\u043e):")
    else:
        await cb.message.answer(f"\u0412\u0432\u0435\u0434\u0438\u0442\u0435 \u043d\u043e\u0432\u043e\u0435 \u0437\u043d\u0430\u0447\u0435\u043d\u0438\u0435 \u0434\u043b\u044f {label}:")


@router.message(EditStates.waiting_value)
async def edit_field_save(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if not text:
        await message.answer("\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u0435 \u043d\u0435 \u043c\u043e\u0436\u0435\u0442 \u0431\u044b\u0442\u044c \u043f\u0443\u0441\u0442\u044b\u043c.")
        return
    data = await state.get_data()
    item_id = data["edit_item_id"]
    field = data["edit_field"]
    async with SessionLocal() as session:
        it = (await session.execute(select(Item).where(Item.id == item_id))).scalars().first()
        if not it:
            await state.clear()
            await message.answer("\u0417\u0430\u043f\u0438\u0441\u044c \u043d\u0435 \u043d\u0430\u0439\u0434\u0435\u043d\u0430.")
            return
        if field == "user_id":
            if not text.isdigit():
                await message.answer("USERID \u0434\u043e\u043b\u0436\u0435\u043d \u0431\u044b\u0442\u044c \u0447\u0438\u0441\u043b\u043e\u043c. \u0415\u0449\u0451 \u0440\u0430\u0437:")
                return
            it.user_id = int(text)
        elif field == "username":
            it.username = text
        elif field == "note":
            it.note = text
        elif field == "due_date":
            dt = parse_datetime_human(text)
            if not dt:
                await message.answer("\u041d\u0435\u0432\u0435\u0440\u043d\u044b\u0439 \u0444\u043e\u0440\u043c\u0430\u0442. YYYY-MM-DD HH:MM:SS. \u0415\u0449\u0451 \u0440\u0430\u0437:")
                return
            it.due_date = dt
        await session.commit()
        await session.refresh(it)
    await state.clear()
    await message.answer(
        f"\u2705 \u0421\u043e\u0445\u0440\u0430\u043d\u0435\u043d\u043e!\n\n\U0001f4cb {_item_card(it)}",
        reply_markup=_edit_kb(it.id),
    )


@router.callback_query(F.data == "edit:back")
async def edit_back(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    await state.clear()
    await cb.message.answer("\u0413\u043e\u0442\u043e\u0432\u043e.")


# ==== Списки ====

@router.message(Command("list"))
@router.message(F.text.in_(["/list", "📋 Список"]))
async def on_list(message: Message) -> None:
    async with SessionLocal() as session:
        q = dealer_filter(select(Item).order_by(Item.due_date.asc()))
        items = (await session.execute(q)).scalars().all()
    if not items:
        await message.answer("Список пуст.")
        return
    header, lines = make_table_lines_without_id(items)
    chunks = split_text_chunks(header, lines)
    for i, ch in enumerate(chunks, 1):
        suffix = f"\n(стр. {i}/{len(chunks)})" if len(chunks) > 1 else ""
        await send_pre_chunk(message, ch + suffix)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬇️ Экспорт CSV", callback_data="list:export_csv")]
    ])
    await message.answer(f"Всего записей: {len(items)}", reply_markup=kb)

@router.message(Command("disabled"))
@router.message(F.text.in_(["/disabled", "⛔ Отключённые"]))
async def on_disabled(message: Message) -> None:
    now = now_tz()
    async with SessionLocal() as session:
        q = dealer_filter(select(Item).order_by(Item.due_date.asc()))
        items = (await session.execute(q)).scalars().all()
    expired = [it for it in items if to_tz(it.due_date) <= now]
    if not expired:
        await message.answer("Отключённых (просроченных) нет.")
        return
    header, lines = make_table_lines_without_id(expired)
    header = "Disabled (просроченные):\n" + "-" * 40 + "\n" + header
    chunks = split_text_chunks(header, lines)
    for i, ch in enumerate(chunks, 1):
        suffix = f"\n(стр. {i}/{len(chunks)})" if len(chunks) > 1 else ""
        await send_pre_chunk(message, ch + suffix)

@router.message(Command("next"))
@router.message(F.text.in_(["/next", "⏰ Ближайшие"]))
async def on_next(message: Message) -> None:
    now = now_tz()
    end = now + timedelta(days=3)
    async with SessionLocal() as session:
        q = dealer_filter(select(Item).order_by(Item.due_date.asc()))
        all_items = (await session.execute(q)).scalars().all()
    window = [it for it in all_items if now < to_tz(it.due_date) <= end]
    if not window:
        await message.answer("Нет истечений в ближайшие 3 дня.")
        return
    header, lines = make_table_lines_without_id(window)
    header = "Ближайшие (до 3 дней):\n" + "-" * 40 + "\n" + header
    chunks = split_text_chunks(header, lines)
    for i, ch in enumerate(chunks, 1):
        suffix = f"\n(стр. {i}/{len(chunks)})" if len(chunks) > 1 else ""
        await send_pre_chunk(message, ch + suffix)

# ====== Кабинет дилера (единый бот, роль 'dealer') ======


@dealer_router.message(CommandStart())
@dealer_router.message(F.text == "/start")
async def dealer_on_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    d = await dealer_by_chat(message.from_user.id)
    name = d.title if d else "дилер"
    cmds = ", ".join(f"/{c.command}" for c in BOT_COMMANDS_DEALER if c.command not in ("start", "help"))
    await message.answer(
        f"✅ XMPLUS — кабинет дилера: {name}.\n"
        f"Вам доступны команды: {cmds}.",
        reply_markup=dealer_user_menu_kb(),
    )


@dealer_router.message(Command("help"))
@dealer_router.message(F.text == "/help")
async def dealer_on_help(message: Message, state: FSMContext) -> None:
    await state.clear()
    text = "Доступные команды:\n" + "\n".join(f"/{c.command} — {c.description}" for c in BOT_COMMANDS_DEALER)
    await message.answer(text)


@dealer_router.message(Command("list"))
@dealer_router.message(F.text.in_(["/list", "📋 Список"]))
async def dealer_on_list(message: Message, state: FSMContext) -> None:
    await state.clear()
    d = await dealer_by_chat(message.from_user.id)
    if not d:
        return
    async with SessionLocal() as session:
        q = select(Item).where(Item.dealer == d.code).order_by(Item.due_date.asc())
        items = (await session.execute(q)).scalars().all()
    if not items:
        await message.answer("Список пуст.")
        return
    header, lines = make_table_lines_without_id(items)
    chunks = split_text_chunks(header, lines)
    for i, ch in enumerate(chunks, 1):
        suffix = f"\n(стр. {i}/{len(chunks)})" if len(chunks) > 1 else ""
        await send_pre_chunk(message, ch + suffix)
    await message.answer(f"Всего записей: {len(items)}")


@dealer_router.message(Command("disabled"))
@dealer_router.message(F.text.in_(["/disabled", "⛔ Отключённые"]))
async def dealer_on_disabled(message: Message, state: FSMContext) -> None:
    await state.clear()
    d = await dealer_by_chat(message.from_user.id)
    if not d:
        return
    now = now_tz()
    async with SessionLocal() as session:
        q = select(Item).where(Item.dealer == d.code).order_by(Item.due_date.asc())
        items = (await session.execute(q)).scalars().all()
    expired = [it for it in items if to_tz(it.due_date) <= now]
    if not expired:
        await message.answer("Отключённых (просроченных) нет.")
        return
    header, lines = make_table_lines_without_id(expired)
    header = "Disabled (просроченные):\n" + "-" * 40 + "\n" + header
    chunks = split_text_chunks(header, lines)
    for i, ch in enumerate(chunks, 1):
        suffix = f"\n(стр. {i}/{len(chunks)})" if len(chunks) > 1 else ""
        await send_pre_chunk(message, ch + suffix)


@dealer_router.message(Command("next"))
@dealer_router.message(F.text.in_(["/next", "⏰ Ближайшие"]))
async def dealer_on_next(message: Message, state: FSMContext) -> None:
    await state.clear()
    d = await dealer_by_chat(message.from_user.id)
    if not d:
        return
    now = now_tz()
    end = now + timedelta(days=3)
    async with SessionLocal() as session:
        q = select(Item).where(Item.dealer == d.code).order_by(Item.due_date.asc())
        items = (await session.execute(q)).scalars().all()
    window = [it for it in items if now < to_tz(it.due_date) <= end]
    if not window:
        await message.answer("Нет истечений в ближайшие 3 дня.")
        return
    header, lines = make_table_lines_without_id(window)
    header = "Ближайшие (до 3 дней):\n" + "-" * 40 + "\n" + header
    chunks = split_text_chunks(header, lines)
    for i, ch in enumerate(chunks, 1):
        suffix = f"\n(стр. {i}/{len(chunks)})" if len(chunks) > 1 else ""
        await send_pre_chunk(message, ch + suffix)


@dealer_router.message(Command("status"))
@dealer_router.message(F.text.in_(["/status", "📊 Статус"]))
async def dealer_on_status(message: Message, state: FSMContext) -> None:
    await state.clear()
    d = await dealer_by_chat(message.from_user.id)
    if not d:
        return
    async with SessionLocal() as session:
        cnt = len((await session.execute(select(Item.id).where(Item.dealer == d.code))).all())
    await message.answer(
        f"Бот работает ✅\nДилер: {d.title}\nВаших записей: {cnt}",
    )


# ===== Редактирование имени клиента (дилер) =====


@dealer_router.message(Command("edit"))
@dealer_router.message(F.text.in_(["/edit", "✏️ Редактор"]))
async def dealer_edit_start(message: Message, state: FSMContext) -> None:
    d = await dealer_by_chat(message.from_user.id)
    if not d:
        return
    await state.clear()
    await state.set_state(DealerEditStates.waiting_search)
    await message.answer(
        "✏️ Редактор\n\nВведите USERID для поиска:",
    )


@dealer_router.message(DealerEditStates.waiting_search)
async def dealer_edit_search(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    d = await dealer_by_chat(message.from_user.id)
    if not d:
        return
    if not text:
        await message.answer("Введите USERID:")
        return
    async with SessionLocal() as session:
        if text.isdigit():
            q = select(Item).where(Item.user_id == int(text), Item.dealer == d.code)
        else:
            from sqlalchemy import or_
            q = select(Item).where(
                Item.dealer == d.code,
                or_(Item.username.ilike(f"%{text}%"), Item.note.ilike(f"%{text}%")),
            )
        items = (await session.execute(q)).scalars().all()
    if not items:
        await message.answer("Ничего не найдено. Попробуйте ещё раз или /cancel.")
        return
    if len(items) == 1:
        it = items[0]
        note = getattr(it, "note", "") or ""
        dash = "—"
        await state.update_data(dedit_item_id=it.id)
        await state.set_state(DealerEditStates.waiting_value)
        await message.answer(
            f"USERID: {uid_str(it)}\nUSERNAME: {it.username}\n"
            f"Клиент: {note or dash}\n\n"
            "Введите новое имя клиента:",
        )
        return
    rows = []
    for it in items[:10]:
        note = getattr(it, "note", "") or ""
        label = f"{uid_str(it)} | {it.username}"
        if note:
            label += f" | {note}"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"dedit:pick:{it.id}")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    await state.clear()
    await message.answer(f"Найдено {len(items)}. Выберите:", reply_markup=kb)


@dealer_router.callback_query(F.data.startswith("dedit:pick:"))
async def dealer_edit_pick(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    item_id = int(cb.data.split(":")[-1])
    d = await dealer_by_chat(cb.from_user.id)
    if not d:
        return
    async with SessionLocal() as session:
        it = (await session.execute(select(Item).where(Item.id == item_id, Item.dealer == d.code))).scalars().first()
    if not it:
        await cb.message.answer("Запись не найдена.")
        return
    note = getattr(it, "note", "") or ""
    dash = "—"
    await state.set_state(DealerEditStates.waiting_value)
    await state.update_data(dedit_item_id=it.id)
    await cb.message.answer(
        f"USERID: {uid_str(it)}\nUSERNAME: {it.username}\n"
        f"Клиент: {note or dash}\n\n"
        "Введите новое имя клиента:",
    )


@dealer_router.message(DealerEditStates.waiting_value)
async def dealer_edit_save(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if not text:
        await message.answer("Имя не может быть пустым.")
        return
    data = await state.get_data()
    item_id = data["dedit_item_id"]
    d = await dealer_by_chat(message.from_user.id)
    if not d:
        return
    async with SessionLocal() as session:
        it = (await session.execute(select(Item).where(Item.id == item_id, Item.dealer == d.code))).scalars().first()
        if not it:
            await state.clear()
            await message.answer("Запись не найдена.")
            return
        it.note = text
        await session.commit()
    await state.clear()
    await message.answer(
        f"✅ Имя клиента обновлено: {text}",
    )


# ===== Заказ новых ключей (дилер) =====


@dealer_router.message(Command("order"))
@dealer_router.message(F.text.in_(["/order", "➕ Добавить"]))
async def dealer_order_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    d = await dealer_by_chat(message.from_user.id)
    if not d:
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"{APPS[HAPP]['icon']} iPhone (iOS) → Happ", callback_data=f"dorder:app:{HAPP}")],
        [InlineKeyboardButton(text=f"{APPS[SYS]['icon']} Android → SyS-VPN", callback_data=f"dorder:app:{SYS}")],
    ])
    await message.answer(
        "📦 Заказ новых ключей\n\n"
        "📱 Для какого телефона ключи?\n\n"
        "⚠️ Проверьте телефон клиента! Ключ для iPhone не работает на Android и наоборот.\n"
        "Если нужны ключи для разных телефонов — сделайте отдельные заказы.",
        reply_markup=kb,
    )


@dealer_router.callback_query(F.data.startswith("dorder:app:"))
async def dealer_order_app(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    app = app_code(cb.data.split(":")[2])
    await state.update_data(order_app=app)
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="1", callback_data="dorder:n:1"),
        InlineKeyboardButton(text="2", callback_data="dorder:n:2"),
        InlineKeyboardButton(text="3", callback_data="dorder:n:3"),
    ]])
    await cb.message.answer(
        f"Платформа: {app_label(app)}\n\nСколько ключей вы хотите заказать?",
        reply_markup=kb,
    )


@dealer_router.callback_query(F.data.startswith("dorder:n:"))
async def dealer_order_pick(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    try:
        n = int(cb.data.split(":")[-1])
    except Exception:
        return
    if n < 1 or n > 3:
        return
    if not (await state.get_data()).get("order_app"):
        await cb.message.answer("Сначала выберите платформу: нажмите «➕ Добавить» ещё раз.")
        return
    await state.update_data(order_count=n, order_names=[], order_collected=0)
    await state.set_state(DealerOrderStates.waiting_names)
    await cb.message.answer(
        f"Введите имя клиента 1/{n}:",
    )


@dealer_router.message(DealerOrderStates.waiting_names)
async def dealer_order_collect_name(message: Message, state: FSMContext, bot: Bot) -> None:
    name = (message.text or "").strip()
    if not name:
        await message.answer("Имя не может быть пустым. Введите ещё раз:")
        return
    data = await state.get_data()
    names = data.get("order_names", [])
    names.append(name)
    collected = len(names)
    total = data["order_count"]

    if collected < total:
        await state.update_data(order_names=names)
        await message.answer(f"Введите имя клиента {collected + 1}/{total}:")
        return

    # Все имена собраны — показываем итог и просим подтвердить платформу
    await state.update_data(order_names=names)
    await state.set_state(None)
    await _dealer_order_review(message, data.get("order_app"), names)


def _dealer_order_review_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Отправить", callback_data="dorder:send")],
        [
            InlineKeyboardButton(text="🔁 Сменить платформу", callback_data="dorder:swap"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="dorder:no"),
        ],
    ])


async def _dealer_order_review(message: Message, app: str | None, names: list[str]) -> None:
    names_list = "\n".join(f"  {i+1}) {n}" for i, n in enumerate(names))
    await message.answer(
        "Проверьте заказ:\n\n"
        f"Платформа: {app_label(app)}\n"
        f"Клиенты:\n{names_list}\n\n"
        "⚠️ Всё верно? Ключ для iPhone не работает на Android и наоборот.",
        reply_markup=_dealer_order_review_kb(),
    )


@dealer_router.callback_query(F.data == "dorder:swap")
async def dealer_order_swap(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    data = await state.get_data()
    names = data.get("order_names") or []
    if not names:
        await cb.message.answer("Заказ не найден. Начните заново: «➕ Добавить».")
        return
    app = SYS if app_code(data.get("order_app")) == HAPP else HAPP
    await state.update_data(order_app=app)
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await _dealer_order_review(cb.message, app, names)


@dealer_router.callback_query(F.data == "dorder:send")
async def dealer_order_send(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await cb.answer()
    data = await state.get_data()
    names = data.get("order_names") or []
    app = app_code(data.get("order_app"))
    await state.clear()  # повторное нажатие «Отправить» уже ничего не найдёт
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if not names:
        await cb.message.answer("Заказ уже отправлен или устарел. Новый — «➕ Добавить».")
        return
    d = await dealer_by_chat(cb.from_user.id)
    if not d:
        return
    total = len(names)
    names_list = "\n".join(f"  {i+1}) {n}" for i, n in enumerate(names))
    owner_chat = int(settings.OWNER_CHAT_ID) if settings.OWNER_CHAT_ID else None
    if owner_chat:
        async with SessionLocal() as _s:
            new_order = DealerOrder(
                dealer_code=d.code,
                dealer_title=d.title,
                dealer_chat_id=d.chat_id,
                names_json=json.dumps(names, ensure_ascii=False),
                fulfilled=0,
                app=app,
            )
            _s.add(new_order)
            await _s.commit()
            oid = str(new_order.id)
        admin_text = (
            f"📦 Заявка на новые ключи — {app_label(app)}\n\n"
            f"Дилер: {d.title}\n"
            f"Количество: {total}\n"
            f"Клиенты:\n{names_list}\n"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="▶️ Выполнить", callback_data=f"oful:{oid}")],
        ])
        try:
            sent = await bot.send_message(owner_chat, admin_text, reply_markup=kb)
            await track_request(bot, "order", int(oid), d.title, admin_text, sent)
        except Exception as e:
            log.warning("Failed to send order to admin: %s", e)
    await cb.message.answer(
        f"✅ Запрос на {total} ключей ({app_short(app)}) отправлен администратору.\n"
        f"Клиенты:\n{names_list}\n\nОжидайте.",
    )


@dealer_router.callback_query(F.data == "dorder:no")
async def dealer_order_cancel(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    await state.clear()
    await cb.message.answer("Отменено.")


# ===== Запрос дилера на продление клиента =====


@dealer_router.message(Command("cancel"))
@dealer_router.message(F.text == "/cancel")
async def dealer_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено.", reply_markup=dealer_user_menu_kb())


@dealer_router.message(Command("renew"))
@dealer_router.message(F.text.in_(["/renew", "🔄 Продлить"]))
async def dealer_renew_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    d = await dealer_by_chat(message.from_user.id)
    await state.set_state(DealerRenewStates.waiting_userid)

    # Показать просроченных клиентов дилера
    if d:
        now = now_tz()
        async with SessionLocal() as session:
            items = (await session.execute(
                select(Item).where(Item.dealer == d.code)
                .order_by(Item.due_date.asc())
            )).scalars().all()
        expired = [it for it in items if to_tz(it.due_date) <= now]
        if expired:
            show = expired[:30]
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
                btn_parts = [f"🔄 {app_icon(getattr(it, 'app', None))} {uid_str(it)}"]
                if it.username:
                    btn_parts.append(it.username)
                if it.note:
                    btn_parts.append(it.note)
                buttons.append([InlineKeyboardButton(
                    text=" • ".join(btn_parts),
                    callback_data=f"drnexp:{it.id}",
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

    await message.answer(
        "Или введите USERID клиента вручную.\n"
        "Отмена — /cancel",
    )


def _dealer_renew_comment_prompt(it: Item) -> str:
    return (
        "Клиент:\n"
        f"USERID: {uid_str(it)}\n"
        f"USERNAME: {it.username}\n"
        f"Приложение: {app_label(getattr(it, 'app', None))}\n"
        f"Текущая дата отключения: {fmt_dt_human(it.due_date)}\n\n"
        "Добавьте комментарий для администратора (например «оплатил на месяц») "
        "или отправьте «-», чтобы пропустить."
    )


@dealer_router.message(DealerRenewStates.waiting_userid)
async def dealer_renew_userid(message: Message, state: FSMContext) -> None:
    d = await dealer_by_chat(message.from_user.id)
    if not d:
        await state.clear()
        return
    text = (message.text or "").strip()
    if not text.isdigit():
        await message.answer("USERID должен быть числом. Введите ещё раз или /cancel.")
        return
    uid = int(text)
    async with SessionLocal() as session:
        q = select(Item).where(Item.dealer == d.code, Item.user_id == uid).order_by(Item.due_date.asc())
        items = (await session.execute(q)).scalars().all()
    if not items:
        await message.answer("Клиент с таким USERID не найден среди ваших. Введите ещё раз или /cancel.")
        return
    if len(items) == 1:
        it = items[0]
        await state.update_data(item_id=it.id)
        await state.set_state(DealerRenewStates.waiting_comment)
        await message.answer(_dealer_renew_comment_prompt(it))
        return
    kb = choose_by_due_kb("drenew", items)
    await message.answer("Найдено несколько записей с этим USERID. Выберите нужную:", reply_markup=kb)


@dealer_router.callback_query(F.data.startswith("drenew:choose:"))
async def dealer_renew_choose(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    try:
        item_id = int(cb.data.split(":")[-1])
    except Exception:
        return
    d = await dealer_by_chat(cb.from_user.id)
    if not d:
        return
    async with SessionLocal() as session:
        it = await session.get(Item, item_id)
    if not it or it.dealer != d.code:
        await cb.message.answer("Запись не найдена среди ваших клиентов.")
        return
    await state.update_data(item_id=it.id)
    await state.set_state(DealerRenewStates.waiting_comment)
    await cb.message.answer(_dealer_renew_comment_prompt(it))


@dealer_router.callback_query(F.data.startswith("drnexp:"))
async def dealer_renew_from_expired(cb: CallbackQuery, state: FSMContext) -> None:
    """Быстрое продление из списка просроченных (дилер)."""
    await cb.answer()
    d = await dealer_by_chat(cb.from_user.id)
    if not d:
        return
    item_id = int(cb.data.split(":")[1])
    async with SessionLocal() as session:
        it = await session.get(Item, item_id)
    if not it or it.dealer != d.code:
        await cb.message.answer("Запись не найдена среди ваших клиентов.")
        return
    await state.update_data(item_id=it.id)
    await state.set_state(DealerRenewStates.waiting_comment)
    await cb.message.answer(_dealer_renew_comment_prompt(it))


@dealer_router.message(DealerRenewStates.waiting_comment)
async def dealer_renew_comment(message: Message, state: FSMContext, bot: Bot) -> None:
    d = await dealer_by_chat(message.from_user.id)
    if not d:
        await state.clear()
        return
    raw = (message.text or "").strip()
    comment = "" if raw in ("-", "—") else raw
    data = await state.get_data()
    item_id = data.get("item_id")
    await state.clear()
    if not item_id:
        await message.answer("Что-то пошло не так. Начните заново — /renew.")
        return
    async with SessionLocal() as session:
        it = await session.get(Item, int(item_id))
    if not it or it.dealer != d.code:
        await message.answer("Запись не найдена среди ваших клиентов.")
        return
    owner_chat = int(settings.OWNER_CHAT_ID) if settings.OWNER_CHAT_ID else None
    if owner_chat:
        admin_text = (
            f"📩 Запрос на продление — {app_short(getattr(it, 'app', None))}\n\n"
            f"Дилер: {d.title}\n"
            f"USERID: {uid_str(it)}\n"
            f"USERNAME: {it.username}\n"
            f"Текущая дата отключения: {fmt_dt_human(it.due_date)}\n"
            f"Комментарий: {comment if comment else '—'}"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"rreq:ok:{it.id}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rreq:no:{it.id}"),
        ]])
        try:
            sent = await bot.send_message(owner_chat, admin_text, reply_markup=kb)
            await track_request(bot, "renew", it.id, d.title, admin_text, sent)
        except Exception as e:

            log.warning("Failed to send renew request to admin: %s", e)

    await message.answer(
        "✅ Запрос на продление отправлен администратору. Ожидайте подтверждения.",
    )


def _fmt_txn(t) -> str:
    kind_ru = {
        "renewal": "продление",
        "admin_add": "начисление (админ)",
        "admin_sub": "списание (админ)",
        "payment": "оплата",
    }.get(t.kind, t.kind)
    sign = "+" if t.amount >= 0 else "−"
    when = fmt_dt_human(t.created_at)
    line = f"{sign}${abs(t.amount):g} — {kind_ru} — {when}"
    if t.comment:
        line += f" — {t.comment}"
    return line


@dealer_router.message(Command("balance"))
@dealer_router.message(F.text.in_(["/balance", "💰 Баланс"]))
async def dealer_on_balance(message: Message, state: FSMContext) -> None:
    await state.clear()
    d = await dealer_by_chat(message.from_user.id)
    if not d:
        return
    async with SessionLocal() as session:
        txns = (await session.execute(
            select(BalanceTxn).where(BalanceTxn.dealer_code == d.code)
            .order_by(BalanceTxn.id.desc()).limit(10)
        )).scalars().all()
    bal = d.balance or 0.0
    lines = [f"💰 Ваш баланс (долг): ${bal:g}", ""]
    if txns:
        lines.append("Последние операции:")
        for t in txns:
            lines.append(_fmt_txn(t))
    else:
        lines.append("Операций пока нет.")
    await message.answer("\n".join(lines))


# ===== Оплата (дилер) =====


async def _dealer_show_methods(target, d: Dealer) -> None:
    methods = await list_payment_methods(active_only=True)
    bal = d.balance or 0.0
    if not methods:
        await target.answer(
            f"💳 Оплата\nВаш долг: ${bal:g}\n\n"
            "Методы оплаты пока не настроены. Обратитесь к администратору.",
        )
        return
    rows = [[InlineKeyboardButton(text=m.name, callback_data=f"dpay:m:{m.id}")] for m in methods]
    await target.answer(
        f"💳 Оплата\nВаш долг: ${bal:g}\n\nВыберите метод оплаты:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@dealer_router.message(Command("pay"))
@dealer_router.message(F.text.in_(["/pay", "💳 Оплата"]))
async def dealer_on_pay(message: Message, state: FSMContext) -> None:
    await state.clear()
    d = await dealer_by_chat(message.from_user.id)
    if not d:
        return
    await _dealer_show_methods(message, d)


@dealer_router.callback_query(F.data == "dpay:home")
async def dealer_pay_home(cb: CallbackQuery) -> None:
    await cb.answer()
    d = await dealer_by_chat(cb.from_user.id)
    if not d:
        return
    await _dealer_show_methods(cb.message, d)


@dealer_router.callback_query(F.data.startswith("dpay:m:"))
async def dealer_pay_method(cb: CallbackQuery) -> None:
    await cb.answer()
    try:
        pm_id = int(cb.data.split(":")[-1])
    except Exception:
        return
    m = await get_payment_method(pm_id)
    if not m or not m.active:
        await cb.message.answer("Метод недоступен.")
        return
    variants = await list_payment_variants(pm_id, active_only=True)
    if not variants:
        await cb.message.answer(
            f"💳 {m.name}\n\nДля этого метода пока не настроены виды оплаты. Обратитесь к администратору.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="◀ К методам", callback_data="dpay:home"),
            ]]),
        )
        return
    rows = [[InlineKeyboardButton(text=v.name, callback_data=f"dpay:v:{v.id}")] for v in variants]
    rows.append([InlineKeyboardButton(text="◀ К методам", callback_data="dpay:home")])
    await cb.message.answer(
        f"💳 {m.name}\n\nВыберите вид оплаты (сеть/способ):",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@dealer_router.callback_query(F.data.startswith("dpay:v:"))
async def dealer_pay_variant(cb: CallbackQuery) -> None:
    await cb.answer()
    try:
        v_id = int(cb.data.split(":")[-1])
    except Exception:
        return
    v = await get_payment_variant(v_id)
    if not v or not v.active:
        await cb.message.answer("Вид оплаты недоступен.")
        return
    m = await get_payment_method(v.method_id)
    if not m or not m.active:
        await cb.message.answer("Метод недоступен.")
        return
    req = (v.requisites or "").strip() or "(реквизиты не указаны, обратитесь к администратору)"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Я оплатил этим способом", callback_data=f"dpay:pay:{v.id}")],
        [InlineKeyboardButton(text="◀ К видам", callback_data=f"dpay:m:{m.id}")],
    ])
    await cb.message.answer(
        f"💳 {m.name} → {v.name}\n\nРеквизиты для оплаты:\n{req}",
        reply_markup=kb,
    )


@dealer_router.callback_query(F.data.startswith("dpay:pay:"))
async def dealer_pay_start(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    try:
        v_id = int(cb.data.split(":")[-1])
    except Exception:
        return
    v = await get_payment_variant(v_id)
    if not v or not v.active:
        await cb.message.answer("Вид оплаты недоступен.")
        return
    m = await get_payment_method(v.method_id)
    if not m or not m.active:
        await cb.message.answer("Метод недоступен.")
        return
    await state.clear()
    await state.update_data(pay_method=m.name, pay_variant=v.name)
    await state.set_state(DealerPayStates.waiting_amount)
    await cb.message.answer(
        f"Метод: {m.name} → {v.name}\nВведите сумму в $, которую вы перечислили. Отмена — /cancel",
    )


@dealer_router.message(DealerPayStates.waiting_amount)
async def dealer_pay_amount(message: Message, state: FSMContext, bot: Bot) -> None:
    d = await dealer_by_chat(message.from_user.id)
    if not d:
        await state.clear()
        return
    amount = parse_amount(message.text or "")
    if amount is None:
        await message.answer("Введите положительное число (например 5). Ещё раз или /cancel.")
        return
    data = await state.get_data()
    method = data.get("pay_method")
    variant = data.get("pay_variant")
    await state.clear()
    if not method:
        await message.answer("Что-то пошло не так. Начните заново — /pay.")
        return
    async with SessionLocal() as session:
        pay = Payment(dealer_code=d.code, method=method, variant=variant, amount=amount, status="pending")
        session.add(pay)
        await session.commit()
        pay_id = pay.id
    owner_chat = int(settings.OWNER_CHAT_ID) if settings.OWNER_CHAT_ID else None
    if owner_chat:
        admin_text = (
            "💵 Заявка на оплату\n\n"
            f"Дилер: {d.title}\n"
            f"Метод: {method}\n"
            f"Вид: {variant or '—'}\n"
            f"Сумма: ${amount:g}\n"
            f"Текущий долг дилера: ${(d.balance or 0.0):g}"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"pay:ok:{pay_id}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"pay:no:{pay_id}"),
        ]])
        try:
            sent = await bot.send_message(owner_chat, admin_text, reply_markup=kb)
            await track_request(bot, "payment", pay_id, d.title, admin_text, sent)
        except Exception as e:

            log.warning("Failed to send payment request to admin: %s", e)

    await message.answer(
        f"✅ Заявка на оплату отправлена администратору.\n"
        f"Метод: {method} → {variant or '—'}\nСумма: ${amount:g}\n"
        "Долг уменьшится после подтверждения.",
    )


@dealer_router.message()
async def dealer_fallback(message: Message) -> None:
    if message.pinned_message:
        return
    cmds = ", ".join(f"/{c.command}" for c in BOT_COMMANDS_DEALER if c.command not in ("start", "help"))
    await message.answer(
        f"Доступные команды: {cmds}.",
    )


# ====== Гости (нет доступа) ======

@guest_router.message()
async def guest_message(message: Message) -> None:
    # Служебные сообщения (например «бот закрепил сообщение») приходят от самого бота —
    # это не гость, отвечать не нужно.
    if message.pinned_message or (message.from_user and message.from_user.is_bot):
        return
    await message.answer("⛔ Нет доступа. Бот доступен только администратору и дилерам.")


@guest_router.callback_query()
async def guest_callback(cb: CallbackQuery) -> None:
    await cb.answer("Нет доступа", show_alert=True)


# ====== Обработка заявок дилеров на продление (админ) ======

@router.callback_query(F.data.startswith("rreq:ok:"))
async def renew_request_approve(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    try:
        item_id = int(cb.data.split(":")[-1])
    except Exception:
        return
    async with SessionLocal() as session:
        it = await session.get(Item, item_id)
    if not it:
        await cb.message.answer("Запись не найдена (возможно, удалена).")
        return
    await state.clear()
    await state.update_data(item_id=it.id, user_id=it.user_id, username=it.username, old_due=fmt_dt_human(it.due_date))
    await state.set_state(RenewStates.waiting_new_due)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Подставить текущую", callback_data=f"renew:prefill:current:{it.id}")],
        [InlineKeyboardButton(text="Подставить +1 месяц", callback_data=f"renew:prefill:plus1m:{it.id}")],
    ])
    await cb.message.answer(
        "✅ Запрос одобрен. Продление:\n"
        f"USERID: {uid_str(it)}\n"
        f"USERNAME: {it.username}\n"
        f"Текущая дата отключения: {fmt_dt_human(it.due_date)}",
        reply_markup=kb,
    )
    await cb.message.answer("Отправьте новую дату в формате:\nYYYY-MM-DD HH:MM:SS")


@router.callback_query(F.data.startswith("rreq:no:"))
async def renew_request_reject(cb: CallbackQuery, bot: Bot) -> None:
    await cb.answer()
    try:
        item_id = int(cb.data.split(":")[-1])
    except Exception:
        return
    async with SessionLocal() as session:
        it = await session.get(Item, item_id)
    if not it:
        await cb.message.answer("Запись не найдена (возможно, удалена).")
        return
    dealer_code = it.dealer
    user_id = uid_str(it)
    username = it.username
    await resolve_request(bot, "renew", item_id)
    d = await get_dealer(dealer_code) if dealer_code and dealer_code != MAIN_CODE else None
    if d and d.chat_id is not None:
        try:
            await bot.send_message(
                d.chat_id,
                "❌ Запрос на продление отклонён администратором.\n"
                f"Клиент: USERID={user_id}, USERNAME={username}",
            )
        except Exception as e:

            await _notify_fail(bot, f"дилер {d.title}", e)

    await cb.message.answer(
        f"Запрос отклонён. USERID={user_id}, USERNAME={username}.",
    )


# ====== Выполнение заказа дилера (админ) ======


@router.callback_query(F.data.startswith("oful:") & ~F.data.in_(["oful:ok", "oful:cancel"]))
async def order_fulfill_start(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    oid = cb.data.split(":", 1)[1]
    order = await _get_order(oid)
    if not order:
        await cb.message.answer("Заказ не найден или уже выполнен.")
        return
    idx = order["fulfilled"]
    names = order["names"]
    if idx >= len(names):
        await cb.message.answer("Все ключи из этого заказа уже выполнены.")
        return
    client_name = names[idx]
    total = len(names)
    await state.clear()
    await state.update_data(order_id=oid, key_index=idx)
    await state.set_state(OrderFulfillStates.waiting_user_id)
    await cb.message.answer(
        f"🔑 Ключ {idx + 1}/{total} — клиент: {client_name}\n"
        f"Приложение: {app_label(order['app'])}\n\n"
        f"Введите USERID:",
    )


@router.message(OrderFulfillStates.waiting_user_id)
async def oful_user_id(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if not text.isdigit():
        await message.answer("USERID должен быть числом. Попробуйте ещё раз или /cancel.")
        return
    data = await state.get_data()
    order = await _get_order(data.get("order_id"))
    app = order["app"] if order else HAPP
    guessed = guess_app_by_uid(text)
    # USERID не похож на приложение заказа (Happ — 4 цифры, SyS-VPN — 6): просим повторить для подтверждения
    if guessed and guessed != app and data.get("uid_warned") != text:
        await state.update_data(uid_warned=text)
        await message.answer(
            f"⚠️ Заказ на {app_short(app)}, а USERID {text} похож на {app_short(guessed)}.\n"
            "Проверьте. Если всё верно — отправьте этот USERID ещё раз, иначе введите правильный."
        )
        return
    await state.update_data(uid=int(text))
    await state.set_state(OrderFulfillStates.waiting_username)
    await message.answer("Введите USERNAME:")


@router.message(OrderFulfillStates.waiting_username)
async def oful_username(message: Message, state: FSMContext) -> None:
    uname = (message.text or "").strip()
    if not uname:
        await message.answer("USERNAME не может быть пустым. Попробуйте ещё раз:")
        return
    await state.update_data(uname=uname)
    await state.set_state(OrderFulfillStates.waiting_due)
    await message.answer(
        "Введите дату отключения (YYYY-MM-DD HH:MM:SS):\n"
        "Пример: 2025-10-20 15:35:43",
    )


@router.message(OrderFulfillStates.waiting_due)
async def oful_due(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    dt = parse_datetime_human(text)
    if not dt:
        await message.answer("Неверный формат. Используйте YYYY-MM-DD HH:MM:SS. Ещё раз:")
        return
    await state.update_data(due=dt.isoformat())
    await state.set_state(OrderFulfillStates.waiting_key_code)
    order = await _get_order((await state.get_data()).get("order_id"))
    if order and order["app"] == SYS:
        await message.answer("Введите код ключа SyS-VPN (формат XXXXX-XXXXX):")
    else:
        await message.answer("Введите код ключа (текст для отправки дилеру):")


@router.message(OrderFulfillStates.waiting_key_code)
async def oful_key_code(message: Message, state: FSMContext) -> None:
    key_code = (message.text or "").strip()
    if not key_code:
        await message.answer("Код ключа не может быть пустым. Ещё раз:")
        return
    data = await state.get_data()
    oid = data["order_id"]
    order = await _get_order(oid)
    if not order:
        await state.clear()
        await message.answer("Заказ не найден.")
        return
    if order["app"] == SYS:
        norm = normalize_sys_code(key_code)
        if not norm:
            await message.answer(
                "❌ Код SyS-VPN должен быть вида XXXXX-XXXXX (10 букв/цифр), например F4SZJ-RF5Z3.\n"
                "Введите ещё раз или /cancel."
            )
            return
        key_code = norm
    await state.update_data(key_code=key_code)
    data = await state.get_data()
    idx = data["key_index"]
    client_name = order["names"][idx]
    dt = datetime.fromisoformat(data["due"])
    price = await get_price()
    await state.set_state(OrderFulfillStates.waiting_confirm)
    await message.answer(
        f"📋 Подтверждение:\n\n"
        f"Приложение: {app_label(order['app'])}\n"
        f"Дилер: {order['dealer_title']}\n"
        f"Клиент: {client_name}\n"
        f"USERID: {uid_str(data['uid'], order['app'])}\n"
        f"USERNAME: {data['uname']}\n"
        f"DUE: {fmt_dt_human(dt)}\n"
        f"Код ключа: <code>{html.escape(data['key_code'])}</code>\n"
        f"Долг: +${price:.2f}\n",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Подтвердить", callback_data="oful:ok"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="oful:cancel"),
            ],
        ]),
    )


_oful_lock = asyncio.Lock()


@router.callback_query(F.data == "oful:ok", OrderFulfillStates.waiting_confirm)
async def oful_confirm(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    # Защита от двойного нажатия: второе нажатие ждёт первое и видит, что шаг уже выполнен.
    async with _oful_lock:
        if await state.get_state() != OrderFulfillStates.waiting_confirm.state:
            await cb.answer("Уже выполнено")
            return
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await _oful_confirm(cb, state, bot)


async def _oful_confirm(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await cb.answer()
    data = await state.get_data()
    oid = data["order_id"]
    order = await _get_order(oid)
    if not order:
        await state.clear()
        await cb.message.answer("Заказ не найден.")
        return

    idx = data["key_index"]
    client_name = order["names"][idx]
    uid = data["uid"]
    uid_disp = uid_str(uid, order["app"])
    uname = data["uname"]
    dt = datetime.fromisoformat(data["due"])
    key_code = data["key_code"]
    dealer_code = order["dealer_code"]
    dealer_chat_id = order["dealer_chat_id"]
    price = await get_price()

    # 1) Добавляем клиента в базу (на имя дилера, с заметкой)
    async with SessionLocal() as session:
        item = Item(
            user_id=uid,
            username=uname,
            due_date=dt,
            dealer=dealer_code,
            note=client_name,
            chat_id=cb.message.chat.id,
            app=order["app"],
        )
        session.add(item)
        await session.commit()

    # 2) Добавляем долг дилеру
    new_bal = await apply_balance_change(
        dealer_code, price, "order", f"Ключ для {client_name} (USERID={uid_disp})"
    )

    # 3) Отправляем дилеру ключ
    if dealer_chat_id:
        bal_abs = f"${abs(new_bal):.2f}" if new_bal is not None else "?"
        if order["app"] == SYS:
            app_block = (
                f"📲 Приложение: {app_label(SYS)}\n"
                f"Скачать (только для Android): {sys_download_url()}\n"
                "Установите приложение, откройте его и введите код ключа.\n\n"
            )
        else:
            app_block = f"📲 Приложение: {app_label(HAPP)}\n\n"
        dealer_text = (
            f"🔑 Ваш ключ готов!\n\n"
            f"Клиент: {client_name}\n"
            f"USERID: {uid_disp}\n"
            f"USERNAME: {uname}\n"
            f"Действует до: {fmt_dt_human(dt)}\n\n"
            + html.escape(app_block)
            + f"Код ключа (нажмите чтобы скопировать):\n"
            f"<code>{html.escape(key_code)}</code>\n\n"
            f"Начислено: ${price:.2f}\n"
            f"Ваш долг: {bal_abs}"
        )
        try:
            await bot.send_message(dealer_chat_id, dealer_text, parse_mode="HTML")
        except Exception:
            await cb.message.answer(f"⚠️ Не удалось отправить ключ дилеру (chat_id={dealer_chat_id}).")

    # 4) Обновляем счётчик
    await _update_order_fulfilled(oid, idx + 1)
    order["fulfilled"] = idx + 1  # update local copy
    await state.clear()

    bal_str = f"${new_bal:.2f}" if new_bal is not None else "?"
    await cb.message.answer(
        f"✅ Ключ {idx + 1}/{len(order['names'])} выполнен! ({app_short(order['app'])})\n"
        f"Клиент: {client_name}, USERID={uid_disp}\n"
        f"Баланс дилера: {bal_str}",
    )

    # Если есть ещё ключи — предлагаем продолжить
    if order["fulfilled"] < len(order["names"]):
        next_name = order["names"][order["fulfilled"]]
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"▶️ Следующий: {next_name}", callback_data=f"oful:{oid}")],
        ])
        await cb.message.answer(
            f"Осталось ключей: {len(order['names']) - order['fulfilled']}",
            reply_markup=kb,
        )
    else:
        await _delete_order(oid)
        await resolve_request(bot, "order", int(oid))
        await cb.message.answer("🎉 Все ключи из заказа выполнены!")


@router.callback_query(F.data == "oful:cancel", OrderFulfillStates.waiting_confirm)
async def oful_cancel(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    await state.clear()
    await cb.message.answer("Отменено. Заказ остаётся в очереди.")



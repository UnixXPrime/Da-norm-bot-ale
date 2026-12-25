import asyncio
import re
from dataclasses import dataclass
from secrets import token_hex
from time import monotonic, time

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.database import DELETE_AGE, execute
from bot.services.access import Problem


async def index_message(message, services):
    sent = int(message.date.timestamp())
    if sent <= time() - DELETE_AGE or message.message_id <= 0:
        return
    author = None if message.sender_chat else message.from_user
    async with services.db.session(write=True) as conn:
        await execute(conn, "INSERT OR REPLACE INTO cleanup_index VALUES (?,?,?,?,?,?)",
                      (message.chat.id, message.message_id, sent, author.id if author else None,
                       (author.username or "").casefold() if author else "",
                       (message.text or message.caption or "").casefold()))


@dataclass
class Plan:
    expires: float
    owner: int
    term: str
    groups: dict
    selected: int | None = None
    ids: set | None = None
    uid: int | None = None


pending: dict[str, Plan] = {}


def expire():
    for key in list(pending):
        if pending[key].expires <= monotonic():
            del pending[key]


async def matches(db, chat, term):
    cutoff = int(time()) - DELETE_AGE
    uid = None
    async with db.session() as conn:
        if term.startswith("@"):
            async with conn.execute(
                "SELECT DISTINCT uid FROM cleanup_index WHERE chat=? AND sent>? AND username=?",
                (chat, cutoff, term[1:]),
            ) as cur:
                authors = await cur.fetchall()
            if len(authors) > 1:
                raise ValueError("Этот ник встречался у разных аккаунтов. Чистка отменена.")
            if not authors:
                return set(), None
            uid = authors[0][0]
            condition, value = "uid=?", uid
        else:
            condition, value = "instr(body,?)>0", term
        async with conn.execute(
            "SELECT mid FROM cleanup_index WHERE chat=? AND sent>? AND " + condition,
            (chat, cutoff, value),
        ) as cur:
            return {row[0] for row in await cur.fetchall()}, uid


def keyboard(token, rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=f"clean:{token}:{action}")]
        for label, action in [*rows, ("Отмена", "cancel")]
    ])


async def cleanup(message: Message, services):
    owner = await services.db.owner_id()
    if not owner or message.from_user.id != owner or message.chat.id != owner:
        return await message.answer("Команда доступна только владельцу в личке.")
    parts = message.text.strip().split(maxsplit=1)
    term = parts[1].strip() if len(parts) == 2 else ""
    if term and term[0] in ('"', "'", "«"):
        closing = "»" if term[0] == "«" else term[0]
        term = term[1:-1].strip() if term.endswith(closing) else ""
    term = term.casefold()
    if not term or len(term) > 256 or (term.startswith("@") and not re.fullmatch(r"@[a-z0-9_]{1,32}", term)):
        return await message.answer('Напиши !Чистка "слово или фраза" либо !Чистка "@username".')
    async with services.db.session() as conn:
        async with conn.execute("""SELECT chat,title FROM known_chats JOIN
            (SELECT DISTINCT chat FROM cleanup_index WHERE sent>?) ON chat_id=chat ORDER BY title""",
            (int(time()) - DELETE_AGE,)) as cur:
            groups = {r[0]: r[1] or str(r[0]) for r in await cur.fetchall()}
    if not groups:
        return await message.answer("Нет доступных сообщений. После обновления бот должен увидеть новые сообщения в группе.")
    expire()
    token = token_hex(8)
    pending[token] = Plan(monotonic()+300, owner, term, groups)
    asyncio.get_running_loop().call_later(301, expire)
    rows = [(f"{title[:42]} · {chat}", chat) for chat, title in groups.items()]
    for i in range(0, len(rows), 20):
        await message.answer(f"Выбери группу для поиска «{term}». Срок выбора — 5 минут.",
                             reply_markup=keyboard(token, rows[i:i+20]))


async def erase(bot, db, chat, ids):
    # Telegram skips missing messages in a batch. Split rejected batches to isolate failures.
    count = 0
    queue = [ids[i:i+100] for i in range(0, len(ids), 100)]
    while queue:
        batch = queue.pop()
        try:
            ok = await bot.delete_messages(chat, batch)
        except TelegramBadRequest as exc:
            if "message can't be deleted" not in exc.message.lower():
                break
            if len(batch) > 1:
                half = len(batch)//2
                queue.extend([batch[:half], batch[half:]])
            continue
        except TelegramAPIError:
            break
        if ok:
            await db.forget_messages(chat, batch)
            count += len(batch)
    return count


async def choose_cleanup(query: CallbackQuery, services):
    msg = query.message
    _, token, action = query.data.split(":", 2)
    expire()
    plan = pending.get(token)
    if (not isinstance(msg, Message) or msg.chat.type != "private" or not plan
            or query.from_user.id != plan.owner or msg.chat.id != plan.owner
            or await services.db.owner_id() != plan.owner or pending.get(token) is not plan):
        return await query.answer("Недоступно или срок истёк. Повтори команду.", show_alert=True)
    pending.pop(token)
    await query.answer()
    if action == "cancel":
        return await msg.edit_text("Чистка отменена.")
    confirm = action == "yes"
    chat = plan.selected if confirm else int(action)
    if chat not in plan.groups:
        return await msg.edit_text("Повтори команду.")
    try:
        await services.access.bot_admin(chat, "can_delete_messages")
        ids, uid = await matches(services.db, chat, plan.term)
    except Problem as exc:
        return await msg.edit_text(exc.ru)
    except ValueError as exc:
        return await msg.edit_text(str(exc))
    except TelegramAPIError:
        return await msg.edit_text("Не удалось проверить права бота. Повтори команду.")
    if not ids:
        return await msg.edit_text("Совпадений среди доступных сообщений за 48 часов нет.")
    title = f"{plan.groups[chat]} ({chat})"
    if not confirm:
        plan.selected, plan.ids, plan.uid = chat, ids, uid
        key = token_hex(8)
        pending[key] = plan
        mode = f"Автор {plan.term} (ID {uid})" if uid else f"Текст или подпись содержит «{plan.term}»"
        return await msg.edit_text(
            f"{title}\n{mode}\nНайдено сообщений за 48 часов — {len(ids)}. Все темы группы. "
            "Удаление для всех необратимо.",
            reply_markup=keyboard(key, [(f"Удалить для всех ({len(ids)})", "yes")]))
    if plan.uid != uid or not plan.ids:
        return await msg.edit_text("Автор изменился. Повтори команду.")
    selected = sorted(ids & plan.ids)
    await msg.edit_text(f"Чистка группы {title}…")
    done = await erase(query.bot, services.db, chat, selected)
    await msg.edit_text(f"{title}\nTelegram принял к удалению {done} из {len(plan.ids)}. "
                        "Уже удалённые сообщения Telegram пропускает.")

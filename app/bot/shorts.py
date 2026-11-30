"""Шортсы в боте: кнопка под вышедшим постом, сценарий на одобрение, готовый ролик автору."""

from __future__ import annotations

import asyncio
import logging
import re
from html import escape

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select

from app import db
from app import transcribe as stt
from app.config import Settings
from app.llm import LLM
from app.models import Draft, Short, ShortStatus
from app.shorts import recorded, service, voice
from app.shorts import script as scripts

log = logging.getLogger(__name__)
_tasks: set[asyncio.Task] = set()  # ссылки на фоновые сборки, чтобы их не собрал сборщик мусора


class ShortAction(CallbackData, prefix="s"):
    action: str  # new | make | regen | regenc | no
    id: int  # для new — номер черновика, дальше — номер шортса


class ShortComment(StatesGroup):
    waiting = State()


def offer_button(draft: Draft) -> InlineKeyboardButton:
    return InlineKeyboardButton(text="🎬 Шортс", callback_data=ShortAction(action="new", id=draft.id).pack())


def script_keyboard(short: Short) -> InlineKeyboardMarkup | None:
    if short.status != ShortStatus.SCRIPT.value:
        return None

    def btn(text: str, action: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=text, callback_data=ShortAction(action=action, id=short.id).pack())

    rows = [[btn("🔄 Заново", "regen"), btn("💬 С комментарием", "regenc")], [btn("❌ Не делать", "no")]]
    if not scripts.has_errors(short.issues):
        rows.insert(0, [btn("🎙 Озвучить и собрать", "make")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def script_text(short: Short, settings: Settings, note: str = "") -> str:
    s = short.script
    speech = sum(len(b["text"]) for b in s["beats"])
    lines = [
        f"<b>Шортс #{short.id}</b> к посту #{short.draft_id} · v{short.version}",
        f"<b>{escape(s['title'])}</b>" if s["title"] else "",
        f"{len(s['beats'])} реплик, {speech} символов: примерно {round(speech / 12.5)} секунд",
        "",
        escape(scripts.to_text(s, scripts.load_config())),
    ]
    for i in short.issues:
        lines.append(("⛔️ " if i["level"] == "error" else "⚠️ ") + escape(i["text"]))
    if short.status == ShortStatus.SCRIPT.value:
        lines.append("\nОзвучил диалог сам? Ответь на это сообщение аудиофайлом: соберу ролик из твоей записи.")
        if voice.make_tts(settings) is None:
            lines.append(
                "Автоозвучка не настроена: в .env нужны ELEVENLABS_API_KEY, SHORTS_VOICE_ROBOT и SHORTS_VOICE_GIRL."
            )
    if note:
        lines.append(f"\n{escape(note)}")
    return "\n".join(x for x in lines if x is not None)[:4000]


async def send_script(bot: Bot, chat_id: int, short: Short, settings: Settings, note: str = "") -> Message:
    return await bot.send_message(
        chat_id, script_text(short, settings, note), parse_mode="HTML", reply_markup=script_keyboard(short)
    )


async def start_short(bot: Bot, chat_id: int, llm: LLM, settings: Settings, draft_id: int) -> str | None:
    """Пишет сценарий по посту и присылает карточку. Возвращает текст отказа, если ролик сделать нельзя."""
    async with db.session() as s:
        draft = await s.get(Draft, draft_id)
        if draft is None:
            return "Такого поста нет."
        if not service.available(draft):
            return "Ролик делается по вышедшему посту из рубрик, перечисленных в data/shorts.yaml."
        await bot.send_message(chat_id, f"Пишу сценарий ролика по посту #{draft.id}…")
        try:
            short = await service.write_script(s, llm, draft)
        except Exception as e:  # сеть, ключ, ответ модели — автору нужна причина
            log.exception("сценарий шортса не получился")
            return f"Не получилось написать сценарий: {e}"
        await send_script(bot, chat_id, short, settings)
    return None


async def _produce(bot: Bot, chat_id: int, settings: Settings, short_id: int, tts: voice.TTS | None = None) -> None:
    async with db.session() as s:
        short = await s.get(Short, short_id)
        try:
            video, total = await service.produce(settings, short, tts)
            script = short.script
            sent = await bot.send_video(
                chat_id,
                FSInputFile(video, filename=f"short_{short.id}.mp4"),
                width=1080,
                height=1920,
                duration=round(total),
                supports_streaming=True,
                caption=f"Шортс #{short.id} к посту #{short.draft_id} готов.",
            )
            short.video_file_id = sent.video.file_id if sent.video else ""
            short.status = ShortStatus.READY.value
            await s.commit()
            text = "\n\n".join(x for x in (script["title"], script["caption"], " ".join(script["hashtags"])) if x)
            if text:
                await bot.send_message(
                    chat_id, f"Подпись для площадок:\n\n<code>{escape(text)}</code>", parse_mode="HTML"
                )
        except Exception as e:
            log.exception("сборка шортса #%s не удалась", short_id)
            await s.rollback()
            short = await s.get(Short, short_id)
            short.status = ShortStatus.SCRIPT.value  # сценарий остаётся, сборку можно повторить
            await s.commit()
            reason = e if isinstance(e, service.ShortError) else f"{type(e).__name__}: {e}"
            await send_script(bot, chat_id, short, settings, note=f"Собрать ролик не получилось: {reason}")


_CARD_RE = re.compile(r"Шортс #(\d+)")
MAX_AUDIO = 20 * 1024 * 1024  # больше бот скачать не может


def replied_short_id(message: Message) -> int | None:
    """Номер шортса, если сообщение — ответ на карточку сценария."""
    card = message.reply_to_message
    found = _CARD_RE.search((card.text or card.caption or "") if card else "")
    return int(found.group(1)) if found else None


async def short_from_recording(message: Message, bot: Bot, settings: Settings, short_id: int) -> None:
    """Автор прислал готовую запись диалога: режем её по репликам сценария и собираем ролик."""
    media = message.audio or message.voice or message.document
    if (media.file_size or 0) > MAX_AUDIO:
        await message.answer("Файл больше 20 МБ, такой мне не скачать. Пришли mp3 покороче или с меньшим битрейтом.")
        return
    async with db.session() as s:
        short = await s.get(Short, short_id)
        if short is None or short.status != ShortStatus.SCRIPT.value:
            await message.answer("Этот сценарий уже в работе или закрыт.")
            return
        if scripts.has_errors(short.issues):
            await message.answer("В сценарии есть ошибки: сначала пересоздай его.")
            return
        await message.answer("Слушаю запись и режу её по репликам, это около минуты…")
        try:
            data = (await bot.download(media.file_id)).read()
            words = await stt.transcribe_words(data, settings)
            pcm = await asyncio.to_thread(voice.decode, data)
            script = {**short.script, "beats": [dict(b) for b in short.script["beats"]]}
            recs = recorded.align(script["beats"], words)
            changed = recorded.adopt_spoken(script["beats"], words, recs)
            tts = recorded.RecordedTTS(pcm, words, script["beats"])
        except (stt.TranscribeUnavailable, voice.VoiceError) as e:
            await message.answer(f"Не получилось разобрать запись: {e}")
            return
        except TelegramAPIError as e:
            await message.answer(f"Не получилось скачать запись: {e}")
            return
        short.script, short.status = script, ShortStatus.RENDERING.value
        await s.commit()
    note = (
        f"Реплики {', '.join(map(str, changed))} в записи звучат иначе, чем в сценарии: в субтитрах будет сказанное. "
        if changed
        else ""
    )
    await message.answer(f"{note}Собираю ролик #{short_id} из твоей записи. Это несколько минут, файл пришлю сюда.")
    task = asyncio.create_task(_produce(bot, message.chat.id, settings, short_id, tts))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def open_scripts(message: Message) -> dict | bool:
    """Фильтр: есть ли сценарии, ждущие озвучки. Их номера уходят в обработчик."""
    async with db.session() as s:
        ids = list(await s.scalars(select(Short.id).where(Short.status == ShortStatus.SCRIPT.value).order_by(Short.id)))
    return {"short_ids": ids} if ids else False


def build_shorts_router(admin_id: int) -> Router:
    router = Router(name="shorts")
    router.message.filter(F.from_user.id == admin_id)
    router.callback_query.filter(F.from_user.id == admin_id)

    @router.message(
        F.reply_to_message, F.audio | F.voice | F.document, F.func(lambda m: replied_short_id(m) is not None)
    )
    async def on_recording(message: Message, bot: Bot, settings: Settings) -> None:
        await short_from_recording(message, bot, settings, replied_short_id(message))

    @router.message(~F.reply_to_message, F.audio | F.document.mime_type.startswith("audio/"), open_scripts)
    async def on_loose_recording(message: Message, bot: Bot, settings: Settings, short_ids: list[int]) -> None:
        # Аудиофайл без ответа на карточку: если сценарий ждёт один, запись явно для него.
        # Голосовые сюда не попадают — это заметки автора, их разбирает основной роутер.
        if len(short_ids) == 1:
            await short_from_recording(message, bot, settings, short_ids[0])
        else:
            numbers = ", ".join(f"#{i}" for i in short_ids)
            await message.answer(
                f"Озвучки ждут несколько сценариев ({numbers}). Ответь аудиофайлом на карточку нужного."
            )

    @router.message(Command("short"))
    async def cmd_short(message: Message, command: CommandObject, bot: Bot, settings: Settings, llm: LLM) -> None:
        arg = (command.args or "").strip().lstrip("#")
        if not arg.isdigit():
            await message.answer("Формат: /short номер_поста. Ролик делается по вышедшему посту.")
            return
        if refusal := await start_short(bot, message.chat.id, llm, settings, int(arg)):
            await message.answer(refusal)

    @router.callback_query(ShortAction.filter())
    async def on_short(
        cb: CallbackQuery, callback_data: ShortAction, state: FSMContext, bot: Bot, settings: Settings, llm: LLM
    ) -> None:
        action, chat_id = callback_data.action, cb.message.chat.id
        if action == "new":
            await cb.answer("Пишу сценарий…")
            if refusal := await start_short(bot, chat_id, llm, settings, callback_data.id):
                await cb.message.answer(refusal)
            return
        async with db.session() as s:
            short = await s.get(Short, callback_data.id)
            if short is None:
                await cb.answer("Сценарий не найден.", show_alert=True)
                return
            if short.status != ShortStatus.SCRIPT.value:
                await cb.answer("Этот сценарий уже в работе или закрыт.", show_alert=True)
                return
            if action == "no":
                short.status = ShortStatus.REJECTED.value
                await s.commit()
                await cb.answer("Ок, ролик не делаю")
                await cb.message.edit_reply_markup(reply_markup=None)
            elif action == "make":
                if scripts.has_errors(short.issues):
                    await cb.answer("В сценарии есть ошибки: сначала пересоздай его.", show_alert=True)
                    return
                if voice.make_tts(settings) is None:
                    await cb.answer("Озвучка не настроена: добавь ключ и голоса в .env на сервере.", show_alert=True)
                    return
                short.status = ShortStatus.RENDERING.value
                await s.commit()
                await cb.answer("Собираю ролик")
                await cb.message.edit_reply_markup(reply_markup=None)
                await cb.message.answer(
                    f"Озвучиваю и собираю ролик #{short.id}. Это несколько минут, файл пришлю сюда."
                )
                task = asyncio.create_task(_produce(bot, chat_id, settings, short.id))
                _tasks.add(task)
                task.add_done_callback(_tasks.discard)
            elif action == "regen":
                await cb.answer("Переписываю сценарий…")
                await cb.message.edit_reply_markup(reply_markup=None)
                try:
                    short = await service.write_script(s, llm, await s.get(Draft, short.draft_id), previous=short)
                except Exception as e:
                    log.exception("сценарий шортса не получился")
                    await cb.message.answer(f"Не получилось переписать сценарий: {e}")
                    return
                await send_script(bot, chat_id, short, settings)
            elif action == "regenc":
                await state.set_state(ShortComment.waiting)
                await state.update_data(short_id=short.id)
                await cb.answer()
                await cb.message.answer(
                    f"Что поправить в сценарии #{short.id}? Напиши одним сообщением. /cancel — отмена."
                )
            else:
                await cb.answer("Неизвестное действие.")

    @router.message(StateFilter(ShortComment.waiting), F.text, ~F.text.startswith("/"))
    async def on_comment(message: Message, state: FSMContext, bot: Bot, settings: Settings, llm: LLM) -> None:
        data = await state.get_data()
        await state.clear()
        async with db.session() as s:
            short = await s.get(Short, data.get("short_id", 0))
            if short is None or short.status != ShortStatus.SCRIPT.value:
                await message.answer("Этот сценарий уже в работе или закрыт.")
                return
            await message.answer("Переписываю сценарий…")
            try:
                short = await service.write_script(
                    s, llm, await s.get(Draft, short.draft_id), comment=message.text, previous=short
                )
            except Exception as e:
                log.exception("сценарий шортса не получился")
                await message.answer(f"Не получилось переписать сценарий: {e}")
                return
            await send_script(bot, message.chat.id, short, settings)

    return router

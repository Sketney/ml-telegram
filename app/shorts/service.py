"""Шортс по вышедшему посту: сценарий через модель, затем озвучка и сборка ролика."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import sys
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from app import rich
from app.config import Settings
from app.generator import GenerationFailed, parse_json_object
from app.llm import LLM
from app.models import Draft, DraftStatus, Short, ShortStatus
from app.rubrics import get_rubric
from app.shorts import script as scripts
from app.shorts import voice

log = logging.getLogger(__name__)
_TAG_RE = re.compile(r"<[^>]+>")
RENDER_TIMEOUT = 25 * 60


class ShortError(RuntimeError):
    """Причина, которую можно показать автору как есть."""


def available(draft: Draft) -> bool:
    """Можно ли предложить ролик: пост вышел и его рубрика есть в списке."""
    return draft.status == DraftStatus.PUBLISHED.value and draft.rubric in scripts.load_config()["rubrics"]


def post_text(draft: Draft) -> str:
    p = draft.payload
    kind = p.get("kind")
    if kind == "quiz":
        options = "\n".join(f"- {o}" for o in p.get("options", []))
        return f"{p.get('question', '')}\n{options}\nПравильный ответ: {p.get('options', [''])[p.get('correct', 0)]}\n{p.get('explanation', '')}"
    if kind == "sheet":
        return json.dumps({k: p.get(k) for k in ("title", "sections", "caption")}, ensure_ascii=False)
    html = rich.to_html(p) if kind == "rich" else p.get("html", "")
    return _TAG_RE.sub("", html.replace("<br>", "\n")).strip()


async def write_script(
    session: AsyncSession, llm: LLM, draft: Draft, comment: str = "", previous: Short | None = None
) -> Short:
    """Пишет сценарий: один вызов модели и одна попытка исправления, если сценарий нельзя собрать."""
    cfg = scripts.load_config()
    system = scripts.system_prompt(cfg)
    base = scripts.user_prompt(
        get_rubric(draft.rubric).title, post_text(draft), comment, previous.script if previous else None
    )
    prompt, result, issues, last = base, None, [], None
    for _ in (1, 2):
        try:
            result, issues = scripts.normalize(parse_json_object(await llm.complete(system, prompt)), cfg)
        except GenerationFailed as e:
            last = e
            prompt = f"{base}\n\nПрошлый ответ не удалось разобрать ({e}). Верни только JSON в заданном формате."
            continue
        errors = [i["text"] for i in issues if i["level"] == "error"]
        if not errors:
            break
        prompt = f"{base}\n\nВ прошлом ответе были ошибки, исправь их:\n" + "\n".join(f"- {e}" for e in errors)
    if result is None:
        raise ShortError(f"модель не вернула сценарий: {last}")
    if previous:
        previous.script, previous.issues, previous.version = result, issues, previous.version + 1
        previous.status = ShortStatus.SCRIPT.value
        short = previous
    else:
        short = Short(draft_id=draft.id, script=result, issues=issues)
        session.add(short)
    await session.commit()
    return short


def missing_sprites(settings: Settings) -> list[str]:
    folder = Path(settings.brand_dir) / "shorts"
    files = [f for who in scripts.load_config()["characters"].values() for f in who["poses"].values()]
    return [f for f in files if not (folder / f).exists()]


def footer(settings: Settings) -> str:
    channel = settings.channel_id if str(settings.channel_id).startswith("@") else ""
    return " · ".join(x for x in (channel, settings.channel_tagline) if x)


async def render_video(job: Path) -> Path:
    """Рендер отдельным процессом: бот в это время отвечает на сообщения."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "app.shorts.video",
        str(job),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), RENDER_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        raise ShortError("рендер шёл дольше 25 минут и был остановлен") from None
    video = Path(json.loads(job.read_text(encoding="utf-8"))["out"])
    if proc.returncode != 0 or not video.exists():
        log.error("рендер шортса не удался: %s", out.decode(errors="replace")[-2000:])
        raise ShortError("рендер не удался, подробности в логе бота")
    return video


async def produce(settings: Settings, short: Short, tts: voice.TTS | None = None) -> tuple[Path, float]:
    """Озвучивает и собирает ролик. Возвращает файл и длительность в секундах.

    tts — готовая озвучка (например, запись автора); без неё реплики озвучивает настроенный сервис.
    """
    tts = tts or voice.make_tts(settings)
    if tts is None:
        raise ShortError(
            "озвучка не настроена: нужны ELEVENLABS_API_KEY, SHORTS_VOICE_ROBOT и SHORTS_VOICE_GIRL в .env"
        )
    if lost := missing_sprites(settings):
        raise ShortError("нет картинок персонажей в папке brand/shorts: " + ", ".join(lost[:4]))
    cfg = scripts.load_config()
    work = Path(settings.shorts_dir) / f"{short.id}_v{short.version}"
    shutil.rmtree(work, ignore_errors=True)
    try:
        job = await voice.build(
            short.script, tts, work, cfg["characters"], Path(settings.brand_dir) / "shorts", footer(settings)
        )
    except voice.VoiceError as e:
        raise ShortError(str(e)) from e
    video = await render_video(job)
    total = json.loads(job.read_text(encoding="utf-8"))["total"]
    (work / "audio.wav").unlink(missing_ok=True)
    return video, total

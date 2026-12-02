"""Шортсы: проверка сценария, время слов, сборка дорожки и кадров, путь в боте."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

from app import db
from app.bot.shorts import ShortAction
from app.models import Draft, Short, ShortStatus
from app.shorts import script as scripts
from app.shorts import service, video, voice
from tests.conftest import ADMIN
from tests.test_bot_flow import gen

RAW = {
    "title": "Тест",
    "caption": "Подпись",
    "hashtags": ["ml", "#llm"],
    "beats": [
        {
            "who": "girl",
            "shot": "closeup",
            "pose": "ask",
            "text": "Temperature ноль — и ответ всегда одинаковый, да?",
            "banner": "Temperature = 0",
            "scenes": [{"type": "title", "params": {"text": "на крупном плане сцен нет"}}],
        },
        {
            "who": "robot",
            "shot": "duo",
            "pose": "nope",
            "other": "listen",
            "text": "Почти. Сначала модель ставит каждому слову оценку.",
            "say": "Почти. Сначала модэль ставит каждому слову оценку.",
            "scenes": [
                {"type": "chapter", "at": 0, "params": {"n": 1, "title": "Что это"}},
                {
                    "type": "options",
                    "at": "модель",
                    "params": {"items": [{"label": "кот", "value": 2}, {"label": "пёс", "value": 1}], "mark": 0},
                },
                {
                    "type": "bars",
                    "at": "слона",
                    "params": {
                        "labels": ["а", "б"],
                        "values": ["87%", "12,5"],
                        "to": {"values": [51, 31], "at": "оценку"},
                    },
                },
                {"type": "bars", "params": {"labels": ["а"], "values": [1]}},
            ],
        },
        {"who": "ghost", "text": "меня нет"},
        {"who": "girl", "shot": "duo", "pose": "think", "text": "И что это меняет?"},
        {
            "who": "robot",
            "shot": "board",
            "pose": "explain",
            "text": "Маленькое число отдаёт всё лидеру.",
            "say": "слов меньше",
            "scenes": [
                {
                    "type": "checklist",
                    "params": {"rows": [{"ok": True, "text": "раз"}, {"ok": False, "text": "два", "sub": "нет"}]},
                }
            ],
        },
        {"who": "girl", "shot": "closeup", "pose": "gotit", "text": "Поняла!"},
        {
            "who": "robot",
            "shot": "closeup",
            "pose": "happy",
            "text": "Разбор — в канале.",
            "banner": "@канал",
            "stamp": True,
        },
    ],
}


def test_normalize_keeps_what_can_be_drawn():
    cfg = scripts.load_config()
    sc, issues = scripts.normalize(RAW, cfg)
    assert not scripts.has_errors(issues)
    assert [b["who"] for b in sc["beats"]] == [
        "girl",
        "robot",
        "girl",
        "robot",
        "girl",
        "robot",
    ]  # неизвестный персонаж выпал
    assert sc["beats"][0]["scenes"] == []  # сцены на крупном плане не нужны
    robot = sc["beats"][1]
    assert robot["pose"] == cfg["characters"]["robot"]["listen"]  # неизвестная поза заменена
    assert [s["type"] for s in robot["scenes"]] == ["chapter", "options", "bars"]  # третья сцена сверх лимита отброшена
    assert robot["scenes"][1]["at"] == "модель" and robot["scenes"][2]["at"] == 0  # слова «слона» в реплике нет
    bars = robot["scenes"][2]["params"]
    assert bars["values"] == [87.0, 12.5] and bars["decimals"] == 1 and bars["to"]["values"] == [51.0, 31.0]
    assert robot["say"] and sc["beats"][3]["say"] == ""  # say с другим числом слов сбил бы субтитры
    assert sc["hashtags"] == ["#ml", "#llm"]
    assert any("пропущена" in i["text"] for i in issues)
    text = scripts.to_text(sc, cfg)
    assert "глава 1 «Что это»" in text and "плашка «Temperature = 0»" in text


def test_script_without_scenes_cannot_be_rendered():
    cfg = scripts.load_config()
    beats = [{"who": "girl" if i % 2 else "robot", "shot": "duo", "text": f"Реплика номер {i}."} for i in range(7)]
    _, issues = scripts.normalize({"beats": beats}, cfg)
    assert scripts.has_errors(issues)
    _, issues = scripts.normalize({"beats": beats[:3]}, cfg)
    assert any("нужно хотя бы 6" in i["text"] for i in issues)


def test_word_times_from_alignment_and_respelled_text():
    text = "Топ пи  режет хвост."
    starts = [i * 0.1 for i in range(len(text))]
    said = voice.words_from_alignment(list(text), starts, [s + 0.1 for s in starts])
    assert [w for w, _, _ in said] == ["Топ", "пи", "режет", "хвост."] and said[2][1] == pytest.approx(0.8)
    words = voice.match_words(["Top", "p", "режет", "хвост."], said, 2.0)  # субтитр написан иначе, чем произнесено
    assert [w for w, _, _ in words] == ["Top", "p", "режет", "хвост."]
    assert words[0][1] == 0.0 and words[-1][2] == 2.0 and words[2][1] == pytest.approx(0.8)
    assert [w[1] for w in words] == sorted(w[1] for w in words)
    dash = voice.match_words(["Большое", "—", "шансы"], [("Большое", 0.0, 0.5), ("шансы", 0.7, 1.2)], 1.2)
    assert dash[1][0] == "—" and dash[1][1] == dash[1][2] == 0.5


def make_sprites(folder: Path, cfg: dict) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for who in cfg["characters"].values():
        for name in who["poses"].values():
            im = Image.new("RGB", (200, 300), (252, 5, 250))
            ImageDraw.Draw(im).ellipse((40, 30, 160, 280), fill=(240, 200, 120), outline=(0, 0, 0), width=6)
            im.save(folder / name)


@pytest.mark.asyncio
async def test_voice_build_and_frames(tmp_path):
    cfg = scripts.load_config()
    sc, _ = scripts.normalize(RAW, cfg)
    make_sprites(tmp_path / "poses", cfg)
    job_path = await voice.build(
        sc, voice.FakeTTS(), tmp_path / "work", cfg["characters"], tmp_path / "poses", "@канал · девиз"
    )
    job = json.loads(job_path.read_text(encoding="utf-8"))
    assert (tmp_path / "work" / "audio.wav").stat().st_size > 100_000
    starts = [b["start"] for b in job["beats"]]
    assert starts == sorted(starts) and job["total"] > starts[-1]
    assert [s["at"] for s in job["scenes"]] == sorted(s["at"] for s in job["scenes"])
    assert all(s["end"] > s["at"] for s in job["scenes"])
    options = next(s for s in job["scenes"] if s["type"] == "options")
    word = next(w for w in job["beats"][1]["words"] if w[0] == "модель")
    assert options["at"] == word[1]  # сцена привязана к слову, а не к началу реплики
    assert len(job["env"]) == round(job["total"] * video.FPS) or abs(len(job["env"]) - job["total"] * video.FPS) < 2
    events = voice.sound_events(job["beats"], job["scenes"])
    assert {"ding", "whoosh"} <= {name for _, name in events}
    picked = [0, round(options["at"] * video.FPS) + 20, round(job["scenes"][-1]["at"] * video.FPS) + 30]
    video.render(job_path, picked)
    for k in picked:
        im = Image.open(tmp_path / "work" / f"frame_{k:04d}.jpg")
        assert im.size == (video.W, video.H) and np.asarray(im).std() > 10  # кадр не пустой


def test_banner_draws_at_every_moment_of_its_animation():
    beat = video.Beat("girl", "ask", "closeup", "Текст", 0.0, 2.0, [], banner="Temperature = 0", stamp=True)
    for age in (0.0, 0.1, 0.1000001, 0.2, 0.35, 3.0):  # в первый миг появления плашка нулевого размера
        video.draw_banner(Image.new("RGBA", (video.W, video.H)), beat, age)


def test_key_out_makes_background_transparent():
    im = Image.new("RGB", (60, 60), (252, 5, 250))
    ImageDraw.Draw(im).rectangle((20, 20, 40, 40), fill=(30, 40, 110))
    out = video.key_out(im)
    assert out.getpixel((2, 2))[3] == 0 and out.getpixel((30, 30)) == (30, 40, 110, 255)
    plain = video.key_out(Image.new("RGB", (30, 30), (10, 20, 200)))  # не пурпурный фон не трогаем
    assert plain.getpixel((2, 2))[3] == 255


async def published(tg) -> dict:
    card = await gen(tg, "concept")
    tg.press(ADMIN, card, tg.buttons(card)["✅ Сейчас"])
    await tg.wait_for(lambda: "🎬 Шортс" in tg.buttons(tg.last_card(ADMIN)))
    return tg.last_card(ADMIN)


@pytest.mark.asyncio
async def test_short_flow_in_bot(tg, settings, monkeypatch, tmp_path):
    made = {}

    async def fake_produce(s, short, tts=None):
        made["script"] = short.script
        path = tmp_path / "short.mp4"
        path.write_bytes(b"\x00\x00\x00\x18ftypmp42-fake")
        return path, 42.0

    monkeypatch.setattr(service, "produce", fake_produce)
    monkeypatch.setattr(voice, "make_tts", lambda s: voice.FakeTTS())
    card = await published(tg)
    tg.press(ADMIN, card, tg.buttons(card)["🎬 Шортс"])
    await tg.wait_for(lambda: "Шортс #1" in tg.last_card(ADMIN).get("text", ""))
    script_card = tg.last_card(ADMIN)
    assert "глава 1 «Суть»" in script_card["text"] and "🎙 Озвучить и собрать" in tg.buttons(script_card)
    tg.press(ADMIN, script_card, tg.buttons(script_card)["🎙 Озвучить и собрать"])
    await tg.wait_for(lambda: bool(tg.sent("sendVideo", ADMIN)))
    await tg.wait_for(lambda: any("Подпись для площадок" in m.get("text", "") for m in tg.sent("sendMessage", ADMIN)))
    assert len(made["script"]["beats"]) == 6
    async with db.session() as s:
        short = await s.get(Short, 1)
        assert short.status == ShortStatus.READY.value and short.video_file_id == "vid"


@pytest.mark.asyncio
async def test_short_needs_voice_settings_and_published_post(tg, settings):
    card = await published(tg)
    tg.press(ADMIN, card, tg.buttons(card)["🎬 Шортс"])
    await tg.wait_for(lambda: "Шортс #1" in tg.last_card(ADMIN).get("text", ""))
    script_card = tg.last_card(ADMIN)
    assert (
        "Автоозвучка не настроена" in script_card["text"]
        and "Ответь на это сообщение аудиофайлом" in script_card["text"]
    )
    tg.press(ADMIN, script_card, tg.buttons(script_card)["🎙 Озвучить и собрать"])
    await tg.wait_for(
        lambda: any(m == "answerCallbackQuery" and "не настроена" in p.get("text", "") for m, p in tg.calls)
    )
    assert not tg.sent("sendVideo", ADMIN)
    async with db.session() as s:
        assert (await s.get(Short, 1)).status == ShortStatus.SCRIPT.value
        draft = await s.get(Draft, 1)
    assert ShortAction(action="new", id=draft.id).pack() == tg.buttons(card)["🎬 Шортс"]
    tg.user_message(ADMIN, "/short 99")
    await tg.wait_for(lambda: any("Такого поста нет" in m.get("text", "") for m in tg.sent("sendMessage", ADMIN)))


def test_voice_is_found_by_a_loosely_typed_name():
    listed = [
        {"voice_id": "idLeonid0000000000001", "name": "Leonid Fomichev"},
        {"voice_id": "idAlesia0000000000002", "name": "Alesia K - Interactive Kids Teacher"},
        {"voice_id": "idRachel000000000003", "name": "Rachel"},
    ]
    assert voice.pick_voice("leonid Fomichev", listed) == "idLeonid0000000000001"
    assert voice.pick_voice("Allesia K - interracrive Kids teacher", listed) == "idAlesia0000000000002"
    assert voice.pick_voice("Allesia K", listed) == "idAlesia0000000000002"
    assert voice.pick_voice("Борис", listed) is None  # непохожее имя не подменяем чужим голосом


@pytest.mark.asyncio
async def test_recorded_dialog_is_cut_into_beats():
    from app.shorts.recorded import RecordedTTS, spoken_text

    beats = [
        {"who": "girl", "text": "Почему бот всё забывает?"},
        {"who": "robot", "text": "У модели есть окно — лимит текста."},
        {"who": "girl", "text": "То есть получается, это не память?"},
    ]
    said = [
        "Почему",
        "бот",
        "всё",
        "забывает?",
        "У",
        "модели",
        "есть",
        "окно",
        "лимит",
        "текста.",
        "Ну",
        "то",
        "есть",
        "получается,",
        "это",
        "не",
        "память?",
    ]
    words, t = [], 0.2
    for i, w in enumerate(said):  # автор добавил «Ну» и не произнёс тире: запись — источник правды
        words.append({"w": w, "s": round(t, 2), "e": round(t + 0.3, 2)})
        t += 0.3 + (0.6 if w.endswith(("?", ".")) else 0.05)
    sr = voice.SR
    pcm = np.zeros(round((t + 0.5) * sr), np.float32)
    for w in words:
        pcm[round(w["s"] * sr) : round(w["e"] * sr)] = 0.3
    tts = RecordedTTS(pcm, words, beats)
    assert [spoken_text(words, r) for r in tts.recs] == [
        "Почему бот всё забывает?",
        "У модели есть окно лимит текста.",
        "Ну то есть получается, это не память?",
    ]
    assert all(pcm[round(c * sr)] == 0 for c in tts.cuts[1:-1])  # режем в тишине между репликами
    clip, rel = await tts.say("", "girl")
    assert [w for w, _, _ in rel] == ["Почему", "бот", "всё", "забывает?"] and len(clip) == round(tts.cuts[1] * sr)
    with pytest.raises(voice.VoiceError):
        RecordedTTS(pcm, words[:4], beats)  # озвучена только первая реплика


@pytest.mark.asyncio
async def test_short_from_authors_recording(tg, settings, monkeypatch, tmp_path):
    """Автор озвучил диалог сам и ответил на карточку сценария файлом: ролик собирается из записи."""
    from app import transcribe as stt
    from app.shorts.recorded import RecordedTTS

    got = {}

    async def fake_produce(s, short, tts=None):
        got["tts"], got["script"] = tts, short.script
        path = tmp_path / "short.mp4"
        path.write_bytes(b"\x00\x00\x00\x18ftypmp42-fake")
        return path, 20.0

    async def fake_words(data, s):
        async with db.session() as ses:
            beats = (await ses.get(Short, 1)).script["beats"]
        words, t = [], 0.1
        for i, b in enumerate(beats):
            text = (
                "Смотри, тут вообще всё совсем иначе устроено." if i == 1 else b["text"]
            )  # автор переписал вторую реплику
            for w in text.split():
                words.append({"w": w, "s": round(t, 2), "e": round(t + 0.25, 2)})
                t += 0.3
            t += 0.5
        got["seconds"] = t
        return words

    monkeypatch.setattr(service, "produce", fake_produce)
    monkeypatch.setattr(stt, "transcribe_words", fake_words)
    monkeypatch.setattr(voice, "decode", lambda data: np.zeros(voice.SR * 40, np.float32))
    card = await published(tg)
    tg.press(ADMIN, card, tg.buttons(card)["🎬 Шортс"])
    await tg.wait_for(lambda: "Шортс #1" in tg.last_card(ADMIN).get("text", ""))
    script_card = tg.last_card(ADMIN)
    tg.user_document(
        ADMIN,
        "dialog.mp3",
        b"ID3-fake-audio",
        reply_to={
            "message_id": script_card["message_id"],
            "date": 0,
            "chat": {"id": ADMIN, "type": "private"},
            "text": script_card["text"],
        },
    )
    await tg.wait_for(lambda: bool(tg.sent("sendVideo", ADMIN)))
    assert isinstance(got["tts"], RecordedTTS) and len(got["tts"].recs) == 6
    assert (
        got["script"]["beats"][1]["text"] == "Смотри, тут вообще всё совсем иначе устроено."
    )  # в субтитрах — сказанное
    assert got["script"]["beats"][0]["text"] == "А это правда так работает?"
    assert any("Реплики 2 в записи звучат иначе" in m.get("text", "") for m in tg.sent("sendMessage", ADMIN))
    async with db.session() as s:
        assert (await s.get(Short, 1)).status == ShortStatus.READY.value


@pytest.mark.asyncio
async def test_audio_without_reply_goes_to_the_only_waiting_script(tg, settings, monkeypatch):
    from app.bot import shorts as bot_shorts

    seen = []

    async def fake_from_recording(message, bot, s, short_id):
        seen.append(short_id)

    monkeypatch.setattr(bot_shorts, "short_from_recording", fake_from_recording)
    card = await published(tg)
    tg.press(ADMIN, card, tg.buttons(card)["🎬 Шортс"])
    await tg.wait_for(lambda: "Шортс #1" in tg.last_card(ADMIN).get("text", ""))
    tg._user_media(
        ADMIN,
        audio={"file_id": "a1", "file_unique_id": "a1", "duration": 40, "file_size": 1000, "mime_type": "audio/mpeg"},
    )
    await tg.wait_for(lambda: seen == [1])


def _heard(text: str) -> list[dict]:
    return [{"w": w, "s": float(k), "e": k + 0.5} for k, w in enumerate(text.split())]


def test_recognition_spelling_is_not_an_author_edit():
    """Термин латиницей, записанный распознаванием по-русски, и похожее написание слова текст не меняют."""
    from app.shorts.recorded import adopt_spoken

    beats = [
        {
            "text": "Это reCAPTCHA. Слова брали из старых газет и книг.",
            "say": "Это рикапча. Слова брали из старых газет и книг.",
        },
        {"text": "Так люди помогли оцифровать архив газеты New York Times.", "say": ""},
        {"text": "Первое верно — второму верят.", "say": ""},
    ]
    said = [
        "Это рекапча. Слова брали из старых газет и книг.",
        "Так люди помогли отцифровать архив газеты «Нью -Йорк Таймс».",
        "Первое верно, второму верят.",
    ]
    words, recs = [], []
    for line in said:
        recs.append((len(words), len(words) + len(line.split()) - 1))
        words += _heard(line)
    before = [b["text"] for b in beats]
    assert adopt_spoken(beats, words, recs) == []
    assert [b["text"] for b in beats] == before


def test_author_edit_keeps_script_spelling_around_it():
    """Правка автора попадает в субтитры, а термин и знаки вокруг неё остаются как в сценарии."""
    from app.shorts.recorded import adopt_spoken

    beats = [{"text": "Это reCAPTCHA. Считают слова из книг.", "say": ""}]
    words = _heard("Это рекапча. Считается всё, слова из старых книг.")
    assert adopt_spoken(beats, words, [(0, len(words) - 1)]) == [1]
    assert beats[0]["text"] == "Это reCAPTCHA. Считается всё, слова из старых книг."


def test_word_lost_by_recognition_stays_in_subtitles():
    from app.shorts.recorded import adopt_spoken

    beats = [{"text": "Почему бот забывает, что я говорила в начале?", "say": ""}]
    words = _heard("бот забывает, что я говорила вначале?")
    assert adopt_spoken(beats, words, [(0, len(words) - 1)]) == []
    assert beats[0]["text"] == "Почему бот забывает, что я говорила в начале?"

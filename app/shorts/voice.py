"""Озвучка шортса и сборка звуковой дорожки.

Каждая реплика озвучивается отдельным запросом; сервис возвращает звук и время каждого символа, из которого
получается время слов для субтитров и привязки сцен. Дальше реплики встают на общую шкалу, под них
подкладываются музыка и эффекты, а для рендера пишется job.json.
"""

from __future__ import annotations

import asyncio
import base64
import difflib
import json
import math
import re
import subprocess
import wave
from pathlib import Path
from typing import Protocol

import numpy as np

from app.shorts import scenes, sound
from app.shorts.video import FPS, GAP, norm

SR = sound.SR
LEAD, TAIL = 0.25, 1.4
API = "https://api.elevenlabs.io/v1/text-to-speech/{voice}/with-timestamps"


class VoiceError(RuntimeError):
    pass


class TTS(Protocol):
    async def say(self, text: str, who: str) -> tuple[np.ndarray, list[tuple[str, float, float]]]:
        """Звук (моно, 44.1 кГц, float32) и слова с временем начала и конца."""


def words_from_alignment(chars: list[str], starts: list[float], ends: list[float]) -> list[tuple[str, float, float]]:
    out, cur, s0, e0 = [], "", 0.0, 0.0
    for ch, s, e in zip(chars, starts, ends):
        if ch.isspace():
            if cur:
                out.append((cur, s0, e0))
                cur = ""
            continue
        if not cur:
            s0 = s
        cur, e0 = cur + ch, e
    if cur:
        out.append((cur, s0, e0))
    return out


def decode(data: bytes) -> np.ndarray:
    proc = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-f", "s16le", "-ac", "1", "-ar", str(SR), "pipe:1"],
        input=data,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise VoiceError(f"не удалось разобрать звук от сервиса озвучки: {proc.stderr.decode(errors='replace')[:200]}")
    return np.frombuffer(proc.stdout, np.int16).astype(np.float32) / 32768


VOICES_API = "https://api.elevenlabs.io/v1/voices"
_ID_RE = re.compile(r"^[A-Za-z0-9]{18,24}$")


def pick_voice(wanted: str, voices: list[dict]) -> str | None:
    """Идентификатор голоса по названию. Название можно писать неточно: «leonid fomichev», «Allesia K»."""

    def norm_name(name: str) -> str:
        return " ".join(re.sub(r"[^a-zа-я0-9 ]", " ", name.lower()).split())

    want = norm_name(wanted)
    best, best_score = None, 0.0
    for v in voices:
        full = norm_name(v.get("name", ""))
        short = norm_name(v.get("name", "").split(" - ")[0])  # «Имя - описание голоса»
        score = max(difflib.SequenceMatcher(a=want, b=x).ratio() for x in (full, short, full[: len(want)]) if x or want)
        if score > best_score:
            best, best_score = v.get("voice_id"), score
    return best if best_score >= 0.72 else None


class ElevenLabs:
    def __init__(self, api_key: str, voices: dict[str, str], model: str = "eleven_multilingual_v2") -> None:
        self.key, self.voices, self.model = api_key, voices, model
        self._ids: dict[str, str] = {}

    async def voice_id(self, who: str) -> str:
        """В настройках голос задан идентификатором или названием; название ищем в голосах аккаунта."""
        wanted = self.voices[who].strip()
        if _ID_RE.match(wanted):
            return wanted
        if who not in self._ids:
            import aiohttp

            async with (
                aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as http,
                http.get(VOICES_API, headers={"xi-api-key": self.key}) as resp,
            ):
                if resp.status != 200:
                    raise VoiceError(f"не удалось получить список голосов ({resp.status}): {(await resp.text())[:200]}")
                listed = (await resp.json()).get("voices", [])
            found = pick_voice(wanted, listed)
            if not found:
                names = ", ".join(sorted(v.get("name", "") for v in listed)[:25])
                raise VoiceError(
                    f"голос «{wanted}» не найден среди голосов аккаунта. Добавь его в «Мои голоса» или укажи идентификатор. Есть: {names}"
                )
            self._ids[who] = found
        return self._ids[who]

    async def say(self, text: str, who: str) -> tuple[np.ndarray, list[tuple[str, float, float]]]:
        import aiohttp

        body = {"text": text, "model_id": self.model, "voice_settings": {"stability": 0.5, "similarity_boost": 0.75}}
        url = API.format(voice=await self.voice_id(who))
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as http,
            http.post(
                url, params={"output_format": "mp3_44100_128"}, json=body, headers={"xi-api-key": self.key}
            ) as resp,
        ):
            if resp.status != 200:
                detail = (await resp.text())[:300]
                raise VoiceError(f"сервис озвучки ответил {resp.status}: {detail}")
            data = await resp.json()
        pcm = await asyncio.to_thread(decode, base64.b64decode(data["audio_base64"]))
        al = data.get("alignment") or {}
        words = words_from_alignment(
            al.get("characters", []),
            al.get("character_start_times_seconds", []),
            al.get("character_end_times_seconds", []),
        )
        return pcm, words


class FakeTTS:
    """Для тестов и пробных сборок: тон вместо голоса, время слов — пропорционально длине."""

    async def say(self, text: str, who: str) -> tuple[np.ndarray, list[tuple[str, float, float]]]:
        words = text.split()
        dur = max(0.6, 0.075 * len(text))
        t = np.arange(round(dur * SR)) / SR
        freq = 150 if who == "robot" else 240
        pcm = (0.3 * np.sin(2 * np.pi * freq * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 4 * t))).astype(np.float32)
        total, at, out = sum(len(w) + 1 for w in words), 0.0, []
        for w in words:
            d = dur * (len(w) + 1) / total
            out.append((w, at, at + d))
            at += d
        return pcm, out


def make_tts(settings) -> TTS | None:
    """None — озвучка не настроена: нет ключа или голосов."""
    if settings.shorts_tts == "fake":
        return FakeTTS()
    voices = {"robot": settings.shorts_voice_robot, "girl": settings.shorts_voice_girl}
    if not settings.elevenlabs_api_key or not all(voices.values()):
        return None
    return ElevenLabs(settings.elevenlabs_api_key, voices, settings.shorts_tts_model)


# --- обработка реплики -------------------------------------------------------


def trim(pcm: np.ndarray, pad: float = 0.06) -> tuple[np.ndarray, float]:
    """Убирает тишину по краям; возвращает звук и сколько секунд срезано в начале."""
    win = SR * 20 // 1000
    energy = np.sqrt(np.convolve(pcm**2, np.ones(win) / win, mode="same"))
    loud = np.nonzero(energy > max(energy.max() * 0.04, 1e-4))[0]
    if not len(loud):
        return pcm, 0.0
    a, b = max(loud[0] - round(pad * SR), 0), min(loud[-1] + round((pad + 0.1) * SR), len(pcm))
    return pcm[a:b], a / SR


def level(pcm: np.ndarray, rms_db: float = -19.0) -> np.ndarray:
    """Одинаковая громкость реплик и мягкий потолок."""
    loud = pcm[np.abs(pcm) > 0.02]
    gain = 10 ** (rms_db / 20) / max(float(np.sqrt(np.mean(loud**2))) if len(loud) else 1.0, 1e-4)
    return np.tanh(pcm * gain * 1.2) / 1.2


def fade(pcm: np.ndarray, ms: int = 25) -> np.ndarray:
    n = min(SR * ms // 1000, len(pcm) // 2)
    pcm = pcm.copy()
    pcm[:n] *= np.linspace(0, 1, n)
    pcm[len(pcm) - n :] *= np.linspace(1, 0, n)
    return pcm


def match_words(script: list[str], said: list[tuple[str, float, float]], dur: float) -> list[tuple[str, float, float]]:
    """Время слов субтитра по времени произнесённых слов. Текст для озвучки может отличаться от субтитра
    («temperature» и «температура»), поэтому ищем по порядку, а несовпавшим словам даём время соседей."""
    spoken = [norm(w) for w, _, _ in said]
    times, j = [], 0
    for wd in script:
        key = norm(wd)
        hit = next(
            (
                k
                for k in range(j, min(j + 3, len(spoken)))
                if key and spoken[k] and (spoken[k] == key or spoken[k].startswith(key) or key.startswith(spoken[k]))
            ),
            None,
        )
        if hit is None and key and j < len(spoken) and len(script) == len([s for s in spoken if s]):
            hit = j  # число слов совпадает: другое написание того же слова
        times.append(None if hit is None else (said[hit][1], said[hit][2]))
        j = j if hit is None else hit + 1
    out, last = [], 0.0
    for i, wd in enumerate(script):
        if times[i] is None:
            nxt = next((times[k][0] for k in range(i + 1, len(script)) if times[k]), dur)
            times[i] = (last, last) if not norm(wd) else (last, max(nxt, last))
        s0, e0 = min(max(times[i][0], last if i else 0.0), dur), min(max(times[i][1], last), dur)
        out.append((wd, s0, e0))
        last = e0
    if out:
        out[0] = (out[0][0], 0.0, out[0][2])
        out[-1] = (out[-1][0], out[-1][1], dur)
    return out


async def build(
    script: dict, tts: TTS, work: Path, characters: dict, sprites: Path, footer: str, music: bool = True
) -> Path:
    """Озвучивает сценарий, сводит дорожку и пишет job.json для рендера. Возвращает путь к job.json."""
    work.mkdir(parents=True, exist_ok=True)
    t, parts, beats, flat = LEAD, [], [], []
    for i, b in enumerate(script["beats"]):
        pcm, said = await tts.say(b.get("say") or b["text"], b["who"])
        if len(pcm) < SR // 10:
            raise VoiceError(f"реплика {i + 1}: сервис озвучки вернул пустой звук")
        clip, cut = trim(pcm)
        clip = fade(level(clip))
        dur = len(clip) / SR
        said = [(w, max(s - cut, 0.0), max(e - cut, 0.0)) for w, s, e in said]
        rel = match_words(b["text"].split(), said, dur)
        words = [[w, round(t + s, 3), round(t + e, 3)] for w, s, e in rel]
        beats.append(
            {
                **{k: b.get(k, "") for k in ("who", "pose", "shot", "text", "other", "banner")},
                "stamp": bool(b.get("stamp")),
                "start": round(t, 3),
                "dur": round(dur, 3),
                "words": words,
            }
        )
        mine, last_at = b.get("scenes", []), -1.0
        for j, sc in enumerate(mine):  # без привязки к слову сцены делят реплику поровну; первая — с её начала
            anchor = sc.get("at") or 0
            at = t - GAP / 2 if j == 0 else t + dur * j / len(mine)
            if isinstance(anchor, str) and norm(anchor):
                at = next((ws for w, ws, _ in words if norm(w).startswith(norm(anchor))), at)
            at = max(at, last_at + 0.4)  # каждой сцене — хотя бы мгновение на экране
            last_at = at
            flat.append({"type": sc["type"], "params": sc["params"], "at": round(at, 3), "beat": i})
        parts.append((round(t * SR), clip))
        t += dur + GAP
    total = t - GAP + TAIL
    flat.sort(key=lambda s: s["at"])
    for sc, nxt in zip(flat, flat[1:] + [None]):
        beat = beats[sc["beat"]]
        sc["end"] = round(min(nxt["at"] if nxt else total, beat["start"] + beat["dur"] + GAP), 3)

    voice = np.zeros(round(total * SR) + 1, np.float32)
    for at, clip in parts:
        voice[at : at + len(clip)] += clip
    final = sound.soundtrack(voice, sound_events(beats, flat)) if music else voice
    audio = work / "audio.wav"
    with wave.open(str(audio), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((final.clip(-1, 1) * 32767).astype(np.int16).tobytes())

    n, hop = math.ceil(total * FPS), SR / FPS  # персонажи двигаются под голос, а не под музыку
    rms = np.array([np.sqrt(np.mean(voice[round(k * hop) : round((k + 1) * hop) + 1] ** 2) + 1e-9) for k in range(n)])
    env = np.clip(rms / max(np.percentile(rms[rms > 0.01], 90) if (rms > 0.01).any() else 1.0, 1e-4), 0, 1)
    out, v = [], 0.0
    for x in env:
        v = float(x) if x > v else v * 0.72 + float(x) * 0.28
        out.append(round(v, 3))
    job = {
        "beats": beats,
        "scenes": flat,
        "env": out,
        "total": round(total, 3),
        "audio": str(audio),
        "out": str(work / "short.mp4"),
        "characters": characters,
        "sprites": str(sprites),
        "footer": footer,
    }
    path = work / "job.json"
    path.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
    return path


def sound_events(beats: list[dict], flat: list[dict]) -> list[tuple[float, str]]:
    ev, prev = [], None
    for b in beats:
        cut = b["start"] - GAP / 2
        if prev and (b["shot"] != prev["shot"] or b["shot"] == "closeup"):
            ev.append((cut - 0.1, "whoosh"))
        if b.get("banner") and prev:
            ev.append((cut + 0.12, "thud" if b.get("stamp") else "pop"))
        prev = b
    for sc in flat:
        owner = beats[sc["beat"]]
        ctx = scenes.Ctx(
            sc["end"] - sc["at"],
            lambda word, o=owner, s=sc: next(
                (ws - s["at"] for w, ws, _ in o["words"] if norm(word) and norm(w).startswith(norm(word))), None
            ),
        )
        ev += [(sc["at"] + dt, name) for dt, name in scenes.sounds(sc["type"], sc["params"], ctx)]
    return sorted(ev)

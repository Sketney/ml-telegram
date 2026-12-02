"""Ролик по готовой записи диалога: автор озвучил сценарий сам (или в стороннем сервисе) и прислал один файл.

Запись распознаётся с временем каждого слова, слова сопоставляются с репликами сценария, и запись режется
на реплики в самых тихих местах между ними. Дальше всё идёт как с обычной озвучкой.
"""

from __future__ import annotations

import difflib
import itertools

import numpy as np

from app.shorts.video import norm
from app.shorts.voice import SR, VoiceError


def align(beats: list[dict], words: list[dict]) -> list[tuple[int, int]]:
    """Для каждой реплики — первое и последнее слово записи (индексы в words). Слова: {"w", "s", "e"}."""
    keep = [i for i, w in enumerate(words) if norm(w["w"])]
    spoken = [norm(words[i]["w"]) for i in keep]
    script, owner = [], []
    for bi, b in enumerate(beats):
        for wd in b["text"].split():
            if norm(wd):
                script.append(norm(wd))
                owner.append(bi)
    first: dict[int, int] = {}
    last: dict[int, int] = {}
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=script, b=spoken, autojunk=False).get_opcodes():
        if tag not in ("equal", "replace") or j2 <= j1:
            continue
        for k in range(i2 - i1):
            j = keep[j1 + min(round(k * (j2 - j1) / (i2 - i1)), j2 - j1 - 1)]
            first.setdefault(owner[i1 + k], j)
            last[owner[i1 + k]] = j
    lost = [i + 1 for i in range(len(beats)) if i not in first]
    if lost:
        raise VoiceError(
            f"в записи не нашлись реплики: {', '.join(map(str, lost))}. Проверь, что озвучен весь сценарий по порядку."
        )
    if any(last[i] >= first[i + 1] for i in range(len(beats) - 1)):
        raise VoiceError("реплики в записи идут не в том порядке, что в сценарии")
    # Слова, которых нет в сценарии (вставки автора), стоят между найденным концом одной реплики и началом
    # следующей. Граница проходит после конца фразы, а если его нет — по самой длинной паузе:
    # так вставка уходит к своей реплике.
    starts = [0]
    for i in range(len(beats) - 1):
        lo, hi = last[i], first[i + 1]
        options = range(lo + 1, hi + 1)
        ended = [j for j in options if words[j - 1]["w"].rstrip('»")')[-1:] in ".!?…"]  # после конца фразы — надёжнее
        starts.append(max(ended or options, key=lambda j: words[j]["s"] - words[j - 1]["e"]))
    return [(starts[i], (starts[i + 1] - 1) if i + 1 < len(starts) else len(words) - 1) for i in range(len(beats))]


def cut_points(pcm: np.ndarray, words: list[dict], recs: list[tuple[int, int]]) -> list[float]:
    """Границы реплик в секундах: самое тихое место между последним словом одной и первым словом следующей."""
    win = SR * 40 // 1000
    energy = np.sqrt(np.convolve(pcm**2, np.ones(win) / win, mode="same"))
    cuts = [0.0]
    for (_, last), (first, _) in itertools.pairwise(recs):
        lo = max(words[last]["e"] - 0.3, words[last]["s"] + 0.1)
        hi = min(words[first]["s"] + 0.3, words[first]["e"] - 0.05)
        a = round(lo * SR)
        b = max(round(hi * SR), a + win)
        cuts.append((a + int(np.argmin(energy[a:b]))) / SR)
    cuts.append(len(pcm) / SR)
    return cuts


def spoken_text(words: list[dict], rec: tuple[int, int]) -> str:
    return " ".join(w["w"] for w in words[rec[0] : rec[1] + 1])


def _close(a: str, b: str) -> bool:
    """Одно и то же слово с точностью до ошибки распознавания: «рикапча» и «рекапча», «оцифровать» и «отцифровать»."""
    return a == b or difflib.SequenceMatcher(a=a, b=b, autojunk=False).ratio() >= 0.8


def _term(token: str) -> bool:
    """Латиница и числа распознавание пишет по-своему («reCAPTCHA» — «рекапча»): это не правка автора."""
    return any(ch.isascii() and ch.isalnum() for ch in token)


def _merge(text: str, say: str, said: str) -> tuple[str, int]:
    """Сводит реплику сценария со сказанным. Возвращает текст для субтитров и сколько слов автор изменил.

    Совпавшие слова берутся из сценария, с его написанием и знаками; изменённые и добавленные — из записи.
    Слово сценария, которого в записи не слышно, остаётся: распознавание иногда теряет слова, особенно первое.
    Термины латиницей и числа остаются как в сценарии.
    """
    script = [(norm(w), k) for k, w in enumerate(text.split()) if norm(w)]
    orig, heard_orig = text.split(), [w for w in said.split() if norm(w)]
    mine = [t for t, _ in script]
    spoken = [norm(w) for w in said.split() if norm(w)]
    # Реплика может быть записана для произношения иначе (`say`): слово считается своим, если похоже
    # на слово из текста или на слово из произношения на том же месте.
    alt = [norm(w) for w in say.split() if norm(w)]
    alt = alt if len(alt) == len(mine) else mine
    known = {}
    for h in set(spoken):
        hit = next((m for m, a in zip(mine, alt) if _close(h, m) or _close(h, a)), None)
        if hit:
            known[h] = hit
    heard = [known.get(h, h) for h in spoken]
    out: list[str] = []
    edits = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=mine, b=heard, autojunk=False).get_opcodes():
        if tag in (
            "equal",
            "delete",
        ):  # слово есть в сценарии, а в записи не нашлось: чаще его пропустило распознавание
            out += orig[script[i1][1] : script[i2 - 1][1] + 1]
            continue
        tail: list[str] = []
        if tag == "replace":  # термины по краям блока остаются из сценария, каждый забирает одно сказанное слово
            while i1 < i2 and j1 < j2 and _term(mine[i1]):
                out.append(orig[script[i1][1]])
                i1, j1 = i1 + 1, j1 + 1
            while i1 < i2 and j1 < j2 and _term(mine[i2 - 1]):
                tail.insert(0, orig[script[i2 - 1][1]])
                i2, j2 = i2 - 1, j2 - 1
        out += heard_orig[j1:j2] + tail
        edits += max(i2 - i1, j2 - j1)
    return " ".join(out), edits


def adopt_spoken(beats: list[dict], words: list[dict], recs: list[tuple[int, int]]) -> list[int]:
    """Если автор при озвучке изменил реплику, в субтитры идёт сказанное. Возвращает номера изменённых реплик.

    Расхождения в написании («в начале» и «вначале», «Easy ML» и «EasyML», «reCAPTCHA» и «рекапча»,
    «оцифровать» и «отцифровать») — это распознавание, а не правка автора: текст сценария остаётся.
    """
    changed = []
    for i, (b, rec) in enumerate(zip(beats, recs), 1):
        said = spoken_text(words, rec)
        glue = lambda s: "".join(norm(w) for w in s.split())
        if glue(said) in (glue(b["text"]), glue(b.get("say") or "")):
            continue  # те же слова, разница только в пробелах и знаках
        merged, edits = _merge(b["text"], b.get("say") or "", said)
        if edits:
            b["text"], b["say"] = merged, ""
            changed.append(i)
    return changed


class RecordedTTS:
    """Отдаёт реплики из записи по порядку: тот же интерфейс, что у сервиса озвучки."""

    def __init__(self, pcm: np.ndarray, words: list[dict], beats: list[dict]) -> None:
        self.pcm, self.words = pcm, words
        self.recs = align(beats, words)
        self.cuts = cut_points(pcm, words, self.recs)
        self._next = 0

    async def say(self, text: str, who: str) -> tuple[np.ndarray, list[tuple[str, float, float]]]:
        i = self._next
        self._next += 1
        t0, t1 = self.cuts[i], self.cuts[i + 1]
        said = [
            (w["w"], max(w["s"] - t0, 0.0), max(min(w["e"], t1) - t0, 0.0))
            for w in self.words[self.recs[i][0] : self.recs[i][1] + 1]
        ]
        return self.pcm[round(t0 * SR) : round(t1 * SR)], said

"""Музыка и звуковые эффекты для шортса. Всё синтезируется кодом: чужих записей и лицензий здесь нет."""

from __future__ import annotations

import numpy as np
from scipy.signal import butter, sosfilt

SR = 44100
RNG = np.random.default_rng(7)  # один и тот же ролик звучит одинаково при каждой сборке


def _t(dur: float) -> np.ndarray:
    return np.arange(round(dur * SR)) / SR


def _filt(x: np.ndarray, kind: str, freq) -> np.ndarray:
    return sosfilt(butter(2, freq, kind, fs=SR, output="sos"), x).astype(np.float32)


def note(freq: float, dur: float, decay: float = 0.9) -> np.ndarray:
    """Мягкая клавиша: основной тон и две гармоники с затуханием."""
    t = _t(dur)
    wave = np.sin(2 * np.pi * freq * t) + 0.42 * np.sin(4 * np.pi * freq * t) + 0.14 * np.sin(6 * np.pi * freq * t)
    return (wave * np.exp(-t / decay) * np.minimum(t / 0.008, 1)).astype(np.float32)


def kick() -> np.ndarray:
    t = _t(0.22)
    freq = 46 + 70 * np.exp(-t / 0.03)
    return (np.sin(2 * np.pi * np.cumsum(freq) / SR) * np.exp(-t / 0.09)).astype(np.float32)


def noise_hit(dur: float, lo: float, hi: float, decay: float) -> np.ndarray:
    t = _t(dur)
    return _filt(RNG.standard_normal(len(t)).astype(np.float32), "bandpass", (lo, hi)) * np.exp(-t / decay).astype(
        np.float32
    )


def add(mix: np.ndarray, sound: np.ndarray, at: float, gain: float = 1.0) -> None:
    i = round(at * SR)
    if i >= len(mix) or i < 0:
        return
    n = min(len(sound), len(mix) - i)
    mix[i : i + n] += sound[:n] * gain


# --- фоновая музыка: спокойный луп на четыре аккорда -------------------------

BPM = 86
MIDI = lambda n: 440.0 * 2 ** ((n - 69) / 12)
CHORDS = [  # Fmaj7 – Em7 – Dm7 – Cmaj7: мягко и без драмы
    (41, (60, 64, 65, 69)),
    (40, (59, 62, 64, 67)),
    (38, (57, 60, 62, 65)),
    (36, (55, 59, 60, 64)),
]


def music(total: float) -> np.ndarray:
    out = np.zeros(round(total * SR) + SR, np.float32)
    beat = 60 / BPM
    bar, k = 0, kick()
    hat, rim = noise_hit(0.05, 6000, 12000, 0.012), noise_hit(0.12, 900, 3500, 0.035)
    while bar * 4 * beat < total:
        t0 = bar * 4 * beat
        root, chord = CHORDS[bar % 4]
        for j, n in enumerate(chord):  # аккорд слегка «перебором», затем тише на синкопе
            add(out, note(MIDI(n), 2.6, 1.1), t0 + j * 0.018, 0.16)
            add(out, note(MIDI(n), 1.2, 0.5), t0 + 2.5 * beat + j * 0.012, 0.08)
        add(out, note(MIDI(root), 1.6, 0.7), t0, 0.34)
        add(out, note(MIDI(root), 0.8, 0.4), t0 + 2.5 * beat, 0.22)
        for b in (0, 2):
            add(out, k, t0 + b * beat, 0.5)
        add(out, k, t0 + 2.75 * beat, 0.28)
        for b in (1, 3):
            add(out, rim, t0 + b * beat, 0.16)
        for e in range(8):  # хэты восьмыми с лёгким свингом
            add(out, hat, t0 + e * beat / 2 + (0.035 if e % 2 else 0), 0.07 if e % 2 else 0.11)
        if bar % 2 == 1:  # редкая «капля» сверху, чтобы луп не казался механическим
            add(out, note(MIDI(chord[-1] + 12), 1.2, 0.5), t0 + 3 * beat, 0.07)
        bar += 1
    out = _filt(out[: round(total * SR) + 1], "lowpass", 5200)
    out = _filt(out, "highpass", 45)
    n = len(out)
    out[: SR // 3] *= np.linspace(0, 1, SR // 3)
    out[n - SR :] *= np.linspace(1, 0, SR)
    return out


# --- эффекты -----------------------------------------------------------------


def pop(freq: float = 760.0) -> np.ndarray:
    t = _t(0.11)
    f = freq * (1 + 0.6 * np.exp(-t / 0.012))
    return (np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-t / 0.03) * np.minimum(t / 0.002, 1)).astype(np.float32)


def whoosh() -> np.ndarray:
    t = _t(0.26)
    x = RNG.standard_normal(len(t)).astype(np.float32)
    lo, hi = _filt(x, "bandpass", (300, 1500)), _filt(x, "bandpass", (1500, 6000))
    mixk = (t / t[-1]) ** 1.5
    return ((lo * (1 - mixk) + hi * mixk) * np.hanning(len(t)) ** 1.5).astype(np.float32)


def ding(freq: float = 1175.0) -> np.ndarray:
    t = _t(0.7)
    w = (
        np.sin(2 * np.pi * freq * t)
        + 0.5 * np.sin(2 * np.pi * freq * 2.0 * t) * np.exp(-t / 0.15)
        + 0.25 * np.sin(2 * np.pi * freq * 3.01 * t) * np.exp(-t / 0.08)
    )
    return (w * np.exp(-t / 0.2) * np.minimum(t / 0.003, 1)).astype(np.float32)


def buzz() -> np.ndarray:
    t = _t(0.3)
    w = np.sign(np.sin(2 * np.pi * 138 * t)) * 0.6 + np.sign(np.sin(2 * np.pi * 146 * t)) * 0.4
    return _filt(w.astype(np.float32), "lowpass", 1400) * (
        np.minimum(t / 0.01, 1) * np.minimum((t[-1] - t) / 0.05, 1)
    ).astype(np.float32)


def thud() -> np.ndarray:
    t = _t(0.2)
    f = 60 + 120 * np.exp(-t / 0.025)
    body = np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-t / 0.06)
    return (body + 0.4 * noise_hit(0.2, 1500, 6000, 0.01)).astype(np.float32)


def slide(f0: float, f1: float, dur: float) -> np.ndarray:
    t = _t(dur)
    f = f0 + (f1 - f0) * (t / dur) ** 0.8
    return (np.sin(2 * np.pi * np.cumsum(f) / SR) * np.hanning(len(t)) ** 0.7).astype(np.float32)


def blips(freqs: tuple, step: float = 0.085) -> np.ndarray:
    out = np.zeros(round((step * len(freqs) + 0.3) * SR), np.float32)
    for i, f in enumerate(freqs):
        add(out, note(f, 0.28, 0.07), i * step, 1.0)
    return out


EFFECTS = {
    "pop": (pop, 0.2),
    "pop_hi": (lambda: pop(1040), 0.18),
    "pop_lo": (lambda: pop(560), 0.2),
    "whoosh": (whoosh, 0.11),
    "ding": (ding, 0.15),
    "buzz": (buzz, 0.11),
    "thud": (thud, 0.3),
    "down": (lambda: slide(620, 330, 0.9), 0.045),
    "up": (lambda: slide(330, 660, 1.0), 0.045),
    "swap": (lambda: blips((740, 988)), 0.17),
    "yes": (lambda: blips((1047, 1319, 1568)), 0.15),
    "no": (lambda: blips((523, 415), 0.11), 0.15),
}


def soundtrack(voice: np.ndarray, events: list[tuple[float, str]], music_db: float = -31.0) -> np.ndarray:
    """Голос + тихая музыка, которая приседает под речь, + эффекты в нужные моменты."""
    total = len(voice) / SR
    bed = music(total)[: len(voice)]
    bed *= 10 ** (music_db / 20) / max(float(np.sqrt(np.mean(bed**2))), 1e-6)
    win = SR * 60 // 1000  # насколько громко говорят прямо сейчас
    loud = np.sqrt(np.convolve(voice**2, np.ones(win) / win, mode="same"))
    loud = np.clip(loud / max(np.percentile(loud, 95), 1e-4), 0, 1)
    duck, v, up, down = np.empty_like(loud), 0.0, 1 - np.exp(-1 / (0.03 * SR)), 1 - np.exp(-1 / (0.35 * SR))
    for i in range(0, len(loud), 64):  # огибающая: быстро вниз под голос, медленно обратно
        x = loud[i]
        v += (x - v) * (up * 64 if x > v else down * 64)
        duck[i : i + 64] = v
    bed *= 1 - 0.5 * np.clip(duck, 0, 1)
    fx = np.zeros_like(voice)
    cache = {}
    for at, name in events:
        make, gain = EFFECTS[name]
        if name not in cache:
            cache[name] = make()
        add(fx, cache[name], at, gain)
    mix = voice + bed + fx
    return (np.tanh(mix * 1.1) / 1.1).astype(np.float32)

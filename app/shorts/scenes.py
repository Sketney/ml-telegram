"""Типовые сцены на «доске» шортса: модель выбирает тип и данные, код рисует и анимирует.

Каждая сцена — функция (доска, время от начала сцены, параметры, контекст). Доска рисуется в двойном размере
и уменьшается, чтобы линии были гладкими. Здесь же — какие звуки сопровождают сцену.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

BLUE, INK, CREAM, ORANGE, LIME = "#0024fd", "#0b0b14", "#fff3d9", "#f68b1f", "#b9f21b"
NAVY, BEIGE, DIM = "#1d2a6b", "#d8cfb4", "#8f8a7c"
FONT_DIRS = (Path("/usr/share/fonts/opentype/inter"), Path("/usr/share/fonts/truetype/inter"))
FALLBACK_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


@cache
def font(weight: str, size: int) -> ImageFont.FreeTypeFont:
    size = max(int(size), 1)  # анимация появления начинается с нулевого размера
    for folder in FONT_DIRS:
        for ext in ("otf", "ttf"):
            path = folder / f"Inter-{weight}.{ext}"
            if path.exists():
                return ImageFont.truetype(str(path), size)
    return ImageFont.truetype(FALLBACK_FONT, size)


def clamp(x: float) -> float:
    return max(0.0, min(1.0, x))


def ease(x: float) -> float:
    return 1 - (1 - clamp(x)) ** 3


def smooth(x: float) -> float:
    x = clamp(x)
    return x * x * (3 - 2 * x)


def pop(x: float) -> float:
    x = clamp(x)
    return 1 + 2.70158 * (x - 1) ** 3 + 1.70158 * (x - 1) ** 2


@dataclass
class Ctx:
    """Что сцена знает о реплике: сколько у неё времени и когда звучит нужное слово (секунды от начала сцены)."""

    dur: float
    word_at: Callable[[str], float | None]


class Board:
    S = 2

    def __init__(self, w: int, h: int):
        self.w, self.h = w, h
        self.im = Image.new("RGBA", (w * self.S, h * self.S), (0, 0, 0, 0))
        self.d = ImageDraw.Draw(self.im)

    def _b(self, box):
        return tuple(round(v * self.S) for v in box)

    def rr(self, box, r, fill=None, outline=None, width=0):
        x0, y0, x1, y1 = box
        if x1 - x0 < 2 or y1 - y0 < 2:
            return
        r = min(r, (x1 - x0) / 2, (y1 - y0) / 2)
        self.d.rounded_rectangle(
            self._b(box), round(r * self.S), fill=fill, outline=outline, width=round(width * self.S)
        )

    def ellipse(self, box, fill=None, outline=None, width=0):
        self.d.ellipse(self._b(box), fill=fill, outline=outline, width=round(width * self.S))

    def line(self, pts, fill, width):
        self.d.line(
            [(x * self.S, y * self.S) for x, y in pts], fill=fill, width=max(round(width * self.S), 1), joint="curve"
        )

    def text(self, xy, s, weight, size, fill, anchor="mm"):
        if size >= 4:
            self.d.text(
                (xy[0] * self.S, xy[1] * self.S), s, font=font(weight, round(size * self.S)), fill=fill, anchor=anchor
            )

    def width_of(self, s, weight, size) -> float:
        return font(weight, round(size * self.S)).getlength(s) / self.S

    def fit(
        self, s: str, weight: str, size: float, max_w: float, max_lines: int = 1, min_size: float = 26
    ) -> tuple[float, list[str]]:
        """Подбирает кегль и переносы, чтобы текст влез в ширину и число строк."""
        while True:
            lines, cur = [], ""
            for wd in s.split():
                probe = f"{cur} {wd}".strip()
                if cur and self.width_of(probe, weight, size) > max_w:
                    lines.append(cur)
                    cur = wd
                else:
                    cur = probe
            lines.append(cur)
            if (
                len(lines) <= max_lines and all(self.width_of(ln, weight, size) <= max_w for ln in lines)
            ) or size <= min_size:
                return size, lines[:max_lines]
            size -= 4

    def block(self, cx, cy, s, weight, size, fill, max_w, max_lines=2, gap=1.14) -> float:
        """Текст в несколько строк по центру точки. Возвращает высоту блока."""
        size, lines = self.fit(s, weight, size, max_w, max_lines)
        step = size * gap
        for i, ln in enumerate(lines):
            self.text((cx, cy - step * (len(lines) - 1) / 2 + i * step), ln, weight, size, fill)
        return step * len(lines)

    def check(self, cx, cy, r, ok: bool):
        self.ellipse((cx - r, cy - r, cx + r, cy + r), fill=LIME if ok else ORANGE, outline=INK, width=4)
        if ok:
            self.line(
                [(cx - r * 0.45, cy + r * 0.02), (cx - r * 0.1, cy + r * 0.38), (cx + r * 0.48, cy - r * 0.34)],
                INK,
                r * 0.2,
            )
        else:
            self.line([(cx - r * 0.36, cy - r * 0.36), (cx + r * 0.36, cy + r * 0.36)], INK, r * 0.2)
            self.line([(cx + r * 0.36, cy - r * 0.36), (cx - r * 0.36, cy + r * 0.36)], INK, r * 0.2)

    def image(self) -> Image.Image:
        return self.im.resize((self.w, self.h), Image.LANCZOS)


def num(v: float, decimals: int) -> str:
    return f"{v:.{decimals}f}".replace(".", ",") if decimals else str(round(v))


def stagger(i: int, n: int, dur: float, lead: float = 0.25, step: float = 0.9) -> float:
    """Когда появляется i-й из n элементов: равномерно, но так, чтобы все успели за время сцены."""
    return lead + i * min(step, max(dur - lead - 0.6, 0.3) / max(n, 1))


def header(b: Board, title: str, y: float = 96) -> float:
    if title:
        b.block(b.w / 2, y, title, "Black", 62, CREAM, b.w - 120, 2)
        return y + 90
    return 60


# --- сцены -------------------------------------------------------------------


def sc_chapter(b: Board, t: float, p: dict, ctx: Ctx) -> None:
    cx, cy = b.w / 2, b.h / 2
    s = pop(t / 0.28)
    r = 150 * s
    b.rr((cx - r, cy - 110 - r, cx + r, cy - 110 + r), 44 * s, fill=LIME, outline=CREAM, width=8)
    b.text((cx, cy - 116), str(p["n"]), "Black", 230 * s, INK)
    a = ease((t - 0.12) / 0.25)
    if a > 0.05:
        b.block(cx, cy + 160 + (1 - a) * 30, p["title"].upper(), "Black", 84, CREAM, b.w - 120, 2)


def sc_title(b: Board, t: float, p: dict, ctx: Ctx) -> None:
    cx, cy = b.w / 2, b.h / 2
    s = pop(t / 0.25)
    h = b.block(cx, cy - (50 if p.get("sub") else 0), p["text"], "Black", 124 * s, CREAM, b.w - 110, 3)
    if p.get("sub") and t > 0.3:
        b.block(cx, cy + h / 2 + 30, p["sub"], "Bold", 54, LIME, b.w - 140, 2)


def sc_number(b: Board, t: float, p: dict, ctx: Ctx) -> None:
    cx, cy = b.w / 2, b.h / 2
    s = pop(t / 0.3)
    size, _ = b.fit(p["value"], "Black", 300, b.w - 140)
    b.text((cx, cy - 70), p["value"], "Black", size * s, LIME)
    if t > 0.3:
        b.block(cx, cy + size / 2 + 20, p["label"], "Black", 62, CREAM, b.w - 140, 2)
    if p.get("sub") and t > 0.6:
        b.block(cx, cy + size / 2 + 150, p["sub"], "Bold", 46, DIM, b.w - 160, 2)


def sc_options(b: Board, t: float, p: dict, ctx: Ctx) -> None:
    """Список «название → значение»: варианты с оценками, параметры с числами. op — приписка к каждому значению."""
    cx = b.w / 2
    top = header(b, p.get("title", ""))
    items = p["items"][:4]
    te = t + (10 if p.get("hold") else 0)
    rows_h = b.h - top - (150 if p.get("note") else 70)
    step = min(170, rows_h / len(items))
    has_value = any(it.get("value") not in (None, "") for it in items)
    op = p.get("op", "")
    lab_w = 420 if has_value else 760
    x0 = cx - (lab_w + (70 + 170 if has_value else 0) + (200 if op else 0)) / 2
    for i, it in enumerate(items):
        t0 = 0.25 + i * 0.28
        if te < t0:
            continue
        a = pop((te - t0) / 0.3)
        y = top + step * (i + 0.5)
        hh = min(62, step * 0.4) * a
        mark = p.get("mark") == i
        b.rr((x0, y - hh, x0 + lab_w, y + hh), 30, fill=LIME if mark and not has_value else CREAM, outline=INK, width=6)
        size, lines = b.fit(str(it["label"]), "Black", 66, lab_w - 50)
        b.text((x0 + lab_w / 2, y - 4), lines[0], "Black", size * a, INK)
        if has_value:
            b.text((x0 + lab_w + 35, y - 4), "→", "Black", 56, DIM)
            vx = x0 + lab_w + 70
            b.rr((vx, y - hh, vx + 170, y + hh), 26, fill=LIME if mark else BEIGE, outline=INK, width=6)
            size, lines = b.fit(str(it.get("value", "")), "Black", 64, 140)
            b.text((vx + 85, y - 4), lines[0], "Black", size * a, INK)
            if op and (p.get("hold") or t > 0.9):
                d = pop((t - (0 if p.get("hold") else 0.9)) / 0.3)
                ox = vx + 190
                b.rr((ox, y - hh * d, ox + 190, y + hh * d), 24, fill=ORANGE, outline=INK, width=6)
                size, lines = b.fit(op, "Black", 60, 160)
                b.text((ox + 95, y - 4), lines[0], "Black", size * d, INK)
    if p.get("note") and te > 1.2:
        b.block(cx, b.h - 84, p["note"], "Bold", 48, LIME, b.w - 120, 2)


def sc_bars(b: Board, t: float, p: dict, ctx: Ctx) -> None:
    """Столбики. Если задан to — на нужном слове перетекают во второй набор значений."""
    cx = b.w / 2
    vals, title, note = [float(v) for v in p["values"]], p.get("title", ""), p.get("note", "")
    to = p.get("to")
    grow = ease(t / 0.6)
    if to:
        at = ctx.word_at(to.get("at", "")) if to.get("at") else None
        at = at if at is not None else max(ctx.dur * 0.55, 1.2)
        k = smooth((t - at) / 0.9)
        vals = [a + (float(c) - a) * k for a, c in zip(vals, to["values"])]
        if k > 0.5:
            title, note = to.get("title", title), to.get("note", note)
    peak = max([float(v) for v in p["values"]] + [float(v) for v in (to or {}).get("values", [])] + [1e-9])
    top = header(b, title, 100) + 40
    base = b.h - (250 if note else 150)
    n = len(vals)
    bw = min(190, (b.w - 160) / n - 40)
    span = (bw + 40) * n - 40
    mark = p.get("mark", max(range(n), key=lambda i: vals[i]) if p.get("mark_max", True) else -1)
    for i, v in enumerate(vals):
        x = cx - span / 2 + i * (bw + 40)
        h = max(v / peak * (base - top - 60) * grow, 8)
        b.rr((x, base - h, x + bw, base), 22, fill=LIME if i == mark else BEIGE, outline=INK, width=6)
        b.text(
            (x + bw / 2, base - h - 42),
            num(v, p.get("decimals", 0)) + p.get("unit", ""),
            "Black",
            min(58, bw * 0.36),
            CREAM,
        )
        size, lines = b.fit(str(p["labels"][i]), "Black", 54, bw + 30)
        b.text((x + bw / 2, base + 48), lines[0], "Black", size, CREAM)
    b.line([(cx - span / 2 - 30, base + 4), (cx + span / 2 + 30, base + 4)], CREAM, 8)
    if note:
        b.block(cx, b.h - 86, note, "Bold", 50, LIME, b.w - 120, 2)


def sc_compare(b: Board, t: float, p: dict, ctx: Ctx) -> None:
    """Две карточки рядом: «было — стало», «один способ — другой»."""
    cx = b.w / 2
    top = header(b, p.get("title", ""))
    cw, gap = (b.w - 150) / 2, 50
    for i, side in enumerate((p["left"], p["right"])):
        t0 = 0.2 + i * 0.5
        if t < t0:
            continue
        a = pop((t - t0) / 0.3)
        x = cx - gap / 2 - cw if i == 0 else cx + gap / 2
        y0, y1 = top + 20, b.h - 90
        mid = (y0 + y1) / 2
        hh = (y1 - y0) / 2 * a
        b.rr((x, mid - hh, x + cw, mid + hh), 36, fill=CREAM, outline=LIME if i else ORANGE, width=9)
        b.block(x + cw / 2, y0 + 80, side["title"], "Black", 56 * a, NAVY, cw - 50, 2)
        if side.get("value"):
            size, lines = b.fit(str(side["value"]), "Black", 130, cw - 110)
            b.text((x + cw / 2, mid - 10), lines[0], "Black", size * a, INK)
        rows = side.get("lines", [])[:3]
        if side.get("value"):
            for j, ln in enumerate(rows):
                b.block(x + cw / 2, mid + 110 + j * 96, ln, "Bold", 42, INK, cw - 56, 2)
        else:  # без большого значения строки и есть содержание карточки: крупнее и по центру
            step = 128
            for j, ln in enumerate(rows):
                b.block(
                    x + cw / 2, mid + 40 - step * (len(rows) - 1) / 2 + j * step, ln, "Black", 54 * a, INK, cw - 60, 2
                )
    if p.get("vs") and t > 0.7:
        s = pop((t - 0.7) / 0.25)
        yv = (top + 20 + b.h - 90) / 2
        b.ellipse((cx - 50 * s, yv - 50 * s, cx + 50 * s, yv + 50 * s), fill=INK, outline=CREAM, width=6)
        b.text((cx, yv - 4), p["vs"], "Black", 50 * s, CREAM)


def sc_checklist(b: Board, t: float, p: dict, ctx: Ctx) -> None:
    cx = b.w / 2
    top = header(b, p.get("title", ""))
    rows = p["rows"][:3]
    step = min(250, (b.h - top - 50) / len(rows))
    for i, row in enumerate(rows):
        t0 = stagger(i, len(rows), ctx.dur)
        if t < t0:
            continue
        s = pop((t - t0) / 0.28)
        y = top + step * (i + 0.5)
        hh = min(96, step * 0.42) * s
        b.rr((cx - 440, y - hh, cx + 440, y + hh), 36, fill=CREAM, outline=INK, width=6)
        b.check(cx - 350, y, 54 * s, bool(row["ok"]))
        size, lines = b.fit(row["text"], "Black", 52, 590, 2)
        ty = y - (34 if row.get("sub") else 0) - (len(lines) - 1) * size * 0.56
        for j, ln in enumerate(lines):
            b.text((cx - 265, ty + j * size * 1.12), ln, "Black", size, INK, anchor="lm")
        if row.get("sub"):
            size2, lines2 = b.fit(row["sub"], "Bold", 44, 590)
            b.text(
                (cx - 265, y + 42 + (len(lines) - 1) * size * 0.5),
                lines2[0],
                "Bold",
                size2,
                NAVY if row["ok"] else "#b04a00",
                anchor="lm",
            )


def sc_steps(b: Board, t: float, p: dict, ctx: Ctx) -> None:
    cx = b.w / 2
    top = header(b, p.get("title", ""))
    items = p["items"][:4]
    step = min(190, (b.h - top - 50) / len(items))
    for i, text in enumerate(items):
        t0 = stagger(i, len(items), ctx.dur, step=0.7)
        if t < t0:
            continue
        s = pop((t - t0) / 0.28)
        y = top + step * (i + 0.5)
        hh = min(74, step * 0.4) * s
        b.rr((cx - 440, y - hh, cx + 440, y + hh), 32, fill=NAVY, outline=CREAM, width=6)
        b.ellipse((cx - 420, y - 50 * s, cx - 320, y + 50 * s), fill=LIME, outline=INK, width=5)
        b.text((cx - 370, y - 4), str(i + 1), "Black", 62 * s, INK)
        size, lines = b.fit(text, "Black", 50, 680, 2)
        for j, ln in enumerate(lines):
            b.text(
                (cx - 290, y - (len(lines) - 1) * size * 0.56 + j * size * 1.12), ln, "Black", size, CREAM, anchor="lm"
            )
        if i < len(items) - 1 and t > t0 + 0.3:
            b.line([(cx - 370, y + hh + 6), (cx - 370, y + step - hh - 6)], CREAM, 6)


def sc_myth(b: Board, t: float, p: dict, ctx: Ctx) -> None:
    """Наивная догадка крупно; с crossed — поверх вылетает крест и вердикт."""
    cx, cy = b.w / 2, b.h / 2 - 30
    te = t + (10 if p.get("crossed") else 0)
    s = pop(te / 0.3)
    b.rr((cx - 430 * s, cy - 230 * s, cx + 430 * s, cy + 230 * s), 44, fill=NAVY, outline=CREAM, width=8)
    b.block(cx, cy, p["text"], "Black", 84 * s, CREAM, 760, 4)
    if not p.get("crossed"):
        if te > 0.5:
            b.text((cx + 370, cy - 250), "?", "Black", 150 * pop((te - 0.5) / 0.25), LIME)
        return
    r = 360 * pop(t / 0.22)
    b.line([(cx - r, cy - r * 0.62), (cx + r, cy + r * 0.62)], ORANGE, 34)
    b.line([(cx + r, cy - r * 0.62), (cx - r, cy + r * 0.62)], ORANGE, 34)
    verdict = p.get("verdict") or "НЕТ"
    w = max(b.width_of(verdict, "Black", 60) + 90, 240)
    b.rr((cx - w / 2, b.h - 190, cx + w / 2, b.h - 76), 30, fill=ORANGE, outline=INK, width=6)
    size, lines = b.fit(verdict, "Black", 60, b.w - 160)
    b.text((cx, b.h - 136), lines[0], "Black", size, INK)


SCENES: dict[str, Callable[[Board, float, dict, Ctx], None]] = {
    "chapter": sc_chapter,
    "title": sc_title,
    "number": sc_number,
    "options": sc_options,
    "bars": sc_bars,
    "compare": sc_compare,
    "checklist": sc_checklist,
    "steps": sc_steps,
    "myth": sc_myth,
}


def draw(b: Board, kind: str, t: float, params: dict, ctx: Ctx) -> None:
    SCENES[kind](b, t, params, ctx)


def sounds(kind: str, p: dict, ctx: Ctx) -> list[tuple[float, str]]:
    """Эффекты сцены: (секунды от её начала, название). Те же моменты, что зритель видит на доске."""
    if kind == "chapter":
        return [(0.02, "ding")]
    if kind in ("title", "number"):
        return [(0.02, "pop")]
    if kind == "options":
        if p.get("hold"):
            return [(0.02, "pop_hi")] if p.get("op") else []
        ev = [
            (0.25 + i * 0.28, name)
            for i, name in zip(range(len(p["items"][:4])), ("pop_lo", "pop", "pop_hi", "pop_hi"))
        ]
        return ev + ([(0.9, "pop_hi")] if p.get("op") else [])
    if kind == "bars":
        to = p.get("to")
        if not to:
            return [(0.05, "up")]
        at = ctx.word_at(to.get("at", "")) if to.get("at") else None
        return [(0.05, "up"), (at if at is not None else max(ctx.dur * 0.55, 1.2), "down")]
    if kind == "compare":
        return [(0.2, "pop_lo"), (0.7, "pop_hi")]
    if kind == "checklist":
        n = len(p["rows"][:3])
        return [(stagger(i, n, ctx.dur), "yes" if row["ok"] else "no") for i, row in enumerate(p["rows"][:3])]
    if kind == "steps":
        n = len(p["items"][:4])
        return [(stagger(i, n, ctx.dur, step=0.7), "pop") for i in range(n)]
    if kind == "myth":
        return [(0.0, "buzz")] if p.get("crossed") else [(0.02, "pop_lo")]
    return []

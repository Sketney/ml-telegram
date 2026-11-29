"""Рендер шортса: кадры рисуются кодом и склеиваются ffmpeg со звуком.

Три плана: «крупный» (один персонаж на весь кадр и плашка сверху), «дуэт» (доска со сценой, персонажи мелко внизу)
и «доска» (сцена на весь кадр). Запускается отдельным процессом, чтобы не занимать бота:

    python -m app.shorts.video job.json

job.json готовит app.shorts.voice: реплики с временем каждого слова, сцены, огибающая голоса, пути к файлам.
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from app.shorts.scenes import CREAM, INK, LIME, ORANGE, Board, Ctx, draw, font, pop

W, H, FPS = 1080, 1920, 30
GAP = 0.2  # пауза между репликами, секунды
BOARD = {"duo": (40, 104, W - 40, 1040), "board": (40, 104, W - 40, 1330)}
SUB_Y = {"duo": 1122, "board": 1432, "closeup": 1392}
DUO_H, DUO_X, DUO_BOTTOM, DESK_Y = 640, {"left": 286, "right": 794}, 1846, 1752
ACCENT = {"left": ORANGE, "right": LIME}


@dataclass
class Scene:
    kind: str
    params: dict
    at: float
    end: float
    beat: int


@dataclass
class Beat:
    who: str
    pose: str
    shot: str
    text: str
    start: float
    dur: float
    words: list
    other: str = ""
    banner: str = ""
    stamp: bool = False
    chunks: list = field(default_factory=list)


@dataclass
class Job:
    beats: list[Beat]
    scenes: list[Scene]
    env: np.ndarray
    total: float
    characters: dict
    sprites: Path
    footer: str


def norm(word: str) -> str:
    return "".join(ch for ch in word.lower().replace("ё", "е") if ch.isalnum())


def load_job(path: Path) -> tuple[Job, dict]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    beats = [
        Beat(
            **{
                k: b[k]
                for k in ("who", "pose", "shot", "text", "start", "dur", "words", "other", "banner", "stamp")
                if k in b
            }
        )
        for b in raw["beats"]
    ]
    scenes = [Scene(s["type"], s["params"], s["at"], s["end"], s["beat"]) for s in raw["scenes"]]
    job = Job(
        beats,
        scenes,
        np.array(raw["env"], np.float32),
        raw["total"],
        raw["characters"],
        Path(raw["sprites"]),
        raw.get("footer", ""),
    )
    for beat in beats:
        chunk(beat)
    return job, raw


# --- персонажи ---------------------------------------------------------------


def key_out(im: Image.Image) -> Image.Image:
    """Однотонный пурпурный фон -> прозрачность. Обводка персонажей чёрная, поэтому край — смесь чёрного с фоном."""
    if im.mode == "RGBA" and im.getchannel("A").getextrema()[0] < 255:
        return im
    px = np.asarray(im.convert("RGB")).astype(np.float32)
    r, g, b = px[..., 0], px[..., 1], px[..., 2]
    bg = np.median(px[:12, :12].reshape(-1, 3), axis=0)
    mag_bg = min(bg[0], bg[2]) - bg[1]
    if mag_bg < 120:  # фон не пурпурный — вырезать нечего
        return im.convert("RGBA")
    mag = np.minimum(r, b) - g
    cand = (mag > 25) & (np.abs(r - b) < 90)
    alpha = np.where(cand, 1 - np.clip((mag - 25) / (mag_bg - 55), 0, 1), 1.0)
    a3 = np.clip(alpha, 1e-3, 1)[..., None]
    rgb = np.where(cand[..., None], np.clip((px - (1 - a3) * bg) / a3, 0, 255), px)
    return Image.fromarray(np.dstack([rgb, alpha * 255]).astype(np.uint8), "RGBA")


def sticker(im: Image.Image, stroke: int) -> Image.Image:
    """Кремовая обводка-«наклейка»: отделяет персонажа от фона и прячет остатки вырезанного фона."""
    grown = im.getchannel("A").filter(ImageFilter.MaxFilter(stroke * 2 + 1)).filter(ImageFilter.GaussianBlur(1.2))
    base = Image.new("RGBA", im.size, CREAM)
    base.putalpha(grown)
    base.alpha_composite(im)
    return base


class Actors:
    def __init__(self, job: Job):
        self.cfg, self.dir = job.characters, job.sprites
        self._cache: dict[tuple, tuple] = {}

    def side(self, who: str) -> str:
        return self.cfg[who].get("side", "left")

    def listen(self, who: str) -> str:
        return self.cfg[who].get("listen") or next(iter(self.cfg[who]["poses"]))

    def get(self, who: str, pose: str, height: int, dim: bool, stroke: int) -> tuple[Image.Image, tuple | None]:
        key = (who, pose, height, dim, stroke)
        if key not in self._cache:
            self._cache[key] = self._load(*key)
        return self._cache[key]

    def _load(self, who: str, pose: str, height: int, dim: bool, stroke: int) -> tuple[Image.Image, tuple | None]:
        cfg = self.cfg[who]
        name = cfg["poses"].get(pose) or cfg["poses"][self.listen(who)]
        im = key_out(Image.open(self.dir / name))
        lamp = None
        if cfg.get("lamp"):  # светящаяся лампа в голове: самое яркое лаймовое пятно в верхней трети
            px = np.asarray(im).astype(np.int32)
            top = px[: im.height // 3]
            ys, xs = np.nonzero((top[..., 1] > 225) & (top[..., 0] > 150) & (top[..., 2] < 150) & (top[..., 3] > 200))
            if len(xs) > 200:
                lamp = (float(xs.mean()) / im.width, float(ys.mean()) / im.height)
        if cfg.get("mirror"):
            im = im.transpose(Image.FLIP_LEFT_RIGHT)
            lamp = (1 - lamp[0], lamp[1]) if lamp else None
        im = sticker(im.resize((round(im.width * height / im.height), height), Image.LANCZOS), stroke)
        if dim:
            px = np.asarray(im).astype(np.float32)
            gray = px[..., :3].mean(axis=2, keepdims=True)
            px[..., :3] = (px[..., :3] * 0.7 + gray * 0.3) * 0.6 + np.array([0, 14, 90]) * 0.4
            im = Image.fromarray(px.clip(0, 255).astype(np.uint8), "RGBA")
        return im, lamp


@cache
def glow_sprite(size: int) -> Image.Image:
    y, x = np.mgrid[-1 : 1 : complex(size), -1 : 1 : complex(size)]
    d = np.clip(1 - np.sqrt(x * x + y * y), 0, 1) ** 2.2
    px = np.zeros((size, size, 4), np.uint8)
    px[..., 0], px[..., 1], px[..., 2] = 205, 255, 90
    px[..., 3] = (d * 255).astype(np.uint8)
    return Image.fromarray(px, "RGBA")


def put(frame: Image.Image, im: Image.Image, cx: float, bottom: float) -> tuple[int, int]:
    x, y = round(cx - im.width / 2), round(bottom - im.height)
    layer = Image.new("RGBA", frame.size, (0, 0, 0, 0))
    layer.paste(im, (x, y))
    frame.alpha_composite(layer)
    return x, y


def put_actor(frame, actors: Actors, who, pose, height, dim, cx, bottom, scale, glow, stroke=6) -> None:
    im, lamp = actors.get(who, pose, height, dim, stroke)
    if abs(scale - 1) > 1e-3:
        im = im.resize((round(im.width * scale), round(im.height * scale)), Image.BILINEAR)
    x, y = put(frame, im, cx, bottom)
    if lamp and glow > 0.03:
        size = round(im.height * 0.5)
        g = glow_sprite(420).resize((size, size), Image.BILINEAR)
        g.putalpha(g.getchannel("A").point(lambda v: int(v * min(glow, 1) * 0.85)))
        put(frame, g, x + lamp[0] * im.width, y + lamp[1] * im.height + size / 2)


# --- фоны --------------------------------------------------------------------


@cache
def bg_board(shot: str, footer: str) -> Image.Image:
    y = np.linspace(0, 1, H)[:, None]
    px = (np.array([0, 30, 215]) * (1 - y) + np.array([0, 18, 140]) * y)[:, None, :].repeat(W, axis=1).astype(np.uint8)
    im = Image.fromarray(px, "RGB").convert("RGBA")
    d = ImageDraw.Draw(im)
    x0, y0, x1, y1 = BOARD[shot]
    d.rounded_rectangle((x0 + 10, y0 + 14, x1 + 10, y1 + 14), 46, fill=(0, 0, 0, 90))
    d.rounded_rectangle((x0, y0, x1, y1), 46, fill=INK, outline=CREAM, width=10)
    for gy in range(y0 + 50, y1 - 20, 52):
        for gx in range(x0 + 46, x1 - 20, 52):
            d.ellipse((gx - 2, gy - 2, gx + 2, gy + 2), fill=(255, 243, 217, 22))
    return im


@cache
def desk(footer: str) -> Image.Image:
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rectangle((0, DESK_Y, W, H), fill=CREAM)
    d.rectangle((0, DESK_Y, W, DESK_Y + 10), fill=INK)
    d.text((W / 2, DESK_Y + 58), footer, font=font("ExtraBold", 36), fill=INK, anchor="mm")
    return im


@cache
def bg_closeup(side: str) -> Image.Image:
    """Комиксный фон с лучами: у каждого персонажа свой оттенок."""
    yy, xx = np.mgrid[0:H, 0:W]
    ray = (np.floor(np.arctan2(yy - 1050, xx - W / 2) / (math.pi / 14)) % 2).astype(np.float32)
    dist = np.sqrt((xx - W / 2) ** 2 + (yy - 1050) ** 2) / 1300
    a, c = (
        (np.array([0, 36, 253]), np.array([0, 24, 190]))
        if side == "left"
        else (np.array([18, 22, 90]), np.array([10, 14, 62]))
    )
    px = (a * ray[..., None] + c * (1 - ray[..., None])) * (1 - 0.35 * np.clip(dist, 0, 1))[..., None]
    return Image.fromarray(px.astype(np.uint8), "RGB").convert("RGBA")


# --- субтитры: короткими кусками по 2–4 слова --------------------------------


def chunk(beat: Beat) -> None:
    groups, cur = [], []
    for item in beat.words:
        wd = item[0]
        if wd in "—–" and cur:  # тире остаётся с предыдущим куском
            cur.append(item)
            continue
        text = " ".join(w for w, _, _ in cur)
        if cur and (len(text + " " + wd) > 19 or len(cur) >= 3 or cur[-1][0][-1] in ".!?:,"):
            groups.append(cur)
            cur = []
        cur.append(item)
    groups.append(cur)
    beat.chunks = []  # одинокое слово приклеиваем к предыдущему куску, если тот не закончил фразу
    for g in groups:
        prev = beat.chunks[-1] if beat.chunks else None
        if prev and len(g) == 1 and prev[-1][0][-1] not in ".!?" and len(" ".join(w for w, _, _ in prev + g)) <= 25:
            prev.extend(g)
        elif g:
            beat.chunks.append(g)


def draw_sub(frame: Image.Image, beat: Beat, t: float, accent: str) -> None:
    if not beat.chunks or not (beat.start <= t < beat.start + beat.dur + 0.12):
        return
    grp = next((g for g in beat.chunks if t < g[-1][2]), beat.chunks[-1])
    size = round(78 * (0.9 + 0.1 * pop((t - grp[0][1]) / 0.12)))
    f = font("Black", size)
    words = [w for w, _, _ in grp]
    total = sum(f.getlength(w) for w in words) + f.getlength(" ") * (len(words) - 1)
    if total > W - 120:
        f = font("Black", round(size * (W - 120) / total))
        total = sum(f.getlength(w) for w in words) + f.getlength(" ") * (len(words) - 1)
    d = ImageDraw.Draw(frame)
    x, y = W / 2 - total / 2, SUB_Y[beat.shot]
    for wd, ws, we in grp:
        d.text(
            (x, y), wd, font=f, fill=accent if ws <= t < we else CREAM, anchor="lm", stroke_width=10, stroke_fill=INK
        )
        x += f.getlength(wd) + f.getlength(" ")


def draw_banner(frame: Image.Image, beat: Beat, age: float) -> None:
    if age < 0.1:
        return
    s = pop((age - 0.1) / 0.25)
    f = font("Black", round(112 * s))
    if f.getlength(beat.banner) > W - 200:
        f = font("Black", round(112 * s * (W - 200) / f.getlength(beat.banner)))
    wdt = f.getlength(beat.banner)
    layer = Image.new("RGBA", (round(wdt + 112 * s + 40), round(192 * s + 40)), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    d.rounded_rectangle((26, 30, layer.width - 14, layer.height - 10), 40, fill=(0, 0, 0, 120))
    d.rounded_rectangle(
        (20, 20, layer.width - 20, layer.height - 20), 40, fill=ORANGE if beat.stamp else CREAM, outline=INK, width=8
    )
    d.text((layer.width / 2, layer.height / 2 - 4), beat.banner, font=f, fill=INK, anchor="mm")
    layer = layer.rotate(-5 if beat.stamp else 2, expand=True, resample=Image.BICUBIC)
    put(frame, layer, W / 2, 250 + layer.height / 2)


# --- кадр --------------------------------------------------------------------


def render_frame(k: int, job: Job, actors: Actors) -> Image.Image:
    t = k / FPS
    idx = max((i for i, b in enumerate(job.beats) if b.start - GAP / 2 <= t), default=0)
    beat = job.beats[idx]
    age = max(t - (beat.start - GAP / 2), 0.0)
    speaking = beat.start <= t < beat.start + beat.dur
    e = float(job.env[min(k, len(job.env) - 1)]) if speaking else 0.0
    breathe = math.sin(t * 2.1) * 3
    side = actors.side(beat.who)
    glow = e if actors.cfg[beat.who].get("lamp") else 0.0

    if beat.shot == "closeup":
        frame = bg_closeup(side).copy()
        zoom = 1.0 + 0.07 * max(0.0, 1 - age / 0.2)  # наезд при смене плана
        put_actor(
            frame, actors, beat.who, beat.pose, 1560, False, W / 2, 2090 - 20 * e + breathe, zoom, glow, stroke=11
        )
        if beat.banner:
            draw_banner(frame, beat, 1.0 if idx == 0 else age)
    else:
        frame = bg_board(beat.shot, job.footer).copy()
        x0, y0, x1, y1 = BOARD[beat.shot]
        scene = max((s for s in job.scenes if s.at <= t), key=lambda s: s.at, default=None)
        if scene:
            owner = job.beats[scene.beat]
            ctx = Ctx(
                scene.end - scene.at,
                lambda word, o=owner, s=scene: next(
                    (ws - s.at for w, ws, _ in o.words if norm(w).startswith(norm(word)) and norm(word)), None
                ),
            )
            board = Board(x1 - x0, y1 - y0)
            draw(board, scene.kind, t - scene.at, scene.params, ctx)
            frame.alpha_composite(board.image(), (x0, y0))
        if beat.shot == "duo":
            other = next(w for w in actors.cfg if w != beat.who)
            put_actor(
                frame,
                actors,
                other,
                beat.other or actors.listen(other),
                DUO_H,
                True,
                DUO_X[actors.side(other)],
                DUO_BOTTOM + 14,
                0.95,
                0,
            )
            jump = 1.0 + 0.05 * max(0.0, 1 - age / 0.2)
            put_actor(
                frame,
                actors,
                beat.who,
                beat.pose,
                DUO_H,
                False,
                DUO_X[side],
                DUO_BOTTOM - 12 * e + breathe,
                jump + 0.02 * e,
                glow,
            )
        frame.alpha_composite(desk(job.footer))
    draw_sub(frame, beat, t, ACCENT[side])
    return frame


def render(job_path: Path, frames: list[int] | None = None) -> Path:
    job, raw = load_job(job_path)
    actors = Actors(job)
    n = len(job.env)
    if frames is not None:  # отдельные кадры — для проверки вёрстки без сборки видео
        for k in frames:
            render_frame(min(k, n - 1), job, actors).convert("RGB").save(
                job_path.parent / f"frame_{k:04d}.jpg", quality=88
            )
        return job_path.parent
    out = Path(raw["out"])
    silent = out.with_name("video_only.mp4")
    # Сначала только картинка, потом отдельный быстрый проход со звуком: если подать оба входа сразу,
    # ffmpeg копит несжатые кадры в памяти, пока ждёт звук, и на маленьком сервере это гигабайты.
    ff = subprocess.Popen(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
         "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p", "-threads", "2", str(silent)],
        stdin=subprocess.PIPE,
    )  # fmt: skip
    try:
        for k in range(n):
            ff.stdin.write(render_frame(k, job, actors).convert("RGB").tobytes())
            if k % 150 == 0:
                print(f"кадр {k}/{n}", flush=True)
        ff.stdin.close()
    except BaseException:
        ff.kill()  # иначе ffmpeg ждёт кадры, а мы ждём его: сборка зависла бы навсегда, скрыв причину
        ff.wait()
        raise
    code = ff.wait()
    if code != 0 or not silent.exists():
        raise RuntimeError(f"ffmpeg завершился с кодом {code}")
    mux = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(silent), "-i", raw["audio"], "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
         "-ar", "44100", "-shortest", "-movflags", "+faststart", str(out)],
        capture_output=True, check=False,
    )  # fmt: skip
    silent.unlink(missing_ok=True)
    if mux.returncode != 0 or not out.exists():
        raise RuntimeError(f"не удалось добавить звук: {mux.stderr.decode(errors='replace')[:300]}")
    return out


if __name__ == "__main__":
    picked = [int(x) for x in sys.argv[3].split(",")] if len(sys.argv) > 3 and sys.argv[2] == "--frames" else None
    print(render(Path(sys.argv[1]), picked))

from __future__ import annotations

import enum
from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, LargeBinary, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class TopicStatus(str, enum.Enum):
    NEW = "new"  # в бэклоге, ещё не брали
    USED = "used"  # по теме есть черновик или пост
    SKIPPED = "skipped"  # автор отклонил тему


class DraftStatus(str, enum.Enum):
    PENDING = "pending"  # ждёт решения автора
    APPROVED = "approved"  # одобрен, ждёт своего слота в расписании
    PUBLISHED = "published"
    POSTPONED = "postponed"  # отложен без даты
    REJECTED = "rejected"


class Topic(Base):
    __tablename__ = "topics"
    __table_args__ = (UniqueConstraint("rubric", "title", name="uq_topic_rubric_title"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rubric: Mapped[str] = mapped_column(String(32), index=True)
    title: Mapped[str] = mapped_column(String(300))
    notes: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default=TopicStatus.NEW.value, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Draft(Base):
    __tablename__ = "drafts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rubric: Mapped[str] = mapped_column(String(32), index=True)
    topic_id: Mapped[int | None] = mapped_column(ForeignKey("topics.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default=DraftStatus.PENDING.value, index=True)
    # post: {"kind": "post", "html": "..."}
    # sheet: {"kind": "sheet", "html": "<подпись>", "sheet": {...}} — картинка лежит в draft_images
    # quiz: {"kind": "quiz", "question": "...", "options": [...], "correct_index": 0, "explanation": "..."}
    payload: Mapped[dict] = mapped_column(JSON)
    # [{"level": "error"|"warn", "text": "..."}] — error блокирует публикацию
    issues: Mapped[list] = mapped_column(JSON, default=list)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    channel_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    @property
    def has_errors(self) -> bool:
        return any(i.get("level") == "error" for i in (self.issues or []))


class ItemStatus(str, enum.Enum):
    NEW = "new"  # собран, ещё не оценён
    RANKED = "ranked"  # оценён, автору не показывали
    OFFERED = "offered"  # был в дайджесте
    USED = "used"  # по нему создан черновик
    HIDDEN = "hidden"  # автор скрыл


class SourceItem(Base):
    """Материал из внешнего источника: кандидат в тему для рубрик «по источникам»."""

    __tablename__ = "source_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(64), index=True)  # hf_papers, hf_models, github, rss:<имя>
    rubric: Mapped[str] = mapped_column(String(32), index=True)
    url: Mapped[str] = mapped_column(String(600), unique=True)
    title: Mapped[str] = mapped_column(String(500))
    summary: Mapped[str] = mapped_column(Text, default="")
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    score_reason: Mapped[str] = mapped_column(String(400), default="")
    status: Mapped[str] = mapped_column(String(16), default=ItemStatus.NEW.value, index=True)
    topic_id: Mapped[int | None] = mapped_column(ForeignKey("topics.id"), nullable=True, index=True)


class ShortStatus(str, enum.Enum):
    SCRIPT = "script"  # сценарий написан, ждёт решения автора
    RENDERING = "rendering"  # озвучивается и собирается
    READY = "ready"  # ролик отправлен автору
    FAILED = "failed"  # сборка не удалась
    REJECTED = "rejected"


class Short(Base):
    """Шортс по вышедшему посту: сценарий и состояние сборки."""

    __tablename__ = "shorts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    draft_id: Mapped[int] = mapped_column(ForeignKey("drafts.id"), index=True)
    status: Mapped[str] = mapped_column(String(16), default=ShortStatus.SCRIPT.value, index=True)
    script: Mapped[dict] = mapped_column(JSON)
    issues: Mapped[list] = mapped_column(JSON, default=list)
    version: Mapped[int] = mapped_column(Integer, default=1)
    video_file_id: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DraftImage(Base):
    """Картинка черновика (шпаргалка). Хранится в базе, чтобы переживать пересборку контейнера."""

    __tablename__ = "draft_images"

    draft_id: Mapped[int] = mapped_column(ForeignKey("drafts.id"), primary_key=True)
    png: Mapped[bytes] = mapped_column(LargeBinary)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class PostStats(Base):
    """Последний известный счётчик просмотров опубликованного поста."""

    __tablename__ = "post_stats"

    draft_id: Mapped[int] = mapped_column(ForeignKey("drafts.id"), primary_key=True)
    views: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class KeyValue(Base):
    """Служебные значения, которые бот должен помнить между запусками (например, id поста-оглавления курса)."""

    __tablename__ = "kv"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

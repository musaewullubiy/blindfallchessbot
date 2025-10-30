from datetime import datetime
from sqlalchemy import BigInteger, Integer, String, Boolean, DateTime, Enum, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column
from .db import Base

MatchStatus = Enum("QUEUED", "PLAYING", "FINISHED", "ABORTED", name="match_status")

class User(Base):
    __tablename__ = "user"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    username: Mapped[str | None] = mapped_column(String(255))
    display_name: Mapped[str | None] = mapped_column(String(255))
    registered_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    is_banned: Mapped[bool] = mapped_column(Boolean, default=False)

class Match(Base):
    __tablename__ = "match"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    white_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id"))
    black_user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id"))
    status: Mapped[str] = mapped_column(MatchStatus, default="QUEUED")
    fen: Mapped[str] = mapped_column(String(128), default="startpos")
    turn_white: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    result: Mapped[str | None] = mapped_column(String(16))  # "1-0","0-1","1/2-1/2"

class Move(Base):
    __tablename__ = "move"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("match.id"))
    ply: Mapped[int] = mapped_column(Integer)
    san: Mapped[str] = mapped_column(String(32))
    uci: Mapped[str] = mapped_column(String(8))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

class Rating(Base):
    __tablename__ = "rating"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), unique=True, index=True)
    value: Mapped[int] = mapped_column(Integer, default=1500)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

class Stats(Base):
    __tablename__ = "stats"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), unique=True, index=True)
    games_played: Mapped[int] = mapped_column(Integer, default=0)
    wins: Mapped[int] = mapped_column(Integer, default=0)
    losses: Mapped[int] = mapped_column(Integer, default=0)
    draws: Mapped[int] = mapped_column(Integer, default=0)
    color_ok: Mapped[int] = mapped_column(Integer, default=0)
    color_total: Mapped[int] = mapped_column(Integer, default=0)
    find_ok: Mapped[int] = mapped_column(Integer, default=0)
    find_total: Mapped[int] = mapped_column(Integer, default=0)
    piece_ok: Mapped[int] = mapped_column(Integer, default=0)
    piece_total: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

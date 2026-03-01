"""
SQLite database for the newsletter/podcast builder.

Separate from the main voicebox database - stores feeds, articles,
generated episodes, and user settings.
"""

from sqlalchemy import create_engine, Column, String, DateTime, Text, Boolean, ForeignKey
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, Session
from datetime import datetime
from pathlib import Path
import uuid

Base = declarative_base()

DATA_DIR = Path(__file__).parent / "data"
_engine = None
_SessionLocal = None


class Feed(Base):
    """An RSS feed subscription."""
    __tablename__ = "feeds"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    url = Column(String, unique=True, nullable=False)
    title = Column(String)
    description = Column(Text)
    topic = Column(String, default="General")
    last_fetched = Column(DateTime)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class Article(Base):
    """A news article fetched from a feed."""
    __tablename__ = "articles"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    feed_id = Column(String, ForeignKey("feeds.id"), nullable=False)
    title = Column(String, nullable=False)
    url = Column(String, unique=True, nullable=False)
    published_at = Column(DateTime)
    content = Column(Text)   # raw text (from feed description/content)
    summary = Column(Text)   # AI-generated summary
    fetched_at = Column(DateTime, default=datetime.utcnow)


class Episode(Base):
    """A generated podcast episode."""
    __tablename__ = "episodes"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    title = Column(String, nullable=False)
    period_label = Column(String)   # "Daily", "Weekly", "Monthly"
    period_start = Column(DateTime)
    period_end = Column(DateTime)
    topics = Column(String)         # comma-separated topic filter
    script = Column(Text)
    audio_path = Column(String)
    generated_at = Column(DateTime, default=datetime.utcnow)


class Setting(Base):
    """Key-value store for user settings."""
    __tablename__ = "settings"

    key = Column(String, primary_key=True)
    value = Column(Text)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


def init_db(db_path: Path = None) -> None:
    """Initialize the database and create tables."""
    global _engine, _SessionLocal

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    resolved = db_path or DATA_DIR / "newsletter.db"

    _engine = create_engine(
        f"sqlite:///{resolved}",
        connect_args={"check_same_thread": False},
    )
    _SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=_engine)
    Base.metadata.create_all(bind=_engine)


def get_session() -> Session:
    """Return a new database session. Caller is responsible for closing."""
    if _SessionLocal is None:
        init_db()
    return _SessionLocal()


def get_setting(db: Session, key: str, default: str = "") -> str:
    row = db.query(Setting).filter(Setting.key == key).first()
    return row.value if row else default


def set_setting(db: Session, key: str, value: str) -> None:
    row = db.query(Setting).filter(Setting.key == key).first()
    if row:
        row.value = value
        row.updated_at = datetime.utcnow()
    else:
        row = Setting(key=key, value=str(value))
        db.add(row)
    db.commit()


def load_all_settings(db: Session) -> dict:
    """Load all settings into a plain dict."""
    rows = db.query(Setting).all()
    return {r.key: r.value for r in rows}


def save_settings_dict(db: Session, settings: dict) -> None:
    """Bulk-save a settings dict."""
    for key, value in settings.items():
        if value is not None:
            set_setting(db, key, str(value))

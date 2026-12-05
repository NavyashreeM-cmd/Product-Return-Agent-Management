import os
from pathlib import Path
from datetime import datetime, timezone
from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base

ROOT_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT_DIR / ".env"
load_dotenv(ENV_PATH)

DEFAULT_DB = f"sqlite:///{(ROOT_DIR / 'returns.db').as_posix()}"
_raw_url = os.getenv("DATABASE_URL", "").strip()
if not _raw_url or _raw_url == "sqlite:///./returns.db":
    DATABASE_URL = DEFAULT_DB
else:
    DATABASE_URL = _raw_url

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, connect_args=connect_args)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
Base = declarative_base()


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def init_db():
    from backend import models  # noqa: F401  (registers tables)
    Base.metadata.create_all(engine)

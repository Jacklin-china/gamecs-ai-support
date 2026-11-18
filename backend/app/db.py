from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from app.config import settings


class Base(DeclarativeBase):
    pass


config = settings()
engine_options = {"pool_pre_ping": True}
memory_sqlite = config.database_url in {"sqlite://", "sqlite:///:memory:"} or "mode=memory" in config.database_url
if not memory_sqlite:
    engine_options.update(
        pool_size=config.database_pool_size,
        max_overflow=config.database_max_overflow,
        pool_timeout=config.database_pool_timeout_seconds,
    )
if config.database_url.startswith("sqlite"):
    engine_options["connect_args"] = {"timeout": config.sqlite_busy_timeout_seconds}
engine = create_engine(config.database_url, **engine_options)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def get_db():
    with SessionLocal() as session:
        yield session

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.core.config import settings


def _create_engine(url: str):
    return create_engine(
        url,
        echo=False,
        hide_parameters=True,
        future=True,
    )


engine = _create_engine(settings.database_url)

SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
)

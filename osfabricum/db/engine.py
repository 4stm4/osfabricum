"""Synchronous SQLAlchemy engine factory.

CLI commands and Alembic migrations use a synchronous engine. Translate
async database URLs to the synchronous drivers installed by OSFabricum.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy import Engine

_SYNC_DRIVERS = {
    "sqlite+aiosqlite": "sqlite",
    "postgresql": "postgresql+psycopg2",
    "postgresql+asyncpg": "postgresql+psycopg2",
    "mysql+aiomysql": "mysql",
}


def _sync_url(url: str) -> str:
    """Convert an async driver URL to a sync-compatible URL."""
    driver, separator, address = url.partition("://")
    return f"{_SYNC_DRIVERS.get(driver, driver)}{separator}{address}" if separator else url


def make_sync_engine(database_url: str, **kwargs: object) -> Engine:
    """Create and return a synchronous SQLAlchemy engine."""
    return sa.create_engine(_sync_url(database_url), **kwargs)

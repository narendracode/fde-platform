"""Read-only async MySQL connection — the Propguru inventory mirror source.

This is the ONLY module in the codebase permitted to open a MySQL connection.
It connects as the `fde_reader` user (see mysql-readonly-user.sql), which has
GRANT SELECT only — it cannot write even if application code attempted to.
Nothing here should ever execute anything but SELECT. See
docs/propguru-inventory-evaluation-design.md §3.3 for the read-only design rationale.
"""

from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from fde_agent.config.settings import settings

mysql_engine = create_async_engine(
    settings.mysql_url,
    pool_pre_ping=True,
    pool_size=2,
    max_overflow=2,
)

MySQLSessionLocal = async_sessionmaker(
    mysql_engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def get_mysql_session() -> AsyncGenerator[AsyncSession, None]:
    async with MySQLSessionLocal() as session:
        yield session

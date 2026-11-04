import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine


async def test_database_is_writable(database_url):
    engine = create_async_engine(database_url)
    async with engine.begin() as conn:
        await conn.execute(sa.text("CREATE TABLE t (id BIGINT PRIMARY KEY)"))
        await conn.execute(sa.text("INSERT INTO t VALUES (395806681994493964)"))
        assert await conn.scalar(sa.text("SELECT id FROM t")) == 395806681994493964
    await engine.dispose()


async def test_each_test_gets_an_empty_database(database_url):
    engine = create_async_engine(database_url)
    async with engine.connect() as conn:
        tables = await conn.scalar(sa.text("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'"))
    await engine.dispose()
    assert tables == 0

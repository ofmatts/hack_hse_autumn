import os
from contextlib import asynccontextmanager
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from kontur.storage.postgres import PostgresStore
from tests.application.support import DOCS


@asynccontextmanager
async def temporary_database():
    url = os.environ["KONTUR_TEST_DATABASE_URL"]
    name = "kontur_test_" + uuid4().hex
    async with await psycopg.AsyncConnection.connect(url, autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            store = PostgresStore(make_conninfo(url, dbname=name))
            migration = DOCS.parent / "kontur/storage/migrations/001_init.sql"
            async with store.connection(autocommit=True) as db:
                await db.execute(migration.read_text(encoding="utf-8"))
            yield store
        finally:
            await admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))

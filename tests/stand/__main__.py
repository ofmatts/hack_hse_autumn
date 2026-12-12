import argparse
import asyncio
import os
import sys

from .app import stand
from .check import check


async def run(args):
    async with stand(postgres=args.postgres, delay=1 if args.serve else 0.1) as app:
        if args.serve:
            import uvicorn

            config = uvicorn.Config(app, host=args.host, port=args.port, access_log=False)
            await uvicorn.Server(config).serve()
        else:
            await check(app)


def main():
    parser = argparse.ArgumentParser(description="Стенд оркестратора на примере из docs")
    parser.add_argument("--serve", action="store_true", help="Запустить HTTP API на 127.0.0.1:8000")
    parser.add_argument("--port", type=int, default=8000, help="Порт HTTP в режиме --serve")
    parser.add_argument("--host", default="127.0.0.1", help="Адрес HTTP в режиме --serve")
    parser.add_argument("--postgres", action="store_true", help="Создать временную БД PostgreSQL")
    args = parser.parse_args()
    if args.postgres and not os.getenv("KONTUR_TEST_DATABASE_URL"):
        parser.error("Для --postgres задайте KONTUR_TEST_DATABASE_URL")
    if not args.serve and not __debug__:
        parser.error("Для проверки запустите Python без -O")
    print("Тестовый стенд |", "PostgreSQL" if args.postgres else "память", "| данные из docs")
    factory = asyncio.SelectorEventLoop if args.postgres and sys.platform == "win32" else None
    try:
        asyncio.run(run(args), loop_factory=factory)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

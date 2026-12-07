"""Web-only entry point for the private English Daily staging service.

This intentionally does not start aiogram polling. Deploy as a separate Amvera
service with its own persistent storage and DB_PATH.
"""
import asyncio
import logging

import uvicorn

import config
import database as db

logging.basicConfig(level=logging.INFO)


async def main() -> None:
    await db.init_db()
    server = uvicorn.Server(
        uvicorn.Config(
            "miniapp:app",
            host=config.WEBAPP_HOST,
            port=config.WEBAPP_PORT,
            log_level="info",
            access_log=True,
        )
    )
    await server.serve()


if __name__ == "__main__":
    asyncio.run(main())

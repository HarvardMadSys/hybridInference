"""Print the current first-run code inside the standalone backend for make up."""

import asyncio

from serving.config.app_config_store import connect
from serving.config.settings import DatabaseSettings
from serving.setup_state import SETUP_CODE_KEY, SETUP_MARKER_KEY, format_setup_code


async def main() -> None:
    """Read the pending code without generating one or replaying startup logs."""
    conn = await connect(DatabaseSettings())
    try:
        code = await conn.fetchval(
            """
            SELECT value FROM site_settings WHERE key = $1
            AND NOT EXISTS (SELECT 1 FROM site_settings WHERE key = $2)
            AND NOT EXISTS (SELECT 1 FROM users)
            """,
            SETUP_CODE_KEY,
            SETUP_MARKER_KEY,
        )
    finally:
        await conn.close()
    if code:
        print(f"Setup code: {format_setup_code(code)}")


if __name__ == "__main__":
    asyncio.run(main())

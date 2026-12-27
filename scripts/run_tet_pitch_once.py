"""Run the daily TET recommendation generation once, for manual verification."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.database import close_db, init_db  # noqa: E402
from app.services.daily_tet_pitch_service import run_daily_tet_pitch_generation  # noqa: E402


async def main() -> None:
    await init_db()
    try:
        result = await run_daily_tet_pitch_generation()
        print(result)
    finally:
        await close_db()


if __name__ == "__main__":
    asyncio.run(main())

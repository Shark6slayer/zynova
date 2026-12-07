"""Safe preflight & migration script: upgrade users.phone_number_1 to compound (phone_number, account_type) index.

Defaults to READ-ONLY preflight mode (--preflight). Pass --apply explicitly to execute index migration.
Checks for:
- Existing account_type == 'professional' records
- Missing or null account_type records
- Non-E.164 / unnormalized phone_number records
- Duplicate verified (phone_number, account_type) combinations
- Conflicting verified records after normalization

Never silently deletes, merges, or overwrites user accounts.

Usage:
    python -m scripts.migrate_phone_account_type_index --preflight
    python -m scripts.migrate_phone_account_type_index --apply
"""

import argparse
import asyncio
import json
import logging
from app.database.client import (
    connect_to_database,
    close_database_connection,
    db_manager,
    migrate_phone_account_type_index,
    preflight_phone_account_type_migration,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)


async def main(apply_migration: bool = False) -> None:
    await connect_to_database()
    try:
        if db_manager.db is None:
            raise RuntimeError("Database connection unavailable.")

        preflight = await preflight_phone_account_type_migration(db_manager.db)
        logger.info("READ-ONLY Preflight Report:\n%s", json.dumps(preflight, indent=2))

        if not apply_migration:
            logger.info("Preflight mode complete (read-only; no database changes performed).")
            return

        if not preflight["safe_to_migrate"]:
            raise RuntimeError(
                "Migration aborted by preflight check. Resolve reported conflicts/non-E.164 records manually first."
            )

        result = await migrate_phone_account_type_index(db_manager.db)
        logger.info("Migration completed successfully: %s", json.dumps(result, indent=2))
    finally:
        await close_database_connection()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Preflight and migrate users phone/account_type unique index.")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply index migration after preflight passes (default is read-only preflight).",
    )
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="Run read-only preflight checks only (default).",
    )
    args = parser.parse_args()
    asyncio.run(main(apply_migration=args.apply))

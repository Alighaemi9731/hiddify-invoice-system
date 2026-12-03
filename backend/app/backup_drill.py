"""Verify a backup by restoring it to a disposable database with known ledger totals."""
import argparse
import asyncio
import getpass
import json
import os
from decimal import Decimal
from pathlib import Path

from app.core.db import SessionLocal
from app.services import backup


async def _run() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--records", type=int, required=True)
    parser.add_argument("--amount-toman", type=Decimal, required=True)
    parser.add_argument("--paid", type=int, required=True)
    parser.add_argument("--encrypted", action="store_true")
    args = parser.parse_args()
    url = os.environ.get("RESTORE_DRILL_DATABASE_URL")
    if not url:
        parser.error("RESTORE_DRILL_DATABASE_URL must identify an empty invoice_restore_drill database.")
    passphrase = getpass.getpass("Backup passphrase: ") if args.encrypted else None
    result = await asyncio.to_thread(backup.restore_from_file, args.archive, passphrase=passphrase, drill_url=url)
    if (result["records"], Decimal(result["amount_toman"]), result["paid"]) != (
        args.records, args.amount_toman, args.paid,
    ):
        raise SystemExit("Restored ledger totals differ from the expected snapshot.")
    async with SessionLocal() as session:
        await backup.mark_backup_event(session, "last_backup_drill_at")
    print(json.dumps(result))


if __name__ == "__main__":
    asyncio.run(_run())

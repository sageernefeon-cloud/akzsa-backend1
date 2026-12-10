"""Finds phone numbers that more than one account uses.

  python scripts/fix_duplicate_phones.py            only lists them
  python scripts/fix_duplicate_phones.py --apply    the OLDEST account keeps the number; the others lose it
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv

load_dotenv()

from app.db import get_database


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="really clear the number on the newer accounts")
    args = parser.parse_args()
    db = get_database()
    cleared = 0
    with db.tx() as conn:
        groups = conn.all("SELECT phone, COUNT(*) AS n FROM users WHERE phone IS NOT NULL GROUP BY phone HAVING COUNT(*) > 1")
        if not groups:
            print("No phone number is used by more than one account.")
        for group in groups:
            users = conn.all("SELECT id, email, created_at FROM users WHERE phone = :p ORDER BY created_at, id", {"p": group["phone"]})
            print(f"{group['phone']} is used by {len(users)} accounts:")
            for number, user in enumerate(users):
                role = "keeps it" if number == 0 else "loses it" if args.apply else "would lose it"
                print(f"   {user['email']}  ({role})")
                if args.apply and number > 0:
                    conn.execute("UPDATE users SET phone = NULL, updated_at = :t WHERE id = :i", {"t": int(time.time()), "i": user["id"]})
                    cleared += 1
        if args.apply:
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_phone_unique ON users (phone) WHERE phone IS NOT NULL")
    if groups and not args.apply:
        print("\nNothing was changed. Run again with --apply to clear the duplicates.")
    if args.apply:
        print(f"Done. {cleared} account(s) lost a duplicate number and will be asked for a new one.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
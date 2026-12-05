#!/usr/bin/env python3
"""Zaxira faylidan (yoki replica bazadan) ma'lumotni tiklash.

Misollar:
    .venv/bin/python scripts/restore_db.py --file backups/db-2026-12-05_10-00-00.json.gz
        → faqat fayl tarkibini ko'rsatadi, hech narsa yozmaydi
    .venv/bin/python scripts/restore_db.py --file backups/db-....json.gz --yes
        → DATABASE_URL dagi bazani tozalab, fayldan tiklaydi
    .venv/bin/python scripts/restore_db.py --file ... --target "$REPLICA_DATABASE_URL" --yes

⚠️ --yes bo'lmasa hech narsa o'chirilmaydi va yozilmaydi.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from bot.services.db_backup import (  # noqa: E402
    bytes_to_snapshot,
    make_engine,
    restore_snapshot,
    snapshot_stats,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Zaxira faylidan bazani tiklash")
    parser.add_argument("--file", required=True, help="backups/db-....json.gz fayli")
    parser.add_argument("--target", default="", help="maqsad DATABASE_URL (default: .env dagi DATABASE_URL)")
    parser.add_argument("--yes", action="store_true", help="maqsad bazadagi ma'lumotni o'chirishga ruxsat")
    args = parser.parse_args()

    path = Path(args.file).expanduser()
    if not path.exists():
        print(f"❌ Fayl topilmadi: {path}")
        return 1

    snapshot = bytes_to_snapshot(path.read_bytes())
    stats = snapshot_stats(snapshot)
    print(f"📦 Fayl: {path.name} (yaratilgan: {snapshot.get('created_at', '?')})")
    for name, count in stats.items():
        print(f"   {name}: {count} qator")
    print(f"   Jami: {sum(stats.values())} qator")

    if not args.yes:
        print("\n⚠️ Hech narsa yozilmadi. Tiklash uchun --yes qo'shing.")
        return 0

    target_url = (args.target or os.getenv("DATABASE_URL") or "").strip()
    if not target_url:
        print("❌ Maqsad DATABASE_URL topilmadi")
        return 1

    target = make_engine(target_url)
    print("♻️ Maqsad baza tozalanib, fayldan tiklanmoqda...")
    counts = restore_snapshot(snapshot, target, truncate=True)
    print("✅ Tiklandi:")
    for name, count in counts.items():
        print(f"   {name}: {count} qator")
    print(f"   Jami: {sum(counts.values())} qator")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

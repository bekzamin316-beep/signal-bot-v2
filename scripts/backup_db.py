#!/usr/bin/env python3
"""Bazadan lokal zaxira (backup) olish va ixtiyoriy ravishda replica bazaga nusxalash.

Misollar:
    .venv/bin/python scripts/backup_db.py
    .venv/bin/python scripts/backup_db.py --keep 30
    .venv/bin/python scripts/backup_db.py --replica

Natija: backups/db-YYYY-MM-DD_HH-MM-SS.json.gz (gzip qilingan JSON, barcha jadvallar).
Tiklash: .venv/bin/python scripts/restore_db.py --file backups/<fayl> --yes
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from bot.services.db_backup import (  # noqa: E402
    create_snapshot,
    make_engine,
    restore_snapshot,
    snapshot_stats,
    snapshot_to_bytes,
)

DEFAULT_BACKUP_DIR = ROOT / "backups"


def _source_url() -> str:
    url = (os.getenv("DATABASE_URL") or "").strip()
    if not url:
        raise SystemExit("❌ DATABASE_URL topilmadi (.env yoki muhitda)")
    return url


def _cleanup_old(folder: Path, keep: int) -> list[Path]:
    if keep <= 0:
        return []
    files = sorted(folder.glob("db-*.json.gz"))
    removed = files[:-keep] if len(files) > keep else []
    for path in removed:
        path.unlink(missing_ok=True)
    return removed


def main() -> int:
    parser = argparse.ArgumentParser(description="Bazadan lokal zaxira (backup) olish")
    parser.add_argument("--keep", type=int, default=14, help="nechta oxirgi zaxira saqlanadi (default 14)")
    parser.add_argument("--replica", action="store_true", help="REPLICA_DATABASE_URL ga ham nusxalash")
    parser.add_argument("--out", type=str, default="", help="zaxira papkasi (default: project/backups)")
    args = parser.parse_args()

    folder = Path(args.out).expanduser() if args.out else DEFAULT_BACKUP_DIR
    folder.mkdir(parents=True, exist_ok=True)

    source = make_engine(_source_url())
    print("📥 Bazadan ma'lumot o'qilmoqda...")
    snapshot = create_snapshot(source)
    stats = snapshot_stats(snapshot)
    payload = snapshot_to_bytes(snapshot)

    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    path = folder / f"db-{stamp}.json.gz"
    path.write_bytes(payload)

    print(f"✅ Zaxira yozildi: {path} ({len(payload) / 1024:.1f} KB)")
    for name, count in stats.items():
        print(f"   {name}: {count} qator")
    print(f"   Jami: {sum(stats.values())} qator")

    for old in _cleanup_old(folder, args.keep):
        print(f"🗑 Eskirgan zaxira o'chirildi: {old.name}")

    if args.replica:
        replica_url = (os.getenv("REPLICA_DATABASE_URL") or "").strip()
        if not replica_url:
            print("⚠️ REPLICA_DATABASE_URL berilmagan — replica nusxa o'tkazib yuborildi")
        else:
            print("🔁 Replica bazaga ko'chirilmoqda (o'sha bazadagi eski ma'lumot tozalanadi)...")
            counts = restore_snapshot(snapshot, make_engine(replica_url), truncate=True)
            print(f"✅ Replica yangilandi: {sum(counts.values())} qator")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

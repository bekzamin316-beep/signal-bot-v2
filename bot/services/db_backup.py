"""PostgreSQL snapshot: zaxira (backup), tiklash (restore) va replica nusxa.

Neon kabi bepul baza muddati tugasa yoki baza o'chib qolsa, oxirgi zaxira
faylidan ma'lumotni tiklash uchun ishlatiladi.

Asosiy funksiyalar:
    create_snapshot(engine)              -> dict (barcha jadvallar)
    snapshot_to_bytes(snapshot)          -> gzip JSON (bytes)
    bytes_to_snapshot(payload)           -> dict
    restore_snapshot(snapshot, engine)   -> {jadval: qator soni}
    make_engine(url)                     -> SQLAlchemy Engine (psycopg2)
"""

from __future__ import annotations

import base64
import gzip
import json
import logging
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from uuid import UUID

from sqlalchemy import MetaData, create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.schema import CreateTable

logger = logging.getLogger(__name__)

SCHEMAS = ("public", "website")
SKIP_TABLES = {"alembic_version"}
SNAPSHOT_VERSION = 2


# ─────────────────────────────────────────────────────────────
# URL / engine
# ─────────────────────────────────────────────────────────────
def to_sync_url(raw: str) -> str:
    """postgres:// / asyncpg URL ni psycopg2 URL ga aylantiradi."""
    url = (raw or "").strip()
    if not url:
        raise ValueError("Bo'sh DATABASE_URL")

    if url.startswith("postgres://"):
        url = "postgresql+psycopg2://" + url[len("postgres://") :]
    elif url.startswith("postgresql+asyncpg://"):
        url = "postgresql+psycopg2://" + url[len("postgresql+asyncpg://") :]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg2://" + url[len("postgresql://") :]

    parsed = urlparse(url)
    query: list[tuple[str, str]] = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        low = key.lower()
        if low in {"channel_binding", "channelbinding"}:
            continue
        if low == "ssl":
            query.append(("sslmode", value or "require"))
            continue
        query.append((key, value))
    return urlunparse(parsed._replace(query=urlencode(query)))


def make_engine(raw_url: str) -> Engine:
    return create_engine(
        to_sync_url(raw_url),
        pool_pre_ping=True,
        connect_args={"connect_timeout": 20},
    )


# ─────────────────────────────────────────────────────────────
# Qiymatlarni JSON ga o'girish (turini yo'qotmasdan)
# ─────────────────────────────────────────────────────────────
def _encode(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return {"__t": "dt", "v": value.isoformat()}
    if isinstance(value, date):
        return {"__t": "d", "v": value.isoformat()}
    if isinstance(value, time):
        return {"__t": "time", "v": value.isoformat()}
    if isinstance(value, Decimal):
        return {"__t": "dec", "v": str(value)}
    if isinstance(value, UUID):
        return {"__t": "uuid", "v": str(value)}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__t": "bin", "v": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, (dict, list)):
        return {"__t": "json", "v": value}
    return {"__t": "str", "v": str(value)}


def _decode(value: Any) -> Any:
    if isinstance(value, dict) and "__t" in value:
        kind = value["__t"]
        if kind == "json":
            return json.dumps(value["v"], ensure_ascii=False)
        if kind == "bin":
            return base64.b64decode(value["v"])
        return value["v"]  # dt/d/time/dec/uuid/str -> matn, PostgreSQL o'zi cast qiladi
    if isinstance(value, list):
        return json.dumps(value, ensure_ascii=False)
    return value


# ─────────────────────────────────────────────────────────────
# Snapshot
# ─────────────────────────────────────────────────────────────
def _reflect(engine: Engine) -> dict[str, MetaData]:
    result: dict[str, MetaData] = {}
    with engine.connect() as conn:
        for schema in SCHEMAS:
            exists = conn.execute(
                text("SELECT 1 FROM information_schema.schemata WHERE schema_name = :s"),
                {"s": schema},
            ).scalar()
            if not exists:
                continue
            md = MetaData(schema=schema)
            md.reflect(bind=conn, schema=schema, views=False)
            result[schema] = md
    return result


def create_snapshot(engine: Engine) -> dict[str, Any]:
    """Bazadagi public/website sxemalarini to'liq dict ko'rinishida oladi."""
    metas = _reflect(engine)
    if not metas:
        raise RuntimeError("public/website sxemalari topilmadi")

    snapshot: dict[str, Any] = {
        "version": SNAPSHOT_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "schemas": {},
    }

    with engine.connect() as conn:
        for schema, md in metas.items():
            tables: dict[str, Any] = {}
            for table in md.sorted_tables:  # FK tartibida: ota-jadval avval
                if table.name in SKIP_TABLES:
                    continue
                columns = [col.name for col in table.columns]
                rows = [[_encode(v) for v in row] for row in conn.execute(table.select())]
                ddl = str(CreateTable(table, if_not_exists=True).compile(dialect=engine.dialect))
                tables[table.name] = {
                    "columns": columns,
                    "ddl": ddl.strip(),
                    "rows": rows,
                }
            snapshot["schemas"][schema] = {"tables": tables}
    return snapshot


def snapshot_stats(snapshot: dict[str, Any]) -> dict[str, int]:
    return {
        f"{schema}.{name}": len(tdata.get("rows") or [])
        for schema, sdata in (snapshot.get("schemas") or {}).items()
        for name, tdata in (sdata.get("tables") or {}).items()
    }


def snapshot_to_bytes(snapshot: dict[str, Any]) -> bytes:
    raw = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return gzip.compress(raw, compresslevel=9)


def bytes_to_snapshot(payload: bytes) -> dict[str, Any]:
    return json.loads(gzip.decompress(payload).decode("utf-8"))


# ─────────────────────────────────────────────────────────────
# Restore / replica
# ─────────────────────────────────────────────────────────────
def _reset_sequences(engine: Engine, schemas: tuple[str, ...]) -> None:
    if not schemas:
        return
    marks = ", ".join(f":s{i}" for i in range(len(schemas)))
    params = {f"s{i}": name for i, name in enumerate(schemas)}
    query = text(
        "SELECT table_schema, table_name, column_name FROM information_schema.columns "
        f"WHERE table_schema IN ({marks}) "
        "AND (is_identity = 'YES' OR column_default LIKE 'nextval%')"
    )
    with engine.begin() as conn:
        for schema, table, column in conn.execute(query, params).fetchall():
            try:
                conn.execute(
                    text(
                        f"SELECT setval(pg_get_serial_sequence('\"{schema}\".\"{table}\"', '{column}'), "
                        f"GREATEST(COALESCE((SELECT MAX(\"{column}\") FROM \"{schema}\".\"{table}\"), 0), 1))"
                    )
                )
            except Exception as exc:  # pragma: no cover - seq yo'q bo'lsa shunchaki log
                logger.warning("sequence reset skipped %s.%s.%s: %s", schema, table, column, exc)


def restore_snapshot(
    snapshot: dict[str, Any],
    target_engine: Engine,
    *,
    truncate: bool = True,
) -> dict[str, int]:
    """Snapshotni maqsad bazaga yozadi (jadvallar bo'lmasa yaratadi)."""
    schemas: dict[str, Any] = snapshot.get("schemas") or {}
    if not schemas:
        raise RuntimeError("Snapshot bo'sh — sxemalar topilmadi")

    counts: dict[str, int] = {}

    with target_engine.begin() as conn:
        for schema in schemas:
            conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))

        # 1) Jadvallarni yaratish (mavjud bo'lsa tegilmaydi)
        for sdata in schemas.values():
            for tdata in (sdata.get("tables") or {}).values():
                ddl = tdata.get("ddl")
                if ddl:
                    conn.execute(text(ddl))

        # 2) Eski ma'lumotni tozalash
        if truncate:
            for schema, sdata in schemas.items():
                names = [f'"{schema}"."{name}"' for name in (sdata.get("tables") or {})]
                if names:
                    conn.execute(text("TRUNCATE TABLE " + ", ".join(names) + " CASCADE"))

        # 3) Qatorlarni yozish
        for schema, sdata in schemas.items():
            for name, tdata in (sdata.get("tables") or {}).items():
                columns = tdata.get("columns") or []
                rows = tdata.get("rows") or []
                if not rows:
                    counts[f"{schema}.{name}"] = 0
                    continue
                quoted = ", ".join(f'"{col}"' for col in columns)
                placeholders = ", ".join(f":c{i}" for i in range(len(columns)))
                sql = f'INSERT INTO "{schema}"."{name}" ({quoted}) VALUES ({placeholders})'
                keys = [f"c{i}" for i in range(len(columns))]
                payload = [dict(zip(keys, (_decode(v) for v in row), strict=False)) for row in rows]
                conn.execute(text(sql), payload)
                counts[f"{schema}.{name}"] = len(rows)

    _reset_sequences(target_engine, tuple(schemas))
    return counts


def sync_replica(source_engine: Engine, replica_engine: Engine) -> dict[str, int]:
    """Manba bazani replica bazaga to'liq ko'chiradi (maqsad tozalanadi)."""
    snapshot = create_snapshot(source_engine)
    return restore_snapshot(snapshot, replica_engine, truncate=True)

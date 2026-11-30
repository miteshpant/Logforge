"""
Migrations stay safe to upgrade through (docs/releases.md): uniquely
numbered, and additive and idempotent, so the previous version keeps working
on an upgraded schema (rolling upgrades) and re-applying is harmless.

New migrations may create (IF NOT EXISTS) and add (IF NOT EXISTS) tables,
views, columns, indexes and projections, and change TTLs or settings. They
may not drop, rename, rewrite or delete. Four historical migrations predate
this rule and are listed with the reason; nothing may join that list
without a reviewed reason, and destructive files are refused at runtime
unless ALLOW_DESTRUCTIVE_MIGRATIONS=true (run_migrations.sh).
"""

import re
from pathlib import Path

MIGRATIONS = Path(__file__).resolve().parents[1] / "infra" / "docker" / "clickhouse" / "migrations"
NAME = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")

EXCEPTIONS = {
    "003_seed_mitre_rules.sql": "records itself in system_migrations (data, idempotent by name)",
    "011_repartition_logs_tables.sql": "repartitioned the log tables by rename; refused at runtime unless explicitly allowed",
    "014_logs_codecs.sql": "changed compression codecs only (MODIFY COLUMN ... CODEC); no data change",
    "026_entities.sql": "one-time backfill of entities from existing logs",
}

FORBIDDEN = [
    (re.compile(r"\bDROP\s+(TABLE|DATABASE|VIEW|DICTIONARY|COLUMN|INDEX|PROJECTION)\b"), "drops"),
    (re.compile(r"\bRENAME\b"), "renames"),
    (re.compile(r"\bTRUNCATE\b"), "truncates"),
    (re.compile(r"\bMODIFY\s+COLUMN\b"), "rewrites a column"),
    (re.compile(r"^INSERT\b|\bALTER\s+TABLE\s+\S+\s+(DELETE|UPDATE)\b|^DELETE\b"), "changes data"),
]


def statements(path: Path):
    text = re.sub(r"--[^\n]*", "", path.read_text())
    return [" ".join(s.split()).upper() for s in text.split(";") if s.strip()]


def violations(path: Path):
    out = []
    for stmt in statements(path):
        for pattern, what in FORBIDDEN:
            if pattern.search(stmt):
                out.append(f"{what}: {stmt[:80]}")
        if stmt.startswith("CREATE") and "IF NOT EXISTS" not in stmt and "OR REPLACE" not in stmt:
            out.append(f"CREATE without IF NOT EXISTS: {stmt[:80]}")
        if re.search(r"\bADD\s+(COLUMN|INDEX|PROJECTION)\b", stmt) and "IF NOT EXISTS" not in stmt:
            out.append(f"ADD without IF NOT EXISTS: {stmt[:80]}")
    return out


def test_migrations_are_uniquely_numbered_and_named():
    files = sorted(p.name for p in MIGRATIONS.glob("*.sql"))
    assert files, "no migrations found"
    bad = [f for f in files if not NAME.match(f)]
    assert bad == [], f"names must be NNN_lower_snake.sql: {bad}"
    numbers = [f[:3] for f in files]
    assert len(numbers) == len(set(numbers)), "two migrations share a number"


def test_migrations_are_additive_and_idempotent():
    problems = {p.name: v for p in sorted(MIGRATIONS.glob("*.sql"))
                if p.name not in EXCEPTIONS and (v := violations(p))}
    assert problems == {}, problems


def test_the_exceptions_still_exist_and_the_newest_migration_is_not_one():
    names = {p.name for p in MIGRATIONS.glob("*.sql")}
    assert set(EXCEPTIONS) <= names
    assert max(names) not in EXCEPTIONS


def test_the_checker_catches_what_it_should(tmp_path):
    f = tmp_path / "999_bad.sql"
    f.write_text("CREATE TABLE t (a UInt8) ENGINE = Memory;\n"
                 "ALTER TABLE t ADD COLUMN b UInt8; -- no IF NOT EXISTS\n"
                 "ALTER TABLE t DROP COLUMN a;\nRENAME TABLE t TO u;\nALTER TABLE u DELETE WHERE 1;")
    kinds = " ".join(violations(f))
    for expected in ("CREATE without IF NOT EXISTS", "ADD without IF NOT EXISTS", "drops", "renames", "changes data"):
        assert expected in kinds
    ok = tmp_path / "998_ok.sql"
    ok.write_text("CREATE TABLE IF NOT EXISTS t (a UInt8) ENGINE = Memory;\n"
                  "ALTER TABLE t ADD COLUMN IF NOT EXISTS b UInt8;\nALTER TABLE t MODIFY TTL toDate(now()) + 1;")
    assert violations(ok) == []

"""Every ClickHouse table with a service column is under data scopes (Phase 14).

A table holding per-service data that isn't in data_scope.SCOPED_TABLES is
read in full by a user whose role limits the services they see. This reads
the initial schema and the migrations, so a new table must be scoped (or listed, with why, in
UNSCOPED_TABLES) when it is added.
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))

from data_scope import SCOPED_TABLES, UNSCOPED_TABLES  # noqa: E402

CREATE = re.compile(r"CREATE TABLE (?:IF NOT EXISTS\s+)?(?:\w+\.)?(\w+)\s*\((.*?)\)\s*ENGINE", re.S | re.I)


def tables_with_a_service():
    found = {}
    schema = ROOT / "infra" / "docker" / "clickhouse"
    # init_simple.sql is the initial schema compose and the migrations image load; then the migrations.
    for path in [schema / "init_simple.sql", *sorted((schema / "migrations").glob("*.sql"))]:
        for name, body in CREATE.findall(path.read_text()):
            columns = {line.split()[0] for line in body.splitlines()
                       if line.strip() and not line.strip().startswith("--")}
            if columns & {"service", "service_name"}:
                found[name] = path.name
    return found


def test_every_table_with_a_service_is_scoped():
    found = tables_with_a_service()
    assert "logs_raw_mt" in found and "field_index_mt" in found  # the parser sees the tables
    missing = {name: migration for name, migration in found.items()
               if name not in SCOPED_TABLES and name not in UNSCOPED_TABLES}
    assert missing == {}, f"add these to data_scope.SCOPED_TABLES: {missing}"

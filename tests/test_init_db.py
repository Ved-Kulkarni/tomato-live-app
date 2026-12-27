from contextlib import contextmanager
from types import SimpleNamespace

from scripts import init_db


def test_init_schema_enables_postgis_before_creating_tables(monkeypatch):
    operations = []

    class Connection:
        def execute(self, statement):
            operations.append(str(statement))

    class Engine:
        dialect = SimpleNamespace(name="postgresql")

        @contextmanager
        def begin(self):
            yield Connection()

    monkeypatch.setattr(init_db, "engine", Engine())
    monkeypatch.setattr(
        init_db.Base.metadata,
        "create_all",
        lambda bind: operations.append("create_all"),
    )

    init_db.init_schema()

    assert "CREATE EXTENSION IF NOT EXISTS postgis" in operations[0]
    assert operations[1] == "create_all"
    assert "CREATE INDEX IF NOT EXISTS ix_riders_location_gist" in operations[2]

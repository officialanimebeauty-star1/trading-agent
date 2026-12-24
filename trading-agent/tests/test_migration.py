"""Execute the Alembic migrations against SQLite through a minimal shim.

Alembic is not installed in the offline sandbox, so this test runs every
migration's upgrade()/downgrade() in revision order against a real SQLite
connection with a tiny stand-in for alembic.op. It proves the migration DDL is
valid and matches the ORM metadata.
"""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path

from sqlalchemy import Index, MetaData, Table, create_engine, inspect

from olamyad_agent.db.base import Base

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations" / "versions"


class _FakeOp:
    def __init__(self, conn) -> None:
        self.conn = conn
        self.meta = MetaData()

    def create_table(self, name, *columns, **kwargs):
        table = Table(name, self.meta, *columns, **kwargs)
        table.create(self.conn)

    def create_index(self, name, table_name, columns, **kwargs):
        table = self.meta.tables[table_name]
        Index(name, *[table.c[c] for c in columns], **kwargs).create(self.conn)

    def drop_index(self, name, table_name=None, **kwargs):
        for table in self.meta.tables.values():
            for index in list(table.indexes):
                if index.name == name:
                    index.drop(self.conn)
                    table.indexes.discard(index)
                    return
        raise KeyError(name)

    def drop_table(self, name):
        self.meta.tables[name].drop(self.conn)


def _load_modules(conn):
    """Load all migration files ordered by their down_revision chain."""
    fake_op = _FakeOp(conn)
    fake_alembic = types.ModuleType("alembic")
    fake_alembic.op = fake_op  # type: ignore[attr-defined]
    sys.modules["alembic"] = fake_alembic
    sys.modules["alembic.op"] = fake_op  # type: ignore[assignment]

    loaded: dict[str, types.ModuleType] = {}
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*_*.py")):
        mod_name = f"test_mig_{path.stem}"
        spec = importlib.util.spec_from_file_location(mod_name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        spec.loader.exec_module(module)
        loaded[module.revision] = module

    ordered: list[types.ModuleType] = []
    pending = dict(loaded)
    parent = None
    while pending:
        next_mod = next((m for m in pending.values() if m.down_revision == parent), None)
        if next_mod is None:
            raise AssertionError(f"broken migration chain at {parent!r}: {sorted(pending)}")
        ordered.append(next_mod)
        parent = next_mod.revision
        pending.pop(parent)
    return ordered


class TestMigration(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite://", future=True)
        self._saved = {k: sys.modules.get("alembic") for k in ("alembic", "alembic.op")}
        self._module_names: list[str] = []

    def tearDown(self) -> None:
        self.engine.dispose()
        if self._saved["alembic"] is None:
            sys.modules.pop("alembic", None)
        else:
            sys.modules["alembic"] = self._saved["alembic"]
        sys.modules.pop("alembic.op", None)
        for name in self._module_names:
            sys.modules.pop(name, None)

    def _load_migrations(self, conn):
        modules = _load_modules(conn)
        self._module_names = [f"test_mig_{m.__file__.split('/')[-1][:-3]}" for m in modules]
        for name in list(sys.modules):
            if name.startswith("test_mig_"):
                self._module_names.append(name)
        return modules

    def test_upgrade_creates_exact_model_tables(self) -> None:
        with self.engine.begin() as conn:
            modules = self._load_migrations(conn)
            for module in modules:
                module.upgrade()
            tables = set(inspect(conn).get_table_names())
        self.assertEqual(tables, set(Base.metadata.tables.keys()))

    def test_upgrade_columns_match_models(self) -> None:
        with self.engine.begin() as conn:
            modules = self._load_migrations(conn)
            for module in modules:
                module.upgrade()
            insp = inspect(conn)
            for table_name, table in Base.metadata.tables.items():
                migrated_cols = {c["name"] for c in insp.get_columns(table_name)}
                model_cols = {c.name for c in table.columns}
                with self.subTest(table=table_name):
                    self.assertEqual(migrated_cols, model_cols)

    def test_downgrade_drops_all_tables(self) -> None:
        with self.engine.begin() as conn:
            modules = self._load_migrations(conn)
            for module in modules:
                module.upgrade()
            for module in reversed(modules):
                module.downgrade()
            tables = inspect(conn).get_table_names()
        self.assertEqual(tables, [])

    def test_migration_chain_revisions(self) -> None:
        with self.engine.begin() as conn:
            modules = self._load_migrations(conn)
        revisions = [m.revision for m in modules]
        self.assertEqual(len(revisions), len(set(revisions)))
        self.assertIsNone(modules[0].down_revision)
        for prev, cur in zip(modules, modules[1:]):
            self.assertEqual(cur.down_revision, prev.revision)


if __name__ == "__main__":
    unittest.main()

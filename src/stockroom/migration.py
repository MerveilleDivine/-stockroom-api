from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory


def configuration():
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    return config


def upgrade(engine, revision: str = "head"):
    config = configuration()
    with engine.begin() as conn:
        if conn.dialect.name == "sqlite":
            # Python sqlite legacy transaction mode does not begin on DDL.
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        # A sleeping host restarts the migration command on each wake-up.
        # Avoid executing the migration environment if the database is already
        # at the exact current revision. Explicit revision requests still go
        # through Alembic; unknown or divergent revisions fail there as before.
        if revision == "head":
            expected = ScriptDirectory.from_config(config).get_current_head()
            if MigrationContext.configure(conn).get_current_heads() == (expected,):
                return
        config.attributes["connection"] = conn
        command.upgrade(config, revision)


def require_current_schema(engine):
    expected = ScriptDirectory.from_config(configuration()).get_current_head()
    with engine.connect() as conn:
        actual = MigrationContext.configure(conn).get_current_revision()
    if actual != expected:
        raise RuntimeError("Database schema is not current; run python -m stockroom migrate first.")

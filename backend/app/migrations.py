from pathlib import Path

from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from alembic import command

from .db import Base, ensure_sqlite_indexes

ALEMBIC_HEAD = "0003_replay_owner_token"


def run_migrations(engine: Engine) -> None:
    """Create/stamp fresh schemas quickly; upgrade legacy schemas with Alembic."""
    import app.models  # noqa: F401

    with engine.connect() as connection:
        tables = set(inspect(connection).get_table_names())
        if "alembic_version" in tables:
            rows = connection.exec_driver_sql("SELECT version_num FROM alembic_version")
            versions = set(rows.scalars())
            if versions == {ALEMBIC_HEAD}:
                return
        elif not tables:
            Base.metadata.create_all(engine)
            ensure_sqlite_indexes(engine)
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "CREATE TABLE alembic_version "
                        "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
                    )
                )
                conn.execute(
                    text("INSERT INTO alembic_version (version_num) VALUES (:version)"),
                    {"version": ALEMBIC_HEAD},
                )
            return

    backend_dir = Path(__file__).resolve().parents[1]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("prepend_sys_path", str(backend_dir))
    with engine.connect() as connection:
        cfg.attributes["connection"] = connection
        command.upgrade(cfg, "head")

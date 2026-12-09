"""Engine/session lifecycle. SQLite adaptations are confined to this module."""

from collections.abc import Iterator
from contextlib import contextmanager
from threading import Lock

from sqlalchemy import create_engine, event, inspect, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateTable

from .campaigns import db_models as campaign_models  # noqa: F401
from .db_models import Base, DatabaseState
from .factory import db_models as factory_models  # noqa: F401
from .smartedit import db_models as smartedit_models  # noqa: F401
from .social import db_models as social_models  # noqa: F401


class Database:
    def __init__(self, url: str):
        options = {"pool_pre_ping": True}
        from sqlalchemy.engine import make_url

        parsed = make_url(url)
        self.memory = parsed.get_backend_name() == "sqlite" and parsed.database in (
            None,
            "",
            ":memory:",
        )
        if parsed.get_backend_name() == "sqlite":
            options["connect_args"] = {"check_same_thread": False, "timeout": 30}
            if self.memory:
                options["poolclass"] = StaticPool
        self.engine = create_engine(url, **options)
        self.sessions = sessionmaker(self.engine, expire_on_commit=False)
        # A shared in-memory SQLite connection cannot host concurrent transactions.
        # File databases serialize via the database row lock below, across processes.
        self._memory_lock = Lock()
        if self.engine.dialect.name == "sqlite":

            @event.listens_for(self.engine, "connect")
            def configure_sqlite(connection, record):
                connection.isolation_level = None
                cursor = connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()

            @event.listens_for(self.engine, "begin")
            def begin_sqlite(connection):
                connection.exec_driver_sql("BEGIN")

    def initialize(self):
        Base.metadata.create_all(self.engine)
        # Additive migration for databases created before unlimited creator usage
        # was supported. This ALTER is supported by SQLite and PostgreSQL.
        if "unlimited_usage" not in {
            column["name"] for column in inspect(self.engine).get_columns("users")
        }:
            with self.engine.begin() as connection:
                connection.exec_driver_sql(
                    "ALTER TABLE users ADD COLUMN unlimited_usage BOOLEAN NOT NULL DEFAULT FALSE"
                )
        upload_columns = {column["name"] for column in inspect(self.engine).get_columns("uploads")}
        with self.engine.begin() as connection:
            if "stored_name" not in upload_columns:
                connection.exec_driver_sql("ALTER TABLE uploads ADD COLUMN stored_name VARCHAR(80)")
            if "content_type" not in upload_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE uploads ADD COLUMN content_type VARCHAR(128)"
                )
        # Additive columns for real transcription and the processing worker.
        additions = {
            "jobs": [
                ("lease_owner", "VARCHAR(40)"),
                ("lease_until", "BIGINT"),
                ("stage_progress", "FLOAT"),
            ],
            "transcripts": [("source_digest", "VARCHAR(64)")],
            "renders": [
                ("framing", "VARCHAR(10)"),
                ("captions", "JSON"),
                ("disclosure", "JSON"),
                ("edit_id", "VARCHAR(40)"),
                ("edit_version", "INTEGER"),
            ],
            "clip_fingerprints": [("source_ranges", "JSON")],
            "edits": [
                ("draft_mode", "VARCHAR(10)"),
                ("shot_seconds", "FLOAT"),
                ("split_screen", "BOOLEAN"),
                ("faces", "JSON"),
                ("render_status", "VARCHAR(20)"),
                ("render_quality", "VARCHAR(10)"),
                ("render_version", "INTEGER"),
                ("render_error", "TEXT"),
                ("render_seconds", "FLOAT"),
                ("render_id", "VARCHAR(40)"),
                ("preview_name", "VARCHAR(80)"),
                ("preview_version", "INTEGER"),
                ("broll", "BOOLEAN"),
                ("moments", "JSON"),
                ("preview_created_at", "BIGINT"),
                ("preview_key", "VARCHAR(64)"),
                ("final_key", "VARCHAR(64)"),
                ("render_cached", "BOOLEAN"),
                ("render_cost_usd", "FLOAT"),
                ("render_checks", "JSON"),
                ("variant_id", "VARCHAR(40)"),
                ("subtitle_style", "VARCHAR(40)"),
                ("hook_text", "TEXT"),
            ],
            "users": [
                ("google_sub", "VARCHAR(255)"),
                ("avatar_url", "TEXT"),
                ("ai_limit_monthly", "INTEGER"),
            ],
            "auth_tokens": [("session_id", "VARCHAR(40)")],
            "variants": [
                ("qa_status", "VARCHAR(20)"),
                ("qa_reasons", "JSON"),
                ("qa_fixes", "INTEGER"),
                ("review_status", "VARCHAR(20)"),
            ],
            "moments": [("review_status", "VARCHAR(20)")],
            "factory_preferences": [("daily_ai_cap_usd", "FLOAT"), ("daily_gpu_cap_usd", "FLOAT")],
            "campaigns": [
                ("budget_remaining_usd", "FLOAT"),
                ("budget_alert_below_usd", "FLOAT"),
                ("budget_updated_at", "BIGINT"),
                # Smart Edit: what the brief allows (allowed unless the brief bans it).
                ("allow_broll", "BOOLEAN NOT NULL DEFAULT TRUE"),
                ("allow_stock", "BOOLEAN NOT NULL DEFAULT TRUE"),
                ("allow_ai_images", "BOOLEAN NOT NULL DEFAULT TRUE"),
                ("allow_edits", "BOOLEAN NOT NULL DEFAULT TRUE"),
                ("allow_music", "BOOLEAN NOT NULL DEFAULT TRUE"),
                ("smart_edit", "BOOLEAN NOT NULL DEFAULT FALSE"),
            ],
            "publish_batches": [("scheduled_at", "BIGINT")],
            "publish_jobs": [("scheduled_at", "BIGINT")],
            "story_projects": [
                ("lease_owner", "VARCHAR(40)"),
                ("lease_until", "BIGINT"),
                ("attempts", "INTEGER"),
                ("progress", "FLOAT"),
            ],
        }
        self.allow_several_social_accounts()
        for table, columns in additions.items():
            existing = {column["name"] for column in inspect(self.engine).get_columns(table)}
            with self.engine.begin() as connection:
                for name, ddl in columns:
                    if name not in existing:
                        connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
        with self.engine.begin() as connection:
            # Indexes create_all only adds to new tables (IF NOT EXISTS: SQLite and PostgreSQL).
            connection.exec_driver_sql(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_users_google_sub ON users (google_sub)"
            )
            connection.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_auth_tokens_session_id ON auth_tokens (session_id)"
            )
        try:
            with self.sessions.begin() as session:
                session.add(DatabaseState(id=1, revision=0, demoSeeded=False))
        except IntegrityError:
            # Another startup (or an earlier run) already created the lock/seed marker.
            with self.sessions() as session:
                if session.get(DatabaseState, 1) is None:
                    raise

    def allow_several_social_accounts(self):
        """Replace the old one-account-per-platform rule with one row per platform identity.

        SQLite can't drop a constraint, so the table is rebuilt with the documented
        create-copy-drop-rename procedure, foreign keys off, in one transaction.
        """
        from .social.db_models import SocialAccount

        inspector = inspect(self.engine)
        names = {c["name"] for c in inspector.get_unique_constraints("social_accounts")}
        columns = {c["name"] for c in inspector.get_columns("social_accounts")}
        if "uq_social_user_platform" not in names and "label" in columns:
            return
        if self.engine.dialect.name != "sqlite":
            with self.engine.begin() as connection:
                if "uq_social_user_platform" in names:
                    connection.exec_driver_sql(
                        "ALTER TABLE social_accounts DROP CONSTRAINT uq_social_user_platform"
                    )
                    connection.exec_driver_sql(
                        "ALTER TABLE social_accounts ADD CONSTRAINT "
                        "uq_social_user_platform_identity UNIQUE (user_id, platform, platform_user_id)"
                    )
                if "label" not in columns:
                    connection.exec_driver_sql(
                        "ALTER TABLE social_accounts ADD COLUMN label VARCHAR(80)"
                    )
            return
        table = SocialAccount.__table__
        copied = ", ".join(c.name for c in table.columns if c.name in columns)
        with self.engine.connect() as connection:
            # PRAGMA foreign_keys is ignored inside a transaction, so set it on the raw
            # (autocommit) DBAPI connection before SQLAlchemy begins one.
            raw = connection.connection.driver_connection
            raw.execute("PRAGMA foreign_keys=OFF")
            try:
                with connection.begin():
                    connection.exec_driver_sql("DROP TABLE IF EXISTS social_accounts_new")
                    ddl = str(CreateTable(table).compile(dialect=self.engine.dialect))
                    connection.exec_driver_sql(
                        ddl.replace(
                            "CREATE TABLE social_accounts ", "CREATE TABLE social_accounts_new ", 1
                        )
                    )
                    connection.exec_driver_sql(
                        f"INSERT INTO social_accounts_new ({copied}) SELECT {copied} FROM social_accounts"
                    )
                    connection.exec_driver_sql("DROP TABLE social_accounts")
                    connection.exec_driver_sql(
                        "ALTER TABLE social_accounts_new RENAME TO social_accounts"
                    )
                    for index in table.indexes:
                        index.create(connection, checkfirst=True)
            finally:
                raw.execute("PRAGMA foreign_keys=ON")

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        from contextlib import nullcontext

        with (
            self._memory_lock if self.memory else nullcontext(),
            self.sessions.begin() as session,
        ):
            # Every API call may advance demo jobs. Serialize those transitions
            # with a portable transactional UPDATE, not a process-local lock.
            # PostgreSQL acquires a row lock; SQLite acquires its write lock.
            result = session.execute(
                update(DatabaseState)
                .where(DatabaseState.id == 1)
                .values(revision=DatabaseState.revision + 1)
            )
            if result.rowcount != 1:
                raise RuntimeError("Database has not been initialized")
            yield session

    def dispose(self):
        self.engine.dispose()

"""Checks every process (API and workers) runs before serving or processing anything."""

from sqlalchemy import select

from .config import ConfigError
from .db_models import UserRecord
from .store import DEMO_EMAILS


def check_startup(database, settings) -> None:
    """Refuse to run production against a database that holds the demo accounts.

    Settings already rejects unsafe production configuration (demo seeding, a missing
    signing key); this covers data created earlier, e.g. a copied development database.
    """
    if settings.app_env != "production":
        return
    with database.sessions() as session:
        found = sorted(
            session.scalars(select(UserRecord.email).where(UserRecord.email.in_(DEMO_EMAILS)))
        )
    if found:
        raise ConfigError(
            "This production database contains demo accounts with a published password ("
            + ", ".join(found)
            + "). Delete them before starting."
        )

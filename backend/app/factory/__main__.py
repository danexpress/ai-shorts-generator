"""`python -m app.factory [--once | --digest]`: watched-folder intake, transcription, moment
mining, the render pool, automatic QA and schedule tracking in one process. Run it
overnight; review what it made in the morning. `--digest` prints today's to-do list
(manual posts due, posts to submit, budgets running low) and exits."""

import argparse
import logging
import signal
import time

from sqlalchemy import select

from ..campaigns.db_models import CampaignRecord
from ..config import Settings
from ..database import Database
from ..db_models import UserRecord
from ..jobs.worker import ProcessingWorker
from ..social.accounts import AccountService
from ..social.adapters import publishers
from ..social.config import SocialSettings
from ..social.http import ProviderHTTP
from ..startup import check_startup
from .intake import Intake
from .learning import refresh_all
from .metrics import MetricsService
from .qa import QARunner
from .render import RenderPool
from .schedule import ScheduleService

logger = logging.getLogger("app.factory")
SCAN_EVERY = 60  # seconds between watched-folder scans


def run_once(intake, processing, renders, qa, schedule=None, metrics=None) -> bool:
    """One pass over every stage; True when anything happened."""
    stats = intake.scan()
    busy = bool(stats["imported"] or stats["started"])
    while processing.run_once():  # transcribe, then mine, every waiting source
        busy = True
    intake.start_waiting()
    rendered = renders.run()
    checked = qa.run()
    rendered += renders.run()  # variants QA sent back for one automatic re-render
    checked += qa.run()
    synced = schedule.sync() if schedule else 0  # API posts that went live or failed
    pulled = metrics.pull() if metrics else 0  # views of live posts, every 6 h each
    if pulled:
        refresh_all(metrics.database, metrics.now())
    if any(stats.values()) or rendered or checked or synced or pulled:
        logger.info(
            "Factory pass: %s, %d variant(s) rendered, %d checked, %d post(s) updated, "
            "%d metric(s) pulled",
            stats,
            rendered,
            checked,
            synced,
            pulled,
        )
    return busy or bool(rendered or checked)


def print_digests(database, settings) -> None:
    schedule = ScheduleService(database, settings, None, None)
    with database.transaction() as db:
        users = list(
            db.scalars(
                select(UserRecord.id).where(
                    UserRecord.id.in_(select(CampaignRecord.user_id)), UserRecord.active.is_(True)
                )
            )
        )
    for user_id in users:
        print(schedule.digest(user_id)["text"], end="\n\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="run one pass and exit")
    parser.add_argument("--digest", action="store_true", help="print today's digest and exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    settings = Settings()
    database = Database(settings.database_url)
    database.initialize()
    check_startup(database, settings)
    if args.digest:
        try:
            print_digests(database, settings)
        finally:
            database.dispose()
        return
    if settings.processing_mode == "demo":
        raise SystemExit("Clip Factory needs PROCESSING_MODE=local (real transcription).")
    intake, processing = Intake(database, settings), ProcessingWorker(database, settings)
    renders, qa = RenderPool(database, settings), QARunner(database, settings)
    schedule = ScheduleService(database, settings, None, None)
    social = SocialSettings()
    http = ProviderHTTP()
    accounts = AccountService(database, social, time.time, publishers(social, http))
    metrics = MetricsService(database, accounts)
    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        while running:
            busy = run_once(intake, processing, renders, qa, schedule, metrics)
            if args.once:
                break
            for _ in range(1 if busy else SCAN_EVERY):
                if not running:
                    break
                time.sleep(1)
    finally:
        http.close()
        database.dispose()


if __name__ == "__main__":
    main()

"""`python -m app.factory [--until HH:MM | --once | --digest]`: watched-folder intake,
transcription, moment mining, the render pool, automatic QA, schedule tracking and view
pulls in one process. `make factory` runs it overnight until 07:00 (machine time), then
prints the morning summary: what is ready for review, spend against the caps, alerts and
today's to-do list. `--digest` prints the summary and to-do list and exits."""

import argparse
import logging
import os
import signal
import time
from datetime import datetime, timedelta

from sqlalchemy import select

from ..campaigns.db_models import CampaignRecord
from ..config import Settings
from ..database import Database
from ..db_models import UserRecord
from ..jobs.worker import ProcessingWorker
from ..ops import init_alerts, report_exception
from ..social.accounts import AccountService
from ..social.adapters import publishers
from ..social.config import SocialSettings
from ..social.http import ProviderHTTP
from ..startup import check_startup
from ..store import oid
from .dashboard import morning_summary
from .db_models import FactoryRunRecord
from .guard import record_event
from .intake import Intake
from .learning import refresh_all
from .metrics import MetricsService
from .qa import QARunner
from .render import RenderPool
from .schedule import ScheduleService

logger = logging.getLogger("app.factory")
SCAN_EVERY = 60  # seconds between watched-folder scans


def run_once(intake, processing, renders, qa, schedule=None, metrics=None, edits=None) -> bool:
    """One pass over every stage; True when anything happened."""
    stats = intake.scan()
    busy = bool(stats["imported"] or stats["started"])
    while processing.run_once():  # transcribe, then mine, every waiting source
        busy = True
    intake.start_waiting()
    edited = edits.run() if edits else 0  # Smart Edit variants: draft before rendering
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
    return busy or bool(rendered or checked or edited)


def stop_time(until: str | None, now: datetime) -> datetime | None:
    """The next time the clock reads HH:MM (today or tomorrow), or None to run forever."""
    if not until:
        return None
    try:
        hour, minute = (int(x) for x in until.split(":"))
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    except ValueError as exc:
        raise SystemExit(f"--until expects HH:MM, got {until!r}") from exc
    return target if target > now else target + timedelta(days=1)


def run_loop(
    database,
    parts,
    stop_ms=None,
    clock=time.time,
    sleep=time.sleep,
    once=False,
    running=lambda: True,
):
    """Pass after pass until the stop time (or a signal): each pass is recorded as the
    dashboard's heartbeat; a crash is reported and the next pass still runs."""
    now = int(clock() * 1000)
    run_id = oid("run")
    with database.transaction() as db:
        db.add(FactoryRunRecord(id=run_id, started_at=now, passes=0, stop_at=stop_ms))
    try:
        first = True
        while running() and (first or stop_ms is None or clock() * 1000 < stop_ms):
            first = False
            busy = False
            error = None
            try:
                busy = run_once(*parts)
            except Exception as exc:  # noqa: BLE001 - the overnight run must keep going
                report_exception(exc, component="factory")
                error = f"{type(exc).__name__}: {exc}"[:500]
                with database.transaction() as db:
                    record_event(
                        db, None, "crash", "Factory pass crashed: " + error, int(clock() * 1000)
                    )
            with database.transaction() as db:
                run = db.get(FactoryRunRecord, run_id)
                run.passes, run.last_pass_at = run.passes + 1, int(clock() * 1000)
                if error:
                    run.last_error = error
            if once or (stop_ms is not None and clock() * 1000 >= stop_ms):
                break
            for _ in range(1 if busy else SCAN_EVERY):
                if not running() or (stop_ms is not None and clock() * 1000 >= stop_ms):
                    break
                sleep(1)
    finally:
        with database.transaction() as db:
            db.get(FactoryRunRecord, run_id).stopped_at = int(clock() * 1000)
    return run_id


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
        print(morning_summary(database, settings, user_id))
        print(schedule.digest(user_id)["text"], end="\n\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="run one pass and exit")
    parser.add_argument(
        "--until",
        default=os.environ.get("FACTORY_STOP_AT", ""),
        help="stop at this time (HH:MM, machine time) and print the morning summary",
    )
    parser.add_argument("--digest", action="store_true", help="print today's digest and exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    settings = Settings()
    database = Database(settings.database_url)
    database.initialize()
    check_startup(database, settings)
    init_alerts(settings, "factory")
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
    from ..smartedit.service import SmartEditRunner

    edits = SmartEditRunner(database, settings)
    schedule = ScheduleService(database, settings, None, None)
    social = SocialSettings()
    http = ProviderHTTP()
    accounts = AccountService(database, social, time.time, publishers(social, http))
    metrics = MetricsService(database, accounts)
    running = [True]

    def stop(*_):
        running[0] = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    until = stop_time(args.until, datetime.now().astimezone()) if not args.once else None
    if until:
        logger.info("Clip Factory running until %s", until.strftime("%a %H:%M"))
    try:
        run_loop(
            database,
            (intake, processing, renders, qa, schedule, metrics, edits),
            int(until.timestamp() * 1000) if until else None,
            once=args.once,
            running=lambda: running[0],
        )
        if until or args.once:
            print_digests(database, settings)  # the morning summary
    finally:
        http.close()
        database.dispose()


if __name__ == "__main__":
    main()

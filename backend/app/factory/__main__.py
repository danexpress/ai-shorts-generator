"""`python -m app.factory [--once]`: watched-folder intake, transcription, moment mining,
the render pool and automatic QA in one process. Run it overnight; review what it made in the morning."""

import argparse
import logging
import signal
import time

from ..config import Settings
from ..database import Database
from ..jobs.worker import ProcessingWorker
from ..startup import check_startup
from .intake import Intake
from .qa import QARunner
from .render import RenderPool

logger = logging.getLogger("app.factory")
SCAN_EVERY = 60  # seconds between watched-folder scans


def run_once(intake, processing, renders, qa) -> bool:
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
    if any(stats.values()) or rendered or checked:
        logger.info(
            "Factory pass: %s, %d variant(s) rendered, %d checked", stats, rendered, checked
        )
    return busy or bool(rendered or checked)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="run one pass and exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    settings = Settings()
    if settings.processing_mode == "demo":
        raise SystemExit("Clip Factory needs PROCESSING_MODE=local (real transcription).")
    database = Database(settings.database_url)
    database.initialize()
    check_startup(database, settings)
    intake, processing = Intake(database, settings), ProcessingWorker(database, settings)
    renders, qa = RenderPool(database, settings), QARunner(database, settings)
    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        while running:
            busy = run_once(intake, processing, renders, qa)
            if args.once:
                break
            for _ in range(1 if busy else SCAN_EVERY):
                if not running:
                    break
                time.sleep(1)
    finally:
        database.dispose()


if __name__ == "__main__":
    main()

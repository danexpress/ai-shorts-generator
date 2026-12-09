import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import select
from starlette.exceptions import HTTPException

from .campaigns.service import CampaignService
from .config import Settings
from .database import Database
from .db_models import DatabaseState, UserRecord
from .errors import ApiError, error_response
from .factory.dashboard import OpsService
from .factory.learning import LearningService
from .factory.metrics import MetricsService
from .factory.review import ReviewService
from .factory.schedule import ScheduleService
from .factory.service import FactoryService
from .google_auth import GoogleOIDC
from .media_probe import probe_source
from .models import ErrorResponse
from .ops import init_alerts
from .retention import start_retention
from .routers import (
    analysis,
    auth,
    campaigns,
    captions,
    factory,
    media,
    projects,
    renders,
    smartedit,
    social,
    story,
    transcripts,
    uploads,
    usage,
)
from .smartedit.service import SmartEditService
from .social.accounts import AccountService
from .social.adapters import publishers
from .social.autopost import AutopostService
from .social.config import SocialSettings
from .social.copy import CopyService, SocialCopyGenerator, StructuredCopyModel
from .social.http import ProviderHTTP
from .social.publishing import PublishingService
from .social.security import RedactOAuthQueries
from .startup import check_startup
from .store import Store
from .story.service import StoryService

logger = logging.getLogger(__name__)


def create_app(
    database: Database | None = None,
    settings: Settings | None = None,
    clock: Callable[[], float] = time.time,
    social_settings: SocialSettings | None = None,
    social_adapters: dict | None = None,
    social_copy_model=None,
    google=None,
    story_model=None,
) -> FastAPI:
    settings = settings or Settings()
    init_alerts(settings, "api")  # Sentry, only when SENTRY_DSN is set
    owns_database = database is None
    database = database or Database(settings.database_url)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        retention = None
        try:
            database.initialize()
            check_startup(database, settings)
            with database.transaction() as session:
                marker = session.get(DatabaseState, 1)
                if settings.seed_demo_data and not marker.demoSeeded:
                    if session.scalar(select(UserRecord.id).limit(1)) is None:
                        Store(session, settings, clock).seed()
                    marker.demoSeeded = True
            retention = start_retention(database, settings, clock)
            yield
        finally:
            if retention:
                retention.cancel()
                with suppress(asyncio.CancelledError):
                    await retention
            app.state.social_http.close()
            app.state.google.close()
            if owns_database:
                database.dispose()

    app = FastAPI(
        title="AI Shorts Generator",
        lifespan=lifespan,
        version="0.1.0",
        description=(
            "SQLAlchemy-backed backend with persistent data. Media is transcribed by the "
            "processing worker (or simulated with PROCESSING_MODE=demo). "
            "Sign in with email and password at /v1/auth/google, then use a bearer token. "
            "The historical route name does not imply Google OAuth."
        ),
        responses={
            422: {"model": ErrorResponse, "description": "Invalid request fields."},
            "default": {"model": ErrorResponse, "description": "Stable API error envelope."},
        },
    )
    social_settings = social_settings or SocialSettings()
    app.state.social_http = ProviderHTTP()
    app.state.social_accounts = AccountService(
        database,
        social_settings,
        clock,
        social_adapters
        if social_adapters is not None
        else publishers(social_settings, app.state.social_http),
    )
    app.state.social_copy = CopyService(
        database,
        social_settings,
        clock,
        SocialCopyGenerator(social_copy_model or StructuredCopyModel(social_settings)),
    )
    app.state.social_publishing = PublishingService(
        database, settings, app.state.social_accounts, clock
    )
    app.state.campaigns = CampaignService(database, settings, clock)
    app.state.factory = FactoryService(database, settings, clock)
    app.state.review = ReviewService(database, settings, clock)
    app.state.schedule = ScheduleService(
        database, settings, app.state.social_publishing, app.state.campaigns, clock
    )
    app.state.learning = LearningService(database, clock)
    app.state.ops = OpsService(database, settings, clock)
    app.state.smartedit = SmartEditService(database, settings, clock)
    app.state.metrics = MetricsService(database, app.state.social_accounts, clock)
    app.state.social_autopost = AutopostService(
        database, app.state.social_publishing, app.state.social_copy, clock
    )
    app.state.story = StoryService(
        database, settings, clock, (lambda: story_model) if story_model else None
    )
    app.add_middleware(RedactOAuthQueries)
    app.state.database = database
    app.state.google = google or GoogleOIDC(settings, clock=clock)
    app.state.settings = settings
    app.state.clock = clock
    app.state.probe_video = probe_source  # tests replace this with a stub
    app.state.fail_next = set()  # Internal simulator test hook, not persisted user data.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-CSRF-Token"],
        expose_headers=["Accept-Ranges", "Content-Range", "Content-Length"],
    )

    @app.exception_handler(ApiError)
    async def api_error(request: Request, exc: ApiError):
        return error_response(exc)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        # Do not echo input: validation errors can contain submitted passwords.
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "INVALID_INPUT",
                    "message": "Some request fields are missing or invalid.",
                }
            },
        )

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": "NOT_FOUND" if exc.status_code == 404 else "INVALID_INPUT",
                    "message": "Route not found."
                    if exc.status_code == 404
                    else "Request not supported.",
                }
            },
        )

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception):
        logger.exception("Unhandled backend error")
        return JSONResponse(
            status_code=500,
            content={
                "error": {"code": "SERVER_ERROR", "message": "Something went wrong. Try again."}
            },
        )

    for router in (
        auth.router,
        uploads.router,
        media.router,
        renders.router,
        projects.router,
        transcripts.router,
        analysis.router,
        captions.router,
        usage.router,
        social.router,
        campaigns.router,
        factory.router,
        smartedit.router,
        story.router,
    ):
        app.include_router(router)
    return app


app = create_app()

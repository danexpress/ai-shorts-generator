"""Error alerts: Sentry when SENTRY_DSN is set, the log otherwise.

Alerts carry ids and codes only (no emails, captions, transcripts, tokens or request
bodies): `send_default_pii` is off and request bodies are never attached.
"""

import logging

logger = logging.getLogger("app.alerts")
_enabled = False


def init_alerts(settings, component: str) -> bool:
    """Start Sentry for this process when configured; returns whether it is on."""
    global _enabled
    if not settings.sentry_dsn:
        return False
    import sentry_sdk

    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.app_env,
        send_default_pii=False,
        max_request_body_size="never",
        traces_sample_rate=0,
    )
    sentry_sdk.set_tag("component", component)
    _enabled = True
    return True


def enabled() -> bool:
    return _enabled


def alert(message: str, level: str = "error", **tags) -> None:
    """One alert. Keep `message` constant per kind of problem (Sentry groups by it) and
    put the ids in `tags`."""
    logger.log(logging.ERROR if level == "error" else logging.WARNING, "%s %s", message, tags)
    if not _enabled:
        return
    import sentry_sdk

    with sentry_sdk.new_scope() as scope:
        for key, value in tags.items():
            scope.set_tag(key, str(value)[:200])
        sentry_sdk.capture_message(message, level=level)


def report_exception(exc: BaseException, **tags) -> None:
    logger.error("Unhandled error %s", tags, exc_info=exc)
    if not _enabled:
        return
    import sentry_sdk

    with sentry_sdk.new_scope() as scope:
        for key, value in tags.items():
            scope.set_tag(key, str(value)[:200])
        sentry_sdk.capture_exception(exc)

"""Error reporting to Sentry. The entry point turns it on when `SENTRY_DSN` is set."""

import logging

import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.openai import OpenAIIntegration
from sentry_sdk.scrubber import DEFAULT_DENYLIST, EventScrubber

from rsc.config import BotSettings

log = logging.getLogger("rsc.sentry")

# Local variable names that hold API keys in this bot (the RSC, OpenAI and
# ballchasing keys). Sentry's default denylist misses them, and stack frame
# locals are sent with every event.
SENTRY_DENYLIST = [*DEFAULT_DENYLIST, "key", "openai_key", "auth_key"]


def init_sentry(settings: BotSettings) -> bool:
    """Report errors to Sentry when SENTRY_DSN is set. Only the production host sets it. Returns whether it is on."""
    if not settings.sentry_dsn:
        log.debug("SENTRY_DSN is not set. Sentry is disabled.")
        return False
    # Errors only. There is no tracing: nothing in a Discord bot maps to a request,
    # so traces would cost quota and show little.
    #
    # send_default_pii and data_collection stay unset, so the SDK collects no PII.
    # send_default_pii is deprecated, and passing a data_collection dict opts into
    # collecting most categories.
    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.sentry_environment,
        release=settings.sentry_release,
        integrations=[
            # Error-level records become events. That covers command errors (the
            # command tree logs each one with its traceback), task loop failures and
            # anything the bot logs as an error. Info and above ride along as
            # breadcrumbs, so debug output (full LLM payloads) never leaves the host.
            LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        ],
        # It reports every failed OpenAI call as unhandled, even when the llm
        # module catches it and answers the user.
        disabled_integrations=[OpenAIIntegration()],
        event_scrubber=EventScrubber(denylist=SENTRY_DENYLIST, recursive=True),
    )
    log.info("Sentry error reporting is enabled.")
    return True

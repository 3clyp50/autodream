from helpers.api import Request, Response
from usr.plugins.autodream.api import stats


class Dream(stats.Stats):
    """Start a dream now for one memory scope, then report like the statistics endpoint."""

    async def process(self, input: dict, request: Request) -> dict | Response:
        scope = self.scope(input)
        status = await super().process(input, request)
        if status["memorize_enabled"] and status["pending_sessions"]:
            stats.auto_dream.schedule_auto_dream(
                context_id="", memory_subdir=status["memory_scope"], force=True, **scope
            )
            status["running"] = True
        return status

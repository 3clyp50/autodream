from helpers.api import ApiHandler, Request, Response
from helpers.projects import validate_project_name
from usr.plugins.autodream.helpers import auto_dream


class Stats(ApiHandler):
    def scope(self, input: dict) -> dict[str, str]:
        scope = {}
        for key in ("project_name", "agent_profile"):
            value = input.get(key, "")
            if not isinstance(value, str) or "\\" in value or "\x00" in value:
                raise ValueError("Invalid statistics scope")
            scope[key] = validate_project_name(value) if value else ""
        return scope

    async def process(self, input: dict, request: Request) -> dict | Response:
        scope = self.scope(input)
        memory_subdir = auto_dream.resolve_memory_subdir(**scope)
        state = auto_dream.load_auto_dream_state(memory_subdir)
        fresh = {*state.get("last_created_files", []), *state.get("last_updated_files", [])}
        memories = auto_dream.load_existing_memory_files(memory_subdir)
        return {
            "memory_scope": memory_subdir,
            "running": memory_subdir in auto_dream._RUNNING_SUBDIRS,
            "stats": auto_dream.load_dream_stats(memory_subdir),
            "last_dream_at": state.get("last_dream_at"),
            "last_attempt_at": state.get("last_attempt_at") or state.get("last_dream_at"),
            "last_summary": state.get("last_summary", ""),
            "pending_sessions": auto_dream.count_pending_sessions(memory_subdir, state),
            "memorize_enabled": bool(
                auto_dream.get_memory_plugin_config(**scope).get("memory_memorize_enabled", True)
            ),
            "memory_file_count": len(memories),
            "memories": [
                {"file": item.file_name, "title": item.title, "fresh": item.file_name in fresh}
                for item in memories
            ],
        }

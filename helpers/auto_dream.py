from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent import AgentContext, AgentContextType
from helpers import files, plugins, tokens
from helpers.defer import DeferredTask, THREAD_BACKGROUND
from helpers.dirty_json import DirtyJson
from helpers.file_transfers import write_stream_atomic
from helpers.print_style import PrintStyle
from helpers import yaml as yaml_helper
from initialize import initialize_agent
from langchain_core.documents import Document


PLUGIN_NAME = "autodream"
MEMORY_PLUGIN_NAME = "_memory"

AUTO_DREAM_DIR = "autodream"
AUTO_DREAM_MEMORIES_DIR = "memories"
AUTO_DREAM_INDEX_FILE = "MEMORY.md"
AUTO_DREAM_STATE_FILE = "state.json"
AUTO_DREAM_LOG_FILE = ".dream-log.md"
AUTO_DREAM_VECTOR_STATE_FILE = "vector_state.json"

# Fallbacks for settings a saved config omits; kept equal to default_config.yaml.
DEFAULT_SETTINGS: dict[str, Any] = {
    "min_hours": 24.0,
    "min_sessions": 3,
    "line_limit": 120,
    "consolidate_every_n_dreams": 2,
    "review_memories_per_dream": 30,
}

MAX_DREAM_BATCHES = 3
MAX_RECENT_SESSIONS = 8
MAX_SESSION_CHARS = 4000
MAX_EXISTING_MEMORY_FILES = 24
MAX_EXISTING_MEMORY_INPUT_CHARS = 60000
MAX_RECENT_VECTOR_MEMORIES = 16
MAX_RECENT_VECTOR_MEMORY_CHARS = 700
MAX_RELATED_VECTOR_MEMORIES = 12
MAX_RELATED_VECTOR_MEMORY_CHARS = 700
MAX_VECTOR_QUERY_COUNT = 8
MAX_VECTOR_QUERY_CHARS = 220
MAX_ORPHAN_CANDIDATES = 4
MAX_INDEX_PROMPT_CHARS = 6000
AUTO_DREAM_LOG_MAX_ENTRIES = 40
RELATED_VECTOR_THRESHOLD = 0.58
RELATED_VECTOR_PER_QUERY = 4
MIN_ORPHAN_OVERLAP = 0.5
VECTOR_STATE_SCHEMA = 2
MAX_SECTION_CHARS = 1000
MAX_REVIEW_INPUT_CHARS = 40000
RAW_ARCHIVE_FILE = "memories.jsonl"
# The timeline _memory records and folds on its own; dreams read it and never remove from it.
EPISODES_AREA = "episodes"
# Review order: solutions pile up fastest, then fragments, then main.
REVIEW_AREAS = ("solutions", "fragments", "main")
REVIEW_REASONS = ("duplicate", "stale", "throwaway")

_RUNNING_SUBDIRS: set[str] = set()
_RUNNING_LOCK = threading.Lock()
_TASKS: dict[str, DeferredTask] = {}


@dataclass
class DreamMemoryFile:
    file_name: str
    title: str
    description: str
    updated_at: datetime | None
    content: str
    metadata: dict[str, Any] = field(default_factory=dict)
    checksum: str = ""


@dataclass
class DreamSession:
    context_id: str
    project_name: str | None
    agent_profile: str
    created_at: datetime
    last_message_at: datetime
    first_prompt: str
    transcript: str


def schedule_auto_dream(
    context_id: str,
    project_name: str | None,
    agent_profile: str,
    memory_subdir: str,
    force: bool = False,
) -> bool:
    with _RUNNING_LOCK:
        if memory_subdir in _RUNNING_SUBDIRS:
            return False
        _RUNNING_SUBDIRS.add(memory_subdir)

    task = DeferredTask(thread_name=THREAD_BACKGROUND)
    task.start_task(
        _run_auto_dream,
        context_id=context_id,
        project_name=project_name,
        agent_profile=agent_profile,
        memory_subdir=memory_subdir,
        force=force,
    )
    _TASKS[memory_subdir] = task
    return True


async def _run_auto_dream(
    context_id: str,
    project_name: str | None,
    agent_profile: str,
    memory_subdir: str,
    force: bool = False,
) -> None:
    background_context: AgentContext | None = None
    run_stats: dict[str, Any] | None = None
    started = time.monotonic()
    try:
        config = get_autodream_config(project_name, agent_profile)
        memory_config = get_memory_plugin_config(project_name, agent_profile)
        if not memory_config.get("memory_memorize_enabled", True):
            return

        state = load_auto_dream_state(memory_subdir)
        # A dream asked for by the user skips the waits, but still needs a chat to learn from.
        if not force and hours_until_due(state, get_setting(config, "min_hours")) > 0:
            return
        recent_sessions = await asyncio.to_thread(
            load_recent_sessions, memory_subdir, sessions_since(state)
        )
        if len(recent_sessions) < max(1, 0 if force else get_setting(config, "min_sessions")):
            return

        # The attempt, successful or not, restarts the wait between dreams.
        run_started_at = datetime.now(timezone.utc)
        state["last_attempt_at"] = run_started_at.isoformat()
        save_auto_dream_state(memory_subdir, state)

        # A dream covers the newest activity only; older pending items are passed over.
        skipped_sessions = max(0, len(recent_sessions) - MAX_DREAM_BATCHES * MAX_RECENT_SESSIONS)
        recent_sessions = recent_sessions[skipped_sessions:]
        if skipped_sessions:
            PrintStyle.hint(
                f"AutoDream skipped {skipped_sessions} older sessions for '{memory_subdir}'."
            )
        line_limit = get_setting(config, "line_limit") or DEFAULT_SETTINGS["line_limit"]
        # 0 means AutoDream never removes raw memories, neither superseded nor reviewed ones.
        review_limit = get_setting(config, "review_memories_per_dream")

        started = time.monotonic()
        run_stats = {
            "started_at": datetime.now(timezone.utc).isoformat(),
            "status": "failed",
            "model_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "sessions": len(recent_sessions),
            "removed_memories": 0,
        }
        background_context = AgentContext(
            config=initialize_agent(
                {"agent_profile": agent_profile} if agent_profile else None
            ),
            name="AutoDream",
            type=AgentContextType.BACKGROUND,
        )
        if project_name:
            from helpers import projects

            projects.activate_project(
                background_context.id,
                project_name,
                mark_dirty=False,
            )

        agent = background_context.agent0

        async def call_dream_model(system: str, message: str, **kwargs):
            run_stats["model_calls"] += 1
            run_stats["input_tokens"] += tokens.approximate_tokens(system) + tokens.approximate_tokens(message)
            response = await agent.call_utility_model(system=system, message=message, **kwargs)
            run_stats["output_tokens"] += tokens.approximate_tokens(response or "")
            return response

        episode_digests = await load_episode_digests(memory_subdir, sessions_since(state))
        recent_vector_memories = (
            await load_recent_vector_memories(
                memory_subdir=memory_subdir,
                last_dream_at=parse_iso_datetime(state.get("last_dream_at")),
            )
        )[-MAX_DREAM_BATCHES * MAX_RECENT_VECTOR_MEMORIES :]
        memory_scope = describe_memory_scope(memory_subdir)
        orphan_candidates = find_orphan_candidates(memory_subdir)
        results = []
        related_vector_count = 0
        batch_count = max(
            (len(recent_sessions) + MAX_RECENT_SESSIONS - 1) // MAX_RECENT_SESSIONS,
            (len(recent_vector_memories) + MAX_RECENT_VECTOR_MEMORIES - 1)
            // MAX_RECENT_VECTOR_MEMORIES,
        )
        for batch in range(batch_count):
            session_batch = recent_sessions[
                batch * MAX_RECENT_SESSIONS : (batch + 1) * MAX_RECENT_SESSIONS
            ]
            vector_batch = recent_vector_memories[
                batch * MAX_RECENT_VECTOR_MEMORIES : (batch + 1) * MAX_RECENT_VECTOR_MEMORIES
            ]
            # Summarize long transcripts safely using the standard utility prompts
            system_sum = agent.read_prompt("fw.topic_summary.sys.md")
            for session in session_batch:
                # Episodes already tell a long chat turn by turn, once they reach its last message.
                covered_through, digest = episode_digests.get(session.context_id, (None, ""))
                if (
                    len(session.transcript) > MAX_SESSION_CHARS
                    and covered_through
                    and covered_through >= session.last_message_at.replace(microsecond=0)
                ):
                    session.transcript = digest
                if len(session.transcript) > MAX_SESSION_CHARS:
                    msg_sum = agent.read_prompt("fw.topic_summary.msg.md", content=session.transcript)
                    summary = await call_dream_model(system=system_sum, message=msg_sum)
                    if summary:
                        session.transcript = summary.strip()

            # Generate targeted semantic queries for related vector memories
            queries: list[str] = []
            system_query = agent.read_prompt("memory.memories_query.sys.md")
            for session in session_batch[:MAX_VECTOR_QUERY_COUNT]:
                msg_query = agent.read_prompt(
                    "memory.memories_query.msg.md",
                    history=session.transcript,
                    message=session.first_prompt
                )
                q = await call_dream_model(system=system_query, message=msg_query)
                q = (q or "").strip()
                if q and q != "-":
                    queries.append(q)

            existing_files, existing_memories = prepare_memory_input(memory_subdir)
            current_index = truncate_for_prompt(
                read_memory_index(memory_subdir),
                MAX_INDEX_PROMPT_CHARS,
            )
            related_vector_memories = await load_related_vector_memories(
                memory_subdir=memory_subdir,
                queries=queries,
                existing_memory_ids={
                    str(item.get("id", "")).strip()
                    for item in vector_batch
                    if str(item.get("id", "")).strip()
                },
            )

            system = agent.read_prompt("autodream.sys.md")
            message = agent.read_prompt(
                "autodream.msg.md",
                line_limit=line_limit,
                memory_scope=json.dumps(memory_scope, ensure_ascii=False, indent=2),
                current_index=current_index or "_No existing index_",
                existing_memories=existing_memories,
                recent_sessions=json.dumps(
                    [
                        {
                            "context_id": session.context_id,
                            "project_name": session.project_name,
                            "agent_profile": session.agent_profile,
                            "created_at": serialize_datetime(session.created_at),
                            "last_message_at": serialize_datetime(session.last_message_at),
                            "first_prompt": session.first_prompt,
                            "transcript": session.transcript,
                        }
                        for session in session_batch
                    ],
                    ensure_ascii=False,
                    indent=2,
                ),
                recent_vector_memories=json.dumps(
                    vector_batch,
                    ensure_ascii=False,
                    indent=2,
                ),
                related_vector_memories=json.dumps(
                    related_vector_memories,
                    ensure_ascii=False,
                    indent=2,
                ),
                orphan_candidates=json.dumps(
                    orphan_candidates,
                    ensure_ascii=False,
                    indent=2,
                ),
            )

            response = await call_dream_model(
                system=system,
                message=message,
                background=True,
            )
            plan = DirtyJson.parse_string((response or "").strip())
            if not isinstance(plan, dict):
                raise ValueError("AutoDream model response was not a JSON object.")

            result = await apply_auto_dream_plan(
                memory_subdir=memory_subdir,
                plan=plan,
                existing_files=existing_files,
                source_context_ids={session.context_id for session in session_batch},
                source_memory_ids={
                    str(item.get("id", ""))
                    for item in [*vector_batch, *related_vector_memories]
                    if item.get("id")
                },
                line_limit=line_limit,
                run_metadata={
                    "memory_scope": memory_scope,
                    "orphan_candidates": orphan_candidates,
                    "recent_session_count": len(session_batch),
                    "recent_vector_count": len(vector_batch),
                    "related_vector_count": len(related_vector_memories),
                    "phase": "learn"
                },
            )

            results.append(result)
            related_vector_count += len(related_vector_memories)
            # Keep finished sessions finished if a later batch fails.
            if session_batch:
                state["sessions_through"] = serialize_datetime(session_batch[-1].last_message_at)
                save_auto_dream_state(memory_subdir, state)
            # Index each batch as it lands so a later failure cannot leave files unrecallable.
            vector_sync = await sync_autodream_vector_memory(memory_subdir)
            if review_limit:
                # The new file now carries what these raw memories said; solutions keep their steps.
                retirable = {
                    str(item["id"])
                    for item in [*vector_batch, *related_vector_memories]
                    if item.get("area") != "solutions"
                }
                run_stats["removed_memories"] += len(await remove_raw_memories(memory_subdir, {
                    memory_id: {"reason": "superseded", "covered_by": change["path"]}
                    for change in plan["changes"] if change["action"] == "upsert"
                    for memory_id in change.get("source_memory_ids", []) if memory_id in retirable
                }, max_chars=MAX_RECENT_VECTOR_MEMORY_CHARS))

        result = {
            "summary": " | ".join(item["summary"] for item in results),
            "changed": any(item["changed"] for item in results),
            "memory_file_count": results[-1]["memory_file_count"],
            **{
                key: [name for item in results for name in item[key]]
                for key in ("created_files", "updated_files", "deleted_files")
            },
        }

        # Phase 2: Consolidate / Clean
        # Run periodically to prune redundancies and explicitly merge overlapping memories
        dreams_since_consolidation = int(state.get("dreams_since_consolidation", 0)) + 1
        consolidate_every = get_setting(config, "consolidate_every_n_dreams")

        consolidate_result = None
        if consolidate_every > 0 and dreams_since_consolidation >= consolidate_every:
            dreams_since_consolidation = 0
            existing_files_for_consolidation, consolidation_input = prepare_memory_input(memory_subdir)
            
            if len(existing_files_for_consolidation) > 1:
                try:
                    system_consolidate = agent.read_prompt("autodream.consolidate.sys.md")
                    message_consolidate = agent.read_prompt(
                        "autodream.consolidate.msg.md",
                        existing_memories=consolidation_input,
                        memory_scope=json.dumps(memory_scope, ensure_ascii=False, indent=2)
                    )

                    response_consolidate = await call_dream_model(
                        system=system_consolidate,
                        message=message_consolidate,
                        background=True,
                    )
                    plan_consolidate = DirtyJson.parse_string((response_consolidate or "").strip())
                    consolidate_result = await apply_auto_dream_plan(
                        memory_subdir=memory_subdir,
                        plan=plan_consolidate,
                        existing_files=existing_files_for_consolidation,
                        line_limit=line_limit,
                        allow_unmerged_delete=True,
                        run_metadata={
                            "memory_scope": memory_scope,
                            "phase": "consolidation"
                        },
                    )
                except Exception as e:
                    raise ValueError(f"AutoDream consolidation failed: {e}") from e

        vector_sync = await sync_autodream_vector_memory(memory_subdir)

        final_summary = result["summary"]
        changed = result["changed"]
        if consolidate_result and consolidate_result["changed"]:
            final_summary += f" | Consolidation: {consolidate_result['summary']}"
            changed = True

        if review_limit:
            # Old raw memories are reviewed a few per dream. A bad review never fails the dream.
            try:
                review_summary, reviewed_away = await review_raw_memories(
                    memory_subdir, state, review_limit, memory_scope, agent, call_dream_model
                )
                run_stats["removed_memories"] += reviewed_away
            except Exception as exc:
                PrintStyle.error(f"AutoDream memory review skipped for '{memory_subdir}': {exc}")
                review_summary = "Memory review skipped: its plan was not valid."
            final_summary += f" | {review_summary}"
            changed = changed or bool(run_stats["removed_memories"])

        save_auto_dream_state(
            memory_subdir,
            {
                **state,
                "schema_version": 2,
                "last_dream_at": run_started_at.isoformat(),
                "last_status": "updated" if changed else "noop",
                "last_summary": final_summary,
                "last_session_count": len(recent_sessions),
                "last_recent_vector_count": len(recent_vector_memories),
                "last_related_vector_count": related_vector_count,
                "memory_file_count": consolidate_result["memory_file_count"] if consolidate_result else result["memory_file_count"],
                "last_created_files": result["created_files"] + (consolidate_result["created_files"] if consolidate_result else []),
                "last_updated_files": result["updated_files"] + (consolidate_result["updated_files"] if consolidate_result else []),
                "last_deleted_files": result["deleted_files"] + (consolidate_result["deleted_files"] if consolidate_result else []),
                "last_removed_memories": run_stats["removed_memories"],
                "last_orphan_candidates": [
                    item.get("memory_subdir", "") for item in orphan_candidates
                ],
                "last_log_path": get_autodream_log_path(memory_subdir),
                "vector_file_count": vector_sync["file_count"],
                "vector_doc_count": vector_sync["doc_count"],
                "dreams_since_consolidation": dreams_since_consolidation,
            },
        )

        run_stats["status"] = "updated" if changed else "noop"

        if changed and final_summary:
            context = AgentContext.get(context_id)
            if context:
                context.log.log(
                    type="util",
                    heading="AutoDream updated durable memory",
                    content=final_summary,
                    update_progress="none",
                )
    except Exception as exc:
        PrintStyle.error(f"AutoDream failed for '{memory_subdir}': {exc}")
    finally:
        if run_stats is not None:
            run_stats["finished_at"] = datetime.now(timezone.utc).isoformat()
            run_stats["duration_seconds"] = round(time.monotonic() - started, 2)
            try:
                record_dream_stats(memory_subdir, run_stats)
            except Exception as exc:
                PrintStyle.error(f"AutoDream could not save statistics for '{memory_subdir}': {exc}")
        with _RUNNING_LOCK:
            _RUNNING_SUBDIRS.discard(memory_subdir)
        _TASKS.pop(memory_subdir, None)
        if background_context:
            AgentContext.remove(background_context.id)


def load_dream_stats(memory_subdir: str) -> dict[str, Any]:
    path = Path(get_autodream_root(memory_subdir)) / "stats.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def record_dream_stats(memory_subdir: str, run: dict[str, Any]) -> None:
    stats = load_dream_stats(memory_subdir)
    stats.setdefault("tracking_since", run["started_at"])
    counter = "failed_dreams" if run["status"] == "failed" else "completed_dreams"
    stats[counter] = stats.get(counter, 0) + 1
    for key in ("model_calls", "input_tokens", "output_tokens", "duration_seconds", "removed_memories"):
        stats[key] = stats.get(key, 0) + run.get(key, 0)
    stats["last_run"] = run
    write_stream_atomic(
        io.BytesIO(json.dumps(stats, ensure_ascii=False, indent=2).encode("utf-8")),
        Path(get_autodream_root(memory_subdir)) / "stats.json",
    )


async def apply_auto_dream_plan(
    memory_subdir: str,
    plan: dict[str, Any],
    line_limit: int,
    existing_files: list[DreamMemoryFile],
    run_metadata: dict[str, Any] | None = None,
    source_context_ids: set[str] | None = None,
    source_memory_ids: set[str] | None = None,
    allow_unmerged_delete: bool = False,
) -> dict[str, Any]:
    if not isinstance(plan, dict) or not isinstance(plan.get("changes"), list):
        raise ValueError("AutoDream plan must contain a changes array.")
    if plan.keys() - {"summary", "changes"}:
        raise ValueError("Unknown AutoDream plan fields.")
    if not isinstance(plan.get("summary", ""), str):
        raise ValueError("AutoDream summary must be a string.")

    memories_dir = Path(get_autodream_memories_dir(memory_subdir))
    supplied = {item.file_name: item for item in existing_files}
    source_keys = ("source_context_ids", "source_memory_ids", "source_first_prompts")
    allowed_ids = {
        "source_context_ids": set(source_context_ids or ()),
        "source_memory_ids": set(source_memory_ids or ()),
    }
    for key, values in allowed_ids.items():
        for item in existing_files:
            values.update(normalize_string_list(item.metadata.get(key, [])))

    changes: dict[str, dict[str, Any]] = {}
    originals: dict[str, bytes] = {}
    for change in plan["changes"]:
        if not isinstance(change, dict) or change.get("action") not in ("upsert", "delete"):
            raise ValueError("AutoDream changes must be upsert or delete objects.")
        allowed_fields = {"action", "path", "reason", "replacement"} if change["action"] == "delete" else {
            "action", "path", "title", "description", "content", "grounding", "source_files", *source_keys,
        }
        if change.keys() - allowed_fields:
            raise ValueError("Unknown AutoDream change fields.")
        name = change.get("path")
        if not isinstance(name, str) or not name or normalize_memory_filename(name) != name:
            raise ValueError("AutoDream paths must be normalized Markdown file names.")
        if name in changes:
            raise ValueError(f"Duplicate AutoDream target: {name}")
        path = memories_dir / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"AutoDream target is not a regular file: {name}")
        if path.exists() and name not in supplied:
            raise ValueError(f"AutoDream was not shown the complete file: {name}")

        if change["action"] == "upsert":
            for key in ("title", "content"):
                if not isinstance(change.get(key), str) or not change[key].strip():
                    raise ValueError(f"AutoDream upsert requires nonempty {key}: {name}")
            if not isinstance(change.get("description", ""), str):
                raise ValueError(f"AutoDream description must be a string: {name}")
            if change.get("grounding", "inferred") not in ("grounded", "inferred"):
                raise ValueError(f"Invalid AutoDream grounding: {name}")
            for key in (*source_keys, "source_files"):
                values = change.get(key, [])
                if not isinstance(values, list) or any(
                    not isinstance(value, str) or not value.strip() for value in values
                ):
                    raise ValueError(f"AutoDream {key} must contain nonempty strings: {name}")
                if key in allowed_ids and not set(values) <= allowed_ids[key]:
                    raise ValueError(f"Unknown AutoDream {key}: {name}")
            sources = set(change.get("source_files", []))
            if name in supplied:
                sources.add(name)
            if not sources <= supplied.keys():
                raise ValueError(f"AutoDream merge references an unseen source: {name}")
            if not sources and not any(change.get(key) for key in allowed_ids):
                raise ValueError(f"AutoDream upsert requires source evidence: {name}")
        else:
            if name not in supplied:
                raise ValueError(f"AutoDream cannot delete an unseen file: {name}")
            if not isinstance(change.get("reason"), str) or not change["reason"].strip():
                raise ValueError(f"AutoDream deletion requires a reason: {name}")
            if not isinstance(change.get("replacement"), str) and not (
                allow_unmerged_delete and change.get("replacement") is None
            ):
                raise ValueError(f"AutoDream deletion requires a replacement: {name}")
            sources = {name}

        for source in sources:
            source_path = memories_dir / source
            if source_path.is_symlink():
                raise ValueError(f"AutoDream source is a symlink: {source}")
            original = source_path.read_bytes()
            if hashlib.sha256(original).hexdigest() != supplied[source].checksum:
                raise ValueError(f"AutoDream source changed after it was read: {source}")
            originals[source] = original
        changes[name] = change

    unmerged = 0
    for name, change in changes.items():
        if change["action"] == "delete":
            if change.get("replacement") is None:
                unmerged += 1
                continue
            replacement = changes.get(change["replacement"], {})
            if replacement.get("action") != "upsert" or name not in replacement.get("source_files", []):
                raise ValueError(f"AutoDream deletion must reference a planned merge: {name}")
    # Dropping a file outright is for the odd worthless one, not for emptying the memory.
    if unmerged > max(1, len(supplied) // 4):
        raise ValueError("AutoDream plan drops too many files without a replacement.")

    # Render the entire validated plan before creating backups or changing files.
    current_scope = (run_metadata or {}).get("memory_scope", {})
    rendered_changes: dict[str, str] = {}
    for name, change in changes.items():
        if change["action"] != "upsert":
            continue
        previous = supplied.get(name)
        sources = [supplied[source] for source in dict.fromkeys(
            ([name] if previous else []) + change.get("source_files", [])
        )]
        frontmatter = dict(previous.metadata) if previous else {}
        frontmatter.update({
            "title": change["title"].strip(),
            "description": collapse_single_line(change.get("description", frontmatter.get("description", ""))),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "memory_scope": memory_subdir,
            "grounding": change.get("grounding", frontmatter.get("grounding", "inferred")),
        })
        if any(item.metadata.get("grounding") == "inferred" for item in sources):
            frontmatter["grounding"] = "inferred"
        for key in source_keys:
            values = [value for item in sources for value in normalize_string_list(item.metadata.get(key, []))]
            values.extend(change.get(key, []))
            if key == "source_first_prompts":
                values = [normalize_source_prompt_snippet(value) for value in values]
            if values:
                frontmatter[key] = normalize_string_list(values)
        source_files = [
            source for item in sources
            for source in normalize_string_list(item.metadata.get("source_files", []))
        ]
        source_files.extend(item.file_name for item in sources if item.file_name != name)
        if source_files:
            frontmatter["source_files"] = normalize_string_list(source_files)
        for key in ("canonical_scope_name", "project_title"):
            value = current_scope.get("canonical_name" if key == "canonical_scope_name" else key)
            if value:
                frontmatter[key] = collapse_single_line(value)
        rendered_changes[name] = (
            "---\n" + yaml_helper.dumps(frontmatter).strip() + "\n---\n\n"
            + format_memory_body(frontmatter["title"], change["content"])
        )

    # Back up every original before the first mutation. Archives are not active memories.
    for name in changes.keys() & originals.keys():
        original = originals[name]
        archive = Path(get_autodream_root(memory_subdir)) / "archive" / name / (
            hashlib.sha256(original).hexdigest() + ".md"
        )
        write_stream_atomic(io.BytesIO(original), archive)

    created_files: list[str] = []
    updated_files: list[str] = []
    deleted_files: list[str] = []
    for name, rendered in rendered_changes.items():
        write_stream_atomic(io.BytesIO(rendered.encode("utf-8")), memories_dir / name)
        (updated_files if name in originals else created_files).append(name)
    # Publish replacements before removing their sources, regardless of model order.
    for name, change in changes.items():
        if change["action"] == "delete":
            (memories_dir / name).unlink()
            deleted_files.append(name)

    summary = plan.get("summary", "").strip()
    memory_files = load_existing_memory_files(memory_subdir)
    memory_index = render_memory_index(memory_files, line_limit=line_limit)
    write_stream_atomic(
        io.BytesIO(memory_index.encode("utf-8")), get_autodream_index_path(memory_subdir)
    )

    changed = bool(created_files or updated_files or deleted_files)
    if not summary:
        if changed:
            summary = build_change_summary(created_files, updated_files, deleted_files)
        else:
            summary = "AutoDream found no durable memory changes to apply."

    append_auto_dream_log(
        memory_subdir=memory_subdir,
        summary=summary,
        created_files=created_files,
        updated_files=updated_files,
        deleted_files=deleted_files,
        run_metadata=run_metadata or {},
    )

    return {
        "summary": summary,
        "changed": changed,
        "memory_file_count": len(memory_files),
        "created_files": created_files,
        "updated_files": updated_files,
        "deleted_files": deleted_files,
    }


async def sync_autodream_vector_memory(memory_subdir: str) -> dict[str, int]:
    from plugins._memory.helpers.memory import Memory

    db = await Memory.get_by_subdir(memory_subdir, preload_knowledge=False)
    vector_state = load_autodream_vector_state(memory_subdir)
    file_map = (
        vector_state.get("files", {}) if isinstance(vector_state.get("files"), dict) else {}
    )

    # A new schema re-indexes every file once, replacing whole-file entries with sections.
    if vector_state.get("schema_version") != VECTOR_STATE_SCHEMA:
        stale_ids = [
            str(doc.metadata.get("id", "")).strip()
            for doc in db.db.get_all_docs().values()
            if (doc.metadata or {}).get("autodream_source")
            and str(doc.metadata.get("id", "")).strip()
        ]
        if stale_ids:
            await db.delete_documents_by_ids(stale_ids)
        file_map = {}

    current_paths = {
        path.name: path
        for path in sorted(Path(get_autodream_memories_dir(memory_subdir)).glob("*.md"))
        if path.is_file()
    }

    try:
        for file_name in list(file_map):
            if file_name in current_paths:
                continue
            old_ids = normalize_string_list(file_map[file_name].get("ids", []))
            if old_ids:
                await db.delete_documents_by_ids(old_ids)
            del file_map[file_name]

        for file_name, file_path in current_paths.items():
            text = file_path.read_text(encoding="utf-8")
            checksum = hashlib.md5(text.encode("utf-8")).hexdigest()
            tracked = file_map.get(file_name, {})
            tracked_ids = normalize_string_list(tracked.get("ids", []))
            if tracked.get("checksum") == checksum and tracked_ids:
                continue

            frontmatter, body = parse_frontmatter(text)
            inserted_ids = await db.insert_documents(
                build_autodream_documents(memory_subdir, file_path, frontmatter, body),
                delete_ids=tracked_ids,
            )
            file_map[file_name] = {
                "checksum": checksum,
                "ids": inserted_ids,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
    finally:
        # Keep what was indexed even if a later file fails, so a retry cannot index it twice.
        save_autodream_vector_state(
            memory_subdir, {"schema_version": VECTOR_STATE_SCHEMA, "files": file_map}
        )

    return {
        "file_count": len(file_map),
        "doc_count": sum(
            len(normalize_string_list(entry.get("ids", []))) for entry in file_map.values()
        ),
    }


async def remove_raw_memories(
    memory_subdir: str, removals: dict[str, dict[str, Any]], max_chars: int = 0
) -> list[str]:
    """Archive raw memories with the reason for their removal, then delete them.

    With max_chars, longer memories stay: the model only saw a shortened copy of them.
    """
    if not removals:
        return []
    from plugins._memory.helpers.memory import Memory

    db = await Memory.get_by_subdir(memory_subdir, preload_knowledge=False)
    docs = [
        doc for doc in db.db.get_by_ids(list(removals))
        if is_raw_memory(doc.metadata) and not (max_chars and len(doc.page_content) > max_chars)
    ]
    if not docs:
        return []
    archive = Path(get_autodream_root(memory_subdir)) / "archive" / RAW_ARCHIVE_FILE
    archive.parent.mkdir(parents=True, exist_ok=True)
    removed_at = datetime.now(timezone.utc).isoformat()
    with archive.open("a", encoding="utf-8") as stream:
        for doc in docs:
            stream.write(json.dumps({
                "removed_at": removed_at,
                **removals[doc.metadata["id"]],
                "metadata": doc.metadata,
                "content": doc.page_content,
            }, ensure_ascii=False, default=str) + "\n")
    ids = [doc.metadata["id"] for doc in docs]
    await db.delete_documents_by_ids(ids)
    return ids


def is_raw_memory(metadata: dict[str, Any]) -> bool:
    """What _memory saved from chats; not durable sections, knowledge, or the episode timeline."""
    return not (
        metadata.get("autodream_source")
        or metadata.get("knowledge_source")
        or metadata.get("area") == EPISODES_AREA
    )


def review_key(metadata: dict[str, Any]) -> list[Any]:
    area = str(metadata.get("area", ""))
    saved = parse_memory_timestamp(metadata.get("timestamp", "")) or datetime.min.replace(
        tzinfo=timezone.utc
    )
    return [
        REVIEW_AREAS.index(area) if area in REVIEW_AREAS else len(REVIEW_AREAS),
        serialize_datetime(saved),
        str(metadata.get("id", "")),
    ]


def select_review_window(docs: list[Document], cursor: Any, limit: int) -> list[Document]:
    """The next raw memories in rotation: after the cursor, or from the start once it wraps."""
    ordered = sorted(
        (
            doc for doc in docs
            if doc.metadata.get("id") and is_raw_memory(doc.metadata)
        ),
        key=lambda doc: review_key(doc.metadata),
    )
    pending = [doc for doc in ordered if isinstance(cursor, list) and review_key(doc.metadata) > cursor]
    # Entries are reviewed in full, so long ones make the window shorter instead of being cut.
    window: list[Document] = []
    size = 0
    for doc in (pending or ordered)[:limit]:
        size += len(doc.page_content)
        if window and size > MAX_REVIEW_INPUT_CHARS:
            break
        window.append(doc)
    return window


def validate_review_plan(plan: Any, memory_ids: set[str]) -> dict[str, dict[str, Any]]:
    """Removals name supplied memories; those without a surviving copy are capped per pass."""
    if not isinstance(plan, dict) or not isinstance(plan.get("remove"), list):
        raise ValueError("AutoDream review must contain a remove array.")
    removals: dict[str, dict[str, Any]] = {}
    unbacked_left = max(1, len(memory_ids) // 4)
    for item in plan["remove"]:
        if not isinstance(item, dict) or item.get("reason") not in REVIEW_REASONS:
            raise ValueError("AutoDream review entries need a known reason.")
        memory_id = item.get("id")
        if memory_id not in memory_ids or memory_id in removals:
            raise ValueError(f"AutoDream review names an unknown or repeated memory: {memory_id}")
        if item["reason"] == "duplicate":
            removals[memory_id] = {"reason": "duplicate", "kept": item.get("kept")}
        elif unbacked_left:
            # Past the cap the rest stays for the next time the rotation reaches it.
            unbacked_left -= 1
            removals[memory_id] = {"reason": item["reason"]}
    for memory_id, why in removals.items():
        if why["reason"] == "duplicate" and (why["kept"] not in memory_ids or why["kept"] in removals):
            raise ValueError(f"AutoDream review must keep one copy of a duplicate: {memory_id}")
    return removals


async def review_raw_memories(
    memory_subdir: str,
    state: dict[str, Any],
    limit: int,
    memory_scope: dict[str, Any],
    agent: Any,
    call_model: Any,
) -> tuple[str, int]:
    from plugins._memory.helpers.memory import Memory

    db = await Memory.get_by_subdir(memory_subdir, preload_knowledge=False)
    window = select_review_window(
        list(db.db.get_all_docs().values()), state.get("review_cursor"), limit
    )
    if not window:
        return "No raw memories to review.", 0
    # The rotation moves on even if this review fails; the window returns next time around.
    state["review_cursor"] = review_key(window[-1].metadata)

    response = await call_model(
        system=agent.read_prompt("autodream.review.sys.md"),
        message=agent.read_prompt(
            "autodream.review.msg.md",
            memory_scope=json.dumps(memory_scope, ensure_ascii=False, indent=2),
            memories=json.dumps(
                [
                    {
                        "id": doc.metadata["id"],
                        "area": doc.metadata.get("area", ""),
                        "saved": doc.metadata.get("timestamp", ""),
                        "content": doc.page_content,
                    }
                    for doc in window
                ],
                ensure_ascii=False,
                indent=2,
            ),
        ),
        background=True,
    )
    removals = validate_review_plan(
        DirtyJson.parse_string((response or "").strip()),
        {str(doc.metadata["id"]) for doc in window},
    )
    removed = await remove_raw_memories(memory_subdir, removals)
    reasons = [removals[memory_id]["reason"] for memory_id in removed]
    summary = f"Reviewed {len(window)} raw memories, removed {len(removed)}"
    if removed:
        summary += " (" + ", ".join(
            f"{reasons.count(reason)} {reason}" for reason in REVIEW_REASONS if reason in reasons
        ) + ")"
    append_auto_dream_log(
        memory_subdir=memory_subdir,
        summary=summary + ".",
        created_files=[],
        updated_files=[],
        deleted_files=[],
        run_metadata={"memory_scope": memory_scope, "phase": "review"},
    )
    return summary + ".", len(removed)


async def load_episode_digests(
    memory_subdir: str, since: datetime | None
) -> dict[str, tuple[datetime, str]]:
    """Per chat: when its newest episode was saved, and its episodes since the last dream in order."""
    # A first dream reads whole chats, which may be older than their first episode.
    if not since:
        return {}
    from plugins._memory.helpers.memory import Memory

    db = await Memory.get_by_subdir(memory_subdir, preload_knowledge=False)
    episodes: dict[str, list[tuple[datetime, str]]] = {}
    for doc in db.db.get_all_docs().values():
        metadata = doc.metadata or {}
        saved = parse_memory_timestamp(metadata.get("timestamp", ""))
        # Folded episodes carry no chat; they are older than any dream needs.
        if metadata.get("area") != EPISODES_AREA or not metadata.get("chat") or not saved:
            continue
        if saved < since.replace(microsecond=0):
            continue
        episodes.setdefault(str(metadata["chat"]), []).append(
            (saved, f"{metadata.get('start') or metadata['timestamp']}\n{doc.page_content}")
        )
    return {
        chat: (
            max(saved for saved, _ in items),
            truncate_for_prompt(
                "\n\n".join(text for _, text in sorted(items)), MAX_SESSION_CHARS * 15
            ),
        )
        for chat, items in episodes.items()
    }


async def load_recent_vector_memories(
    memory_subdir: str,
    last_dream_at: datetime | None,
) -> list[dict[str, Any]]:
    from plugins._memory.helpers.memory import Memory

    db = await Memory.get_by_subdir(memory_subdir, preload_knowledge=False)
    docs = list(db.db.get_all_docs().values())
    recent: list[dict[str, Any]] = []
    for doc in docs:
        metadata = doc.metadata or {}
        if not is_raw_memory(metadata):
            continue

        timestamp = parse_memory_timestamp(metadata.get("timestamp", ""))
        # Vector timestamps have second precision; replay the boundary second.
        if last_dream_at and timestamp and timestamp < last_dream_at.replace(microsecond=0):
            continue

        recent.append(
            {
                "id": metadata.get("id", ""),
                "area": metadata.get("area", ""),
                "timestamp": metadata.get("timestamp", ""),
                "source_file": metadata.get("source_file", ""),
                "content": truncate_for_prompt(
                    str(doc.page_content or ""), MAX_RECENT_VECTOR_MEMORY_CHARS
                ),
            }
        )

    oldest = datetime.min.replace(tzinfo=timezone.utc)
    recent.sort(key=lambda item: parse_memory_timestamp(item["timestamp"]) or oldest)
    return recent


async def load_related_vector_memories(
    memory_subdir: str,
    queries: list[str],
    existing_memory_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    if not queries:
        return []

    from plugins._memory.helpers.memory import Memory

    db = await Memory.get_by_subdir(memory_subdir, preload_knowledge=False)
    related: list[dict[str, Any]] = []
    seen_ids = set(existing_memory_ids or [])

    for query in queries:
        # Durable sections and already supplied memories rank high, so look past them.
        docs = await db.search_similarity_threshold(
            query=query,
            limit=RELATED_VECTOR_PER_QUERY * 8,
            threshold=RELATED_VECTOR_THRESHOLD,
        )
        found = 0
        for doc in docs:
            if found >= RELATED_VECTOR_PER_QUERY:
                break
            metadata = doc.metadata or {}
            if not is_raw_memory(metadata):
                continue

            doc_id = str(metadata.get("id", "") or "").strip()
            if not doc_id or doc_id in seen_ids:
                continue

            seen_ids.add(doc_id)
            found += 1
            related.append(
                {
                    "id": doc_id,
                    "area": metadata.get("area", ""),
                    "timestamp": metadata.get("timestamp", ""),
                    "matched_query": query,
                    "source_file": metadata.get("source_file", ""),
                    "content": truncate_for_prompt(
                        str(doc.page_content or ""),
                        MAX_RELATED_VECTOR_MEMORY_CHARS,
                    ),
                }
            )
            if len(related) >= MAX_RELATED_VECTOR_MEMORIES:
                return related

    return related


def get_setting(config: dict[str, Any], key: str) -> Any:
    default = DEFAULT_SETTINGS[key]
    try:
        return max(type(default)(0), type(default)(config[key]))
    except (KeyError, TypeError, ValueError):
        return default


def hours_until_due(state: dict[str, Any], min_hours: float) -> float:
    last = parse_iso_datetime(state.get("last_attempt_at") or state.get("last_dream_at"))
    if last is None:
        return 0.0
    elapsed = (datetime.now(timezone.utc) - last).total_seconds() / 3600
    return max(0.0, min_hours - elapsed)


def sessions_since(state: dict[str, Any]) -> datetime | None:
    return parse_iso_datetime(state.get("sessions_through") or state.get("last_dream_at"))


def count_pending_sessions(memory_subdir: str, state: dict[str, Any]) -> int:
    """Count chats with new activity from the loaded contexts, without reading chat files."""
    from plugins._memory.helpers.memory import get_context_memory_subdir

    since = sessions_since(state)
    count = 0
    for context in AgentContext.all():
        if context.type != AgentContextType.USER:
            continue
        last_message_at = parse_iso_datetime(context.last_message)
        if last_message_at is None or (since and last_message_at <= since):
            continue
        if get_context_memory_subdir(context) == memory_subdir:
            count += 1
    return count


def dream_is_due(memory_subdir: str, project_name: str | None, agent_profile: str) -> bool:
    """Cheap gate for every reply: wait time first, then chats with new activity."""
    if memory_subdir in _RUNNING_SUBDIRS:
        return False
    config = get_autodream_config(project_name, agent_profile)
    state = load_auto_dream_state(memory_subdir)
    if hours_until_due(state, get_setting(config, "min_hours")) > 0:
        return False
    return count_pending_sessions(memory_subdir, state) >= max(
        1, get_setting(config, "min_sessions")
    )


def load_recent_sessions(
    target_memory_subdir: str,
    last_dream_at: datetime | None,
) -> list[DreamSession]:
    chats_root = Path(files.get_abs_path("usr/chats"))
    if not chats_root.exists():
        return []

    sessions: list[DreamSession] = []
    for chat_file in chats_root.glob("*/chat.json"):
        try:
            payload = json.loads(chat_file.read_text(encoding="utf-8"))
            if str(payload.get("type", "")).lower() != AgentContextType.USER.value:
                continue

            context_data = payload.get("data", {}) or {}
            project_name = context_data.get("project")
            agent_profile = str(
                payload.get("agent_profile") or context_data.get("agent_profile") or ""
            )
            if (
                resolve_memory_subdir(
                    project_name=project_name,
                    agent_profile=agent_profile,
                )
                != target_memory_subdir
            ):
                continue

            last_message_at = parse_iso_datetime(payload.get("last_message"))
            if last_message_at is None:
                continue
            if last_dream_at and last_message_at <= last_dream_at:
                continue

            created_at = parse_iso_datetime(payload.get("created_at")) or last_message_at

            history_json = payload.get("agents", [{}])[0].get("history", "")
            if not history_json:
                continue

            from helpers.history import deserialize_history, output_text
            hist = deserialize_history(history_json, agent=None)
            outputs = hist.output()
            
            # Chats open with a seeded "Hello!" turn; the first prompt is the user's own.
            first_prompt = ""
            for out in outputs:
                if not out["ai"] and not (out.get("metadata") or {}).get("initial_seed"):
                    content = out.get("content", "")
                    if isinstance(content, dict):
                        content = content.get("user_message", content)
                    first_prompt = str(content)
                    break
            
            transcript = truncate_for_prompt(
                output_text(outputs),
                MAX_SESSION_CHARS * 15,
            )
            if not first_prompt and not transcript:
                continue

            sessions.append(
                DreamSession(
                    context_id=str(payload.get("id", "") or chat_file.parent.name),
                    project_name=project_name,
                    agent_profile=agent_profile,
                    created_at=created_at,
                    last_message_at=last_message_at,
                    first_prompt=first_prompt,
                    transcript=transcript,
                )
            )
        except Exception:
            continue

    sessions.sort(key=lambda item: item.last_message_at)
    return sessions


def load_existing_memory_files(memory_subdir: str) -> list[DreamMemoryFile]:
    memories_dir = Path(get_autodream_memories_dir(memory_subdir))
    if not memories_dir.exists():
        return []

    files_out: list[DreamMemoryFile] = []
    for path in memories_dir.glob("*.md"):
        try:
            if path.is_symlink():
                continue
            original = path.read_bytes()
            meta, body = parse_frontmatter(original.decode("utf-8"))
            title = str(meta.get("title", "") or path.stem).strip() or path.stem
            description = collapse_single_line(meta.get("description", ""))
            updated_at = parse_iso_datetime(meta.get("updated_at"))
            files_out.append(
                DreamMemoryFile(
                    file_name=path.name,
                    title=title,
                    description=description,
                    updated_at=updated_at,
                    content=body.strip(),
                    metadata=meta,
                    checksum=hashlib.sha256(original).hexdigest(),
                )
            )
        except Exception:
            continue

    files_out.sort(
        key=lambda item: (
            serialize_datetime(item.updated_at) if item.updated_at else "",
            item.title.lower(),
        ),
        reverse=True,
    )
    return files_out


def prepare_memory_input(memory_subdir: str) -> tuple[list[DreamMemoryFile], str]:
    selected: list[DreamMemoryFile] = []
    entries: list[str] = []
    remaining = MAX_EXISTING_MEMORY_INPUT_CHARS - 2
    for item in load_existing_memory_files(memory_subdir):
        entry = json.dumps({
            "path": item.file_name,
            "title": item.title,
            "description": item.description,
            "updated_at": serialize_datetime(item.updated_at),
            "metadata": item.metadata,
            "content": item.content,
        }, ensure_ascii=False, default=str)
        cost = len(entry) + (2 if entries else 0)
        if cost > remaining:
            continue
        selected.append(item)
        entries.append(entry)
        remaining -= cost
        if len(selected) >= MAX_EXISTING_MEMORY_FILES:
            break
    return selected, "[" + ",\n".join(entries) + "]"


def describe_memory_scope(memory_subdir: str) -> dict[str, Any]:
    scope: dict[str, Any] = {
        "memory_subdir": memory_subdir,
        "autodream_root": get_autodream_root(memory_subdir),
        "canonical_name": memory_subdir.rsplit("/", 1)[-1] or memory_subdir or "default",
        "canonical_slug": slugify_text(memory_subdir.rsplit("/", 1)[-1] or memory_subdir or "default"),
    }

    if not memory_subdir.startswith("projects/"):
        return scope

    project_name = memory_subdir[9:]
    scope["project_name"] = project_name
    scope["canonical_name"] = project_name
    scope["canonical_slug"] = slugify_text(project_name)

    try:
        from helpers import projects

        scope["project_folder"] = projects.get_project_folder(project_name)
        project_data = projects.load_basic_project_data(project_name)
        project_title = collapse_single_line(project_data.get("title", ""))
        project_description = collapse_single_line(project_data.get("description", ""))
        if project_title:
            scope["project_title"] = project_title
        if project_description:
            scope["project_description"] = truncate_for_prompt(project_description, 200)
    except Exception:
        pass

    return scope


def find_orphan_candidates(memory_subdir: str) -> list[dict[str, Any]]:
    if not memory_subdir.startswith("projects/"):
        return []

    current_project_name = memory_subdir[9:]
    current_tokens = slug_tokens(current_project_name)
    if not current_tokens:
        return []

    try:
        from helpers import projects

        projects_root = Path(projects.get_projects_parent_folder())
    except Exception:
        return []

    if not projects_root.exists():
        return []

    candidates: list[dict[str, Any]] = []
    for project_dir in projects_root.iterdir():
        if not project_dir.is_dir():
            continue

        sibling_project_name = project_dir.name
        if sibling_project_name == current_project_name:
            continue

        sibling_tokens = slug_tokens(sibling_project_name)
        overlap = score_token_overlap(current_tokens, sibling_tokens)
        if overlap < MIN_ORPHAN_OVERLAP:
            continue

        memories_dir = Path(
            projects.get_project_meta(
                sibling_project_name,
                "memory",
                AUTO_DREAM_DIR,
                AUTO_DREAM_MEMORIES_DIR,
            )
        )
        if not memories_dir.exists():
            continue

        memory_files = [path for path in memories_dir.glob("*.md") if path.is_file()]
        if not memory_files:
            continue

        latest_update = max((path.stat().st_mtime for path in memory_files), default=0.0)
        candidates.append(
            {
                "memory_subdir": f"projects/{sibling_project_name}",
                "project_name": sibling_project_name,
                "autodream_root": str(memories_dir.parent),
                "memory_file_count": len(memory_files),
                "overlap_score": round(overlap, 2),
                "shared_tokens": sorted(current_tokens & sibling_tokens),
                "last_updated_at": (
                    datetime.fromtimestamp(latest_update, tz=timezone.utc).isoformat()
                    if latest_update
                    else ""
                ),
            }
        )

    candidates.sort(
        key=lambda item: (
            item.get("overlap_score", 0),
            item.get("last_updated_at", ""),
        ),
        reverse=True,
    )
    return candidates[:MAX_ORPHAN_CANDIDATES]


def render_memory_index(
    memory_files: list[DreamMemoryFile],
    line_limit: int,
) -> str:
    lines = ["# Memory Index", ""]
    if not memory_files:
        lines.append("No durable memories indexed yet.")
        return "\n".join(lines) + "\n"

    max_entries = max(1, line_limit - 3)
    visible_entries = memory_files[:max_entries]
    hidden_entries = len(memory_files) - len(visible_entries)

    for item in visible_entries:
        title = collapse_single_line(item.title)
        description = collapse_single_line(item.description) or "Durable memory"
        lines.append(f"- [{title}](memories/{item.file_name}): {description}")

    if hidden_entries > 0:
        lines.append(
            f"- Additional memories hidden to respect the line limit: {hidden_entries}"
        )

    return "\n".join(lines) + "\n"


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    lines = text.splitlines()
    if len(lines) >= 3 and lines[0].strip() == "---":
        end_index = -1
        for i, line in enumerate(lines[1:], start=1):
            if line.strip() == "---":
                end_index = i
                break
        if end_index > 0:
            meta_text = "\n".join(lines[1:end_index])
            body_text = "\n".join(lines[end_index + 1 :]).strip()
            meta = yaml_helper.loads(meta_text) or {}
            if isinstance(meta, dict):
                return meta, body_text
    return {}, text.strip()


def save_auto_dream_state(memory_subdir: str, state: dict[str, Any]) -> None:
    Path(get_autodream_state_path(memory_subdir)).parent.mkdir(
        parents=True, exist_ok=True
    )
    Path(get_autodream_state_path(memory_subdir)).write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_auto_dream_state(memory_subdir: str) -> dict[str, Any]:
    path = Path(get_autodream_state_path(memory_subdir))
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def read_memory_index(memory_subdir: str) -> str:
    path = Path(get_autodream_index_path(memory_subdir))
    if not path.exists():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except Exception:
        return ""


def append_auto_dream_log(
    memory_subdir: str,
    summary: str,
    created_files: list[str],
    updated_files: list[str],
    deleted_files: list[str],
    run_metadata: dict[str, Any],
) -> None:
    path = Path(get_autodream_log_path(memory_subdir))
    path.parent.mkdir(parents=True, exist_ok=True)

    entry = render_auto_dream_log_entry(
        summary=summary,
        created_files=created_files,
        updated_files=updated_files,
        deleted_files=deleted_files,
        run_metadata=run_metadata,
    )

    existing_entries = parse_auto_dream_log_entries(
        path.read_text(encoding="utf-8") if path.exists() else ""
    )
    merged_entries = [entry, *existing_entries][:AUTO_DREAM_LOG_MAX_ENTRIES]
    header = "# AutoDream Log\n\nNewest runs first.\n\n"
    path.write_text(header + "\n\n".join(merged_entries).rstrip() + "\n", encoding="utf-8")


def render_auto_dream_log_entry(
    summary: str,
    created_files: list[str],
    updated_files: list[str],
    deleted_files: list[str],
    run_metadata: dict[str, Any],
) -> str:
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"## {timestamp}"]
    if summary:
        lines.append(f"- Summary: {collapse_single_line(summary)}")

    scope = run_metadata.get("memory_scope", {}) if isinstance(run_metadata, dict) else {}
    scope_name = collapse_single_line(scope.get("canonical_name", ""))
    if scope_name:
        lines.append(f"- Scope: {scope_name} ({scope.get('memory_subdir', '')})")

    phase = str(run_metadata.get("phase", "learn")).capitalize()
    lines.append(f"- Phase: {phase}")

    if phase == "Learn":
        lines.append(
            "- Inputs: "
            + ", ".join(
                [
                    f"{int(run_metadata.get('recent_session_count', 0) or 0)} sessions",
                    f"{int(run_metadata.get('recent_vector_count', 0) or 0)} recent vector memories",
                    f"{int(run_metadata.get('related_vector_count', 0) or 0)} related vector memories",
                ]
            )
        )

    if phase != "Review":
        lines.extend(render_log_file_line("Created", created_files))
        lines.extend(render_log_file_line("Updated", updated_files))
        lines.extend(render_log_file_line("Pruned", deleted_files))

    orphan_candidates = run_metadata.get("orphan_candidates", [])
    if isinstance(orphan_candidates, list) and orphan_candidates:
        parts = []
        for item in orphan_candidates[:MAX_ORPHAN_CANDIDATES]:
            if not isinstance(item, dict):
                continue
            label = str(item.get("memory_subdir", "") or item.get("project_name", "")).strip()
            if not label:
                continue
            count = int(item.get("memory_file_count", 0) or 0)
            parts.append(f"{label} ({count} files)")
        if parts:
            lines.append(f"- Rename / orphan hints: {', '.join(parts)}")

    return "\n".join(lines).strip()


def parse_auto_dream_log_entries(text: str) -> list[str]:
    stripped = str(text or "").strip()
    if not stripped:
        return []

    entries: list[str] = []
    current: list[str] = []
    for line in stripped.splitlines():
        if line.startswith("# AutoDream Log"):
            continue
        if line.strip() == "Newest runs first.":
            continue
        if line.startswith("## "):
            if current:
                entries.append("\n".join(current).strip())
            current = [line]
            continue
        if current:
            current.append(line)

    if current:
        entries.append("\n".join(current).strip())
    return [entry for entry in entries if entry]


def render_log_file_line(label: str, file_names: list[str]) -> list[str]:
    if not file_names:
        return [f"- {label}: none"]
    return [f"- {label}: {', '.join(file_names)}"]


def split_memory_sections(title: str, description: str, body: str) -> list[str]:
    """One recallable entry per section, each headed by the file's index line."""
    from plugins._document_query.helpers.chunks import split_text

    header = f"# {title}\n{description}".strip()
    body = re.sub(r"\A#(?!#).*\n?", "", body.strip())
    sections = [
        chunk
        for section in re.split(r"\n(?=## )", body)
        for chunk in split_text(section.strip(), size=MAX_SECTION_CHARS, overlap=0)
    ]
    return [f"{header}\n\n{section}" for section in sections] or [header]


def build_autodream_documents(
    memory_subdir: str,
    file_path: Path,
    frontmatter: dict[str, Any],
    body: str,
) -> list[Document]:
    from plugins._memory.helpers.memory import Memory

    title = collapse_single_line(frontmatter.get("title", "")) or file_path.stem
    description = collapse_single_line(frontmatter.get("description", ""))
    metadata: dict[str, Any] = {
        "area": Memory.Area.MAIN.value,
        "knowledge_source": False,
        "autodream_source": True,
        "autodream_file": True,
        "memory_scope": memory_subdir,
        "source_file": file_path.name,
        "source_path": str(file_path),
        "file_type": file_path.suffix.lstrip(".").lower(),
        "title": title,
    }
    if description:
        metadata["description"] = description

    for key in ["updated_at", "grounding", "canonical_scope_name", "project_title"]:
        value = collapse_single_line(frontmatter.get(key, ""))
        if value:
            metadata[key] = value

    for key in ["source_context_ids", "source_first_prompts", "source_memory_ids"]:
        values = normalize_string_list(frontmatter.get(key, []))
        if values:
            metadata[key] = values

    return [
        Document(page_content=section, metadata=dict(metadata))
        for section in split_memory_sections(title, description, body)
    ]


def load_autodream_vector_state(memory_subdir: str) -> dict[str, Any]:
    path = Path(get_autodream_vector_state_path(memory_subdir))
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_autodream_vector_state(memory_subdir: str, state: dict[str, Any]) -> None:
    path = Path(get_autodream_vector_state_path(memory_subdir))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def get_autodream_config(
    project_name: str | None,
    agent_profile: str,
) -> dict[str, Any]:
    return (
        plugins.get_plugin_config(
            PLUGIN_NAME,
            project_name=project_name or "",
            agent_profile=agent_profile or "",
        )
        or {}
    )


def get_memory_plugin_config(
    project_name: str | None,
    agent_profile: str,
) -> dict[str, Any]:
    return (
        plugins.get_plugin_config(
            MEMORY_PLUGIN_NAME,
            project_name=project_name or "",
            agent_profile=agent_profile or "",
        )
        or {}
    )


def resolve_memory_subdir(project_name: str | None, agent_profile: str) -> str:
    config = get_memory_plugin_config(project_name, agent_profile)
    if project_name and config.get("project_memory_isolation", True):
        return f"projects/{project_name}"
    return config.get("agent_memory_subdir", "") or "default"


def get_autodream_root(memory_subdir: str) -> str:
    from plugins._memory.helpers.memory import abs_db_dir
    return files.get_abs_path(abs_db_dir(memory_subdir), AUTO_DREAM_DIR)


def get_autodream_memories_dir(memory_subdir: str) -> str:
    return str(Path(get_autodream_root(memory_subdir)) / AUTO_DREAM_MEMORIES_DIR)


def get_autodream_index_path(memory_subdir: str) -> str:
    return str(Path(get_autodream_root(memory_subdir)) / AUTO_DREAM_INDEX_FILE)


def get_autodream_state_path(memory_subdir: str) -> str:
    return str(Path(get_autodream_root(memory_subdir)) / AUTO_DREAM_STATE_FILE)


def get_autodream_log_path(memory_subdir: str) -> str:
    return str(Path(get_autodream_root(memory_subdir)) / AUTO_DREAM_LOG_FILE)


def get_autodream_vector_state_path(memory_subdir: str) -> str:
    return str(Path(get_autodream_root(memory_subdir)) / AUTO_DREAM_VECTOR_STATE_FILE)


def parse_iso_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def parse_memory_timestamp(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
    except Exception:
        return parse_iso_datetime(value)


def serialize_datetime(value: datetime | None) -> str:
    return value.astimezone(timezone.utc).isoformat() if value else ""


def truncate_for_prompt(text: str, max_chars: int) -> str:
    text = str(text or "").strip()
    if len(text) <= max_chars:
        return text
    head = int(max_chars * 0.6)
    tail = max_chars - head - 9
    return text[:head].rstrip() + "\n...\n" + text[-tail:].lstrip()


def normalize_memory_filename(value: str) -> str:
    safe = files.safe_file_name(
        (value or "").replace("\\", "/").split("/")[-1].strip()
    )
    safe = safe.lower().strip(" ._") or "memory"
    if not safe.endswith(".md"):
        safe += ".md"
    return safe


def truncate_single_line(value: Any, max_chars: int) -> str:
    text = collapse_single_line(value)
    if len(text) <= max_chars:
        return text
    truncated = text[:max_chars].rstrip()
    if " " in truncated:
        truncated = truncated.rsplit(" ", 1)[0]
    return truncated.strip()


def slugify_text(value: Any) -> str:
    normalized = normalize_memory_filename(str(value or "memory"))
    if normalized.endswith(".promptinclude.md"):
        return normalized[:-17]
    if normalized.endswith(".md"):
        return normalized[:-3]
    return normalized


def slug_tokens(value: Any) -> set[str]:
    return {token for token in re.findall(r"[a-z0-9]+", str(value or "").lower()) if len(token) > 1}


def score_token_overlap(current_tokens: set[str], sibling_tokens: set[str]) -> float:
    if not current_tokens or not sibling_tokens:
        return 0.0
    return len(current_tokens & sibling_tokens) / max(
        len(current_tokens),
        len(sibling_tokens),
    )


def normalize_source_prompt_snippet(text: str) -> str:
    """Strip JSON envelopes some models return instead of plain first-user text."""
    raw = str(text or "").strip()
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                user_msg = parsed.get("user_message")
                if isinstance(user_msg, str) and user_msg.strip():
                    return collapse_single_line(user_msg)
        except Exception:
            pass
    return collapse_single_line(raw)


def normalize_string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        text = collapse_single_line(item)
        if text and text not in result:
            result.append(text)
    return result


def collapse_single_line(value: Any) -> str:
    return collapse_whitespace(value).replace("\n", " ")


def collapse_whitespace(value: Any) -> str:
    return " ".join(str(value or "").split())


def format_memory_body(title: str, content: str) -> str:
    stripped = str(content or "").strip()
    if not stripped:
        return f"# {title}\n"
    if stripped.startswith("#"):
        return stripped + ("\n" if not stripped.endswith("\n") else "")
    return f"# {title}\n\n{stripped}\n"


def build_change_summary(
    created_files: list[str],
    updated_files: list[str],
    deleted_files: list[str],
) -> str:
    parts: list[str] = []
    if created_files:
        parts.append(f"created {len(created_files)}")
    if updated_files:
        parts.append(f"updated {len(updated_files)}")
    if deleted_files:
        parts.append(f"pruned {len(deleted_files)}")
    if not parts:
        return "AutoDream found no durable memory changes to apply."
    return "AutoDream " + ", ".join(parts) + " durable memory files."

"""From the framework root, using its Python runtime (no model or DB calls):
PYTHONPATH=. python usr/plugins/autodream/tests/test_dream_coverage.py
"""
import asyncio
import importlib.util
import json
import sys
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from helpers.history import History
from langchain_core.documents import Document
from plugins._memory.helpers.memory import Memory

spec = importlib.util.spec_from_file_location(
    "autodream_coverage", Path(__file__).resolve().parents[1] / "helpers/auto_dream.py"
)
dream = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = dream
spec.loader.exec_module(dream)


SESSION_CAP = dream.MAX_DREAM_BATCHES * dream.MAX_RECENT_SESSIONS
VECTOR_CAP = dream.MAX_DREAM_BATCHES * dream.MAX_RECENT_VECTOR_MEMORIES


async def check_coverage(
    session_count, vector_count, failure=None, stats_write_error=False, min_sessions=1, attempted=False,
):
    with TemporaryDirectory() as directory, ExitStack() as stack:
        root = Path(directory)
        now = datetime.now(timezone.utc)
        previous = now - timedelta(days=1)
        runs = session_count >= min_sessions and not attempted
        expected_sessions = [str(i) for i in range(session_count)][-SESSION_CAP:]
        expected_vectors = [str(i) for i in range(vector_count)][-VECTOR_CAP:]
        initial_state = {"last_dream_at": previous.isoformat()}
        if attempted:
            initial_state["last_attempt_at"] = now.isoformat()
        stack.enter_context(patch.object(dream, "get_autodream_root", return_value=str(root / "memory")))
        stack.enter_context(patch.object(dream.files, "get_abs_path", side_effect=lambda *parts: str(root.joinpath(*parts))))
        stack.enter_context(patch.object(History, "_get_max_embeds", return_value=0))
        stack.enter_context(patch.object(dream, "get_autodream_config", return_value={
            "min_hours": 1, "min_sessions": min_sessions, "consolidate_every_n_dreams": 1,
        }))
        stack.enter_context(patch.object(dream, "get_memory_plugin_config", return_value={}))
        stack.enter_context(patch.object(dream, "initialize_agent"))
        stack.enter_context(patch.object(dream.tokens, "approximate_tokens", side_effect=lambda text: len(str(text))))
        if stats_write_error:
            stack.enter_context(patch.object(dream, "record_dream_stats", side_effect=OSError("stats unavailable")))
        errors = stack.enter_context(patch.object(dream.PrintStyle, "error"))
        context = stack.enter_context(patch.object(dream, "AgentContext"))
        dream.save_auto_dream_state("default", initial_state)
        for i in range(session_count):
            history = History(agent=None)
            history.add_message(False, f"session-{i}")
            path = root / "usr/chats" / str(i) / "chat.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({
                "id": str(i), "type": "user",
                "last_message": (now - timedelta(hours=1) + timedelta(seconds=i)).isoformat(),
                "agents": [{"history": history.serialize()}],
            }))
        docs = {
            str(i): Document(page_content=f"memory-{i}", metadata={
                "id": str(i),
                "timestamp": (now - timedelta(minutes=30) + timedelta(seconds=i)).strftime("%Y-%m-%d %H:%M:%S"),
            }) for i in range(vector_count)
        }
        docs["old"] = Document(page_content="old", metadata={
            "id": "old", "timestamp": (previous - timedelta(seconds=1)).isoformat(),
        })
        docs["generated"] = Document(page_content="generated", metadata={"autodream_source": True})
        docs["knowledge"] = Document(page_content="knowledge", metadata={"knowledge_source": True})
        db = Mock()
        db.db.get_all_docs.return_value = docs
        stack.enter_context(patch.object(Memory, "get_by_subdir", new=AsyncMock(return_value=db)))
        related = stack.enter_context(patch.object(dream, "load_related_vector_memories", new=AsyncMock(return_value=[])))
        sync = stack.enter_context(patch.object(dream, "sync_autodream_vector_memory", new=AsyncMock(
            return_value={"file_count": 0, "doc_count": 0},
            side_effect=RuntimeError("sync failed") if failure == "sync" else None,
        )))
        batches = []
        consolidations = []
        query_sessions = []
        during_run = None

        async def model(system, message, **kwargs):
            nonlocal during_run
            if system == "memory.memories_query.sys.md":
                query_sessions.append(message["message"])
                return message["message"]
            if system == "autodream.consolidate.sys.md":
                consolidations.append(message)
                if failure == "consolidation":
                    return '{"changes": "invalid"}'
                return '{"changes": []}'
            assert system == "autodream.sys.md"
            batches.append(message)
            if len(batches) == 2:
                if failure == "batch":
                    return '[]'
                if failure == "invalid_changes":
                    return '{"changes": "invalid"}'
            during_run = datetime.now(timezone.utc)
            sessions = json.loads(message["recent_sessions"])
            assert related.await_args.kwargs["queries"] == [s["first_prompt"] for s in sessions]
            if len(batches) > 1:
                assert "Batch 1" in message["current_index"]
            return json.dumps({"changes": [{
                "action": "upsert", "path": f"batch-{len(batches)}.md",
                "title": f"Batch {len(batches)}", "content": "Durable fact",
                "source_context_ids": [s["context_id"] for s in sessions],
                "source_memory_ids": [v["id"] for v in json.loads(message["recent_vector_memories"])],
            }]})

        context.return_value.agent0.read_prompt.side_effect = lambda name, **kw: kw if kw else name
        context.return_value.agent0.call_utility_model.side_effect = model
        dream._RUNNING_SUBDIRS.add("default")
        dream._TASKS["default"] = Mock()
        await dream._run_auto_dream("source", None, "", "default")
        stats = dream.load_dream_stats("default")
        calls = context.return_value.agent0.call_utility_model.call_count
        if runs and not stats_write_error:
            assert stats.get("failed_dreams", 0) == int(bool(failure))
            assert stats.get("completed_dreams", 0) == int(not failure)
            assert stats["model_calls"] == calls
            assert stats["input_tokens"] > 0 and stats["output_tokens"] > 0
            assert stats["last_run"]["sessions"] == len(expected_sessions)
            assert stats["last_run"]["duration_seconds"] >= 0
        else:
            assert stats == {}
        state = dream.load_auto_dream_state("default")
        pending = lambda: [s.context_id for s in dream.load_recent_sessions("default", dream.sessions_since(state))]
        if not runs:
            assert not batches and calls == 0
            assert state == initial_state
            context.remove.assert_not_called()
        elif failure:
            assert state["last_dream_at"] == previous.isoformat()
            assert dream.parse_iso_datetime(state["last_attempt_at"]) >= now
            assert errors.call_count == 1
            # Sessions from finished batches stay finished; only the rest is retried.
            assert pending() == (expected_sessions[8:] if failure in ("batch", "invalid_changes") else [])
            if failure == "batch":
                sync.assert_not_awaited()
        else:
            assert errors.call_count == int(stats_write_error), errors.call_args
            seen_sessions = [s["context_id"] for b in batches for s in json.loads(b["recent_sessions"])]
            seen_vectors = [v["id"] for b in batches for v in json.loads(b["recent_vector_memories"])]
            assert seen_sessions == expected_sessions
            assert seen_vectors == expected_vectors
            assert len(query_sessions) == len(expected_sessions)
            assert all(len(json.loads(b["recent_sessions"])) <= 8 for b in batches)
            assert all(len(json.loads(b["recent_vector_memories"])) <= 16 for b in batches)
            assert len(batches) <= dream.MAX_DREAM_BATCHES
            assert state["last_session_count"] == len(expected_sessions)
            assert state["last_recent_vector_count"] == len(expected_vectors)
            assert len(state["last_created_files"]) == len(batches)
            assert len(consolidations) == (1 if len(batches) > 1 else 0)
            checkpoint = dream.parse_iso_datetime(state["last_dream_at"])
            assert now <= checkpoint <= during_run
            assert state["last_attempt_at"] == state["last_dream_at"]
            assert pending() == []
            path = root / "usr/chats/0/chat.json"
            payload = json.loads(path.read_text())
            payload["last_message"] = during_run.isoformat()
            path.write_text(json.dumps(payload))
            assert pending() == ["0"]
            docs["boundary"] = Document(page_content="new", metadata={
                "id": "boundary", "timestamp": checkpoint.strftime("%Y-%m-%d %H:%M:%S"),
            })
            assert [d["id"] for d in await dream.load_recent_vector_memories("default", checkpoint)] == ["boundary"]
        if runs:
            context.remove.assert_called_once()
            # Any attempt, failed or not, holds the next one back for min_hours.
            await dream._run_auto_dream("source", None, "", "default")
            assert context.return_value.agent0.call_utility_model.call_count == calls
        assert "default" not in dream._RUNNING_SUBDIRS
        assert "default" not in dream._TASKS


def check_gates():
    defaults = dream.yaml_helper.loads(
        (Path(__file__).resolve().parents[1] / "default_config.yaml").read_text()
    )
    assert defaults == dream.DEFAULT_SETTINGS
    assert dream.get_setting({"min_hours": "0.5"}, "min_hours") == 0.5
    assert dream.get_setting({"min_hours": -1, "min_sessions": ""}, "min_hours") == 0
    assert dream.get_setting({"min_sessions": ""}, "min_sessions") == defaults["min_sessions"]
    assert dream.get_setting({}, "consolidate_every_n_dreams") == defaults["consolidate_every_n_dreams"]

    now = datetime.now(timezone.utc)
    yesterday = (now - timedelta(days=1)).isoformat()
    user, task = dream.AgentContextType.USER, dream.AgentContextType.TASK
    contexts = [
        SimpleNamespace(type=kind, last_message=now - timedelta(hours=age), scope=scope)
        for kind, age, scope in [
            (user, 1, "default"), (user, 1, "projects/x"), (task, 1, "default"), (user, 30, "default"),
        ]
    ]
    with patch.object(dream.AgentContext, "all", return_value=contexts), patch(
        "plugins._memory.helpers.memory.get_context_memory_subdir", side_effect=lambda c: c.scope
    ):
        assert dream.count_pending_sessions("default", {}) == 2
        assert dream.count_pending_sessions("default", {"last_dream_at": yesterday}) == 1
        assert dream.count_pending_sessions("projects/x", {"last_dream_at": yesterday}) == 1
        assert dream.count_pending_sessions(
            "default", {"last_dream_at": yesterday, "sessions_through": now.isoformat()}
        ) == 0

        def due(state, **config):
            with patch.object(dream, "get_autodream_config", return_value=config), patch.object(
                dream, "load_auto_dream_state", return_value=state
            ):
                return dream.dream_is_due("default", None, "")

        assert due({"last_dream_at": yesterday}, min_hours=2, min_sessions=1)
        assert due({}, min_hours=2, min_sessions=2)
        assert not due({"last_dream_at": yesterday}, min_hours=2, min_sessions=2)
        assert not due({"last_dream_at": yesterday}, min_hours=48, min_sessions=1)
        assert not due({"last_dream_at": yesterday, "last_attempt_at": now.isoformat()}, min_hours=2, min_sessions=1)
        assert due({"last_dream_at": yesterday, "last_attempt_at": now.isoformat()}, min_hours=0, min_sessions=0)
        dream._RUNNING_SUBDIRS.add("default")
        try:
            assert not due({"last_dream_at": yesterday}, min_hours=2, min_sessions=1)
        finally:
            dream._RUNNING_SUBDIRS.discard("default")


async def main():
    for sessions, vectors, failure in [
        (0, 0, None), (1, 0, None), (8, 16, None), (9, 17, None),
        (17, 1, None), (1, 49, None), (30, 60, None), (9, 17, "batch"), (9, 17, "sync"),
        (9, 17, "invalid_changes"), (9, 17, "consolidation"),
    ]:
        await check_coverage(sessions, vectors, failure)
        print(f"PASS sessions={sessions}, vectors={vectors}, failure={failure}")

    await check_coverage(1, 0, stats_write_error=True)
    print("PASS statistics write failure does not change dream completion")

    await check_coverage(2, 0, min_sessions=3)
    await check_coverage(3, 0, attempted=True)
    check_gates()
    print("PASS both gates must pass, attempts back off, and defaults match default_config.yaml")


if __name__ == "__main__":
    asyncio.run(main())

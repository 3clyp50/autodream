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
    review=0, force=False,
):
    with TemporaryDirectory() as directory, ExitStack() as stack:
        root = Path(directory)
        now = datetime.now(timezone.utc)
        previous = now - timedelta(days=1)
        runs = session_count >= (1 if force else min_sessions) and (force or not attempted)
        failed = failure not in (None, "review")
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
            "review_memories_per_dream": review,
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
            history.add_message(False, {"user_message": "Hello!"}).metadata["initial_seed"] = True
            history.add_message(False, {"user_message": f"session-{i}"})
            if i < 2:
                history.add_message(True, "long work " * dream.MAX_SESSION_CHARS)
            path = root / "usr/chats" / str(i) / "chat.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({
                "id": str(i), "type": "user",
                "last_message": (now - timedelta(hours=1) + timedelta(seconds=i)).isoformat(),
                "agents": [{"history": history.serialize()}],
            }))
        docs = {
            str(i): Document(page_content=f"memory-{i}" * (100 if i == 1 else 1), metadata={
                "id": str(i), "area": "fragments" if i else "solutions",
                "timestamp": (now - timedelta(minutes=30) + timedelta(seconds=i)).strftime("%Y-%m-%d %H:%M:%S"),
            }) for i in range(vector_count)
        }
        docs["old"] = Document(page_content="old", metadata={
            "id": "old", "timestamp": (previous - timedelta(seconds=1)).isoformat(),
        })
        docs["generated"] = Document(page_content="generated", metadata={"id": "generated", "autodream_source": True})
        # Chat 0's episodes reach its last message; chat 1's newest episode predates its last turn.
        episode = lambda key, chat, saved, **extra: Document(page_content=key, metadata={
            "id": key, "area": "episodes", "timestamp": saved.isoformat(timespec="seconds"), "chat": chat, **extra,
        })
        docs.update({d.metadata["id"]: d for d in [
            episode("episode-b", "0", now), episode("episode-a", "0", now - timedelta(minutes=50), start="2026-12-02T09:10:00"),
            episode("episode-behind", "1", now - timedelta(hours=2)),
            episode("episode-dreamt", "0", previous - timedelta(hours=1)),
            episode("fold", None, now, level=1),
        ]})
        episode_ids = {"episode-a", "episode-b", "episode-behind", "episode-dreamt", "fold"}
        docs["knowledge"] = Document(page_content="knowledge", metadata={"id": "knowledge", "knowledge_source": True})
        db = Mock()
        db.db.get_all_docs.return_value = docs
        db.db.get_by_ids.side_effect = lambda ids: [docs[i] for i in ids if i in docs]
        db.delete_documents_by_ids = AsyncMock(side_effect=lambda ids: [docs.pop(i) for i in ids])
        stack.enter_context(patch.object(Memory, "get_by_subdir", new=AsyncMock(return_value=db)))
        related = stack.enter_context(patch.object(dream, "load_related_vector_memories", new=AsyncMock(return_value=[])))
        sync = stack.enter_context(patch.object(dream, "sync_autodream_vector_memory", new=AsyncMock(
            return_value={"file_count": 0, "doc_count": 0},
            side_effect=RuntimeError("sync failed") if failure == "sync" else None,
        )))
        batches = []
        reviews = []
        consolidations = []
        query_sessions = []
        during_run = None

        async def model(system, message, **kwargs):
            nonlocal during_run
            if system == "memory.memories_query.sys.md":
                # The seeded greeting is never taken for the user's first prompt.
                assert message["message"].startswith("session-")
                query_sessions.append(message["message"])
                return message["message"]
            if system == "fw.topic_summary.sys.md":
                return "summarized"
            if system == "autodream.consolidate.sys.md":
                consolidations.append(message)
                if failure == "consolidation":
                    return '{"changes": "invalid"}'
                return '{"changes": []}'
            if system == "autodream.review.sys.md":
                reviews.append([item["id"] for item in json.loads(message["memories"])])
                target = "invented" if failure == "review" else "old"
                return json.dumps({"remove": [{"id": target, "reason": "throwaway"}]})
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
        await dream._run_auto_dream("source", None, "", "default", force=force)
        stats = dream.load_dream_stats("default")
        calls = context.return_value.agent0.call_utility_model.call_count
        if runs and not stats_write_error:
            assert stats.get("failed_dreams", 0) == int(failed)
            assert stats.get("completed_dreams", 0) == int(not failed)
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
        elif failed:
            assert state["last_dream_at"] == previous.isoformat()
            assert dream.parse_iso_datetime(state["last_attempt_at"]) >= now
            assert errors.call_count == 1
            # Sessions from finished batches stay finished; only the rest is retried.
            assert pending() == ([] if failure == "consolidation" else expected_sessions[8:])
            # Each finished batch is indexed before the next one starts.
            if failure == "batch":
                assert sync.await_count == 1
        else:
            assert errors.call_count == int(stats_write_error) + int(failure == "review"), errors.call_args
            seen_sessions = [s["context_id"] for b in batches for s in json.loads(b["recent_sessions"])]
            seen_vectors = [v["id"] for b in batches for v in json.loads(b["recent_vector_memories"])]
            assert seen_sessions == expected_sessions
            assert seen_vectors == expected_vectors
            # Episodes stand in for a long chat's summary only when they cover it to the end.
            transcripts = {s["context_id"]: s["transcript"] for b in batches for s in json.loads(b["recent_sessions"])}
            expected_transcripts = {"0": "2026-12-02T09:10:00\nepisode-a\n\n" + docs["episode-b"].metadata["timestamp"] + "\nepisode-b", "1": "summarized"}
            assert {k: v for k, v in transcripts.items() if k in expected_transcripts} == {
                k: v for k, v in expected_transcripts.items() if k in expected_sessions
            }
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
        archive = root / "memory/archive" / dream.RAW_ARCHIVE_FILE
        if review and runs:
            # Cited fragments give way to the file built from them. The solution keeps its steps,
            # and the long fragment stays because the model only saw a shortened copy.
            kept = [i for i in ("0", "1") if i in expected_vectors]
            superseded = [i for i in expected_vectors if i not in kept]
            reviewed_away = [] if failure == "review" else ["old"]
            assert reviews == [[*kept, "old"]]
            assert [json.loads(line)["metadata"]["id"] for line in archive.read_text().splitlines()] == [
                *superseded, *reviewed_away,
            ]
            assert {"generated", "knowledge", *kept} <= set(docs)
            assert not {*superseded, *reviewed_away} & set(docs)
            assert state["last_removed_memories"] == stats["removed_memories"] == len(superseded) + len(reviewed_away)
            assert state["review_cursor"][2] == "old"
            assert "Memory review skipped" in state["last_summary"] or failure != "review"
            assert await dream.remove_raw_memories("default", {"generated": {}, "knowledge": {}, "fold": {}, "episode-a": {}}) == []
        else:
            db.delete_documents_by_ids.assert_not_awaited()
            assert not archive.exists() and not reviews
        assert episode_ids <= set(docs)
        assert await dream.load_episode_digests("default", None) == {}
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


def check_review():
    plan = lambda *items: {"remove": [dict(zip(("id", "reason", "kept"), item)) for item in items]}
    ids = {str(i) for i in range(8)}
    assert dream.validate_review_plan(plan(("1", "duplicate", "2"), ("3", "stale")), ids) == {
        "1": {"reason": "duplicate", "kept": "2"}, "3": {"reason": "stale"},
    }
    # Removals without a surviving copy stop at a quarter of the window; duplicates do not count.
    capped = dream.validate_review_plan(
        plan(("1", "stale"), ("2", "duplicate", "7"), ("3", "throwaway"), ("4", "stale")), ids
    )
    assert list(capped) == ["1", "2", "3"]
    assert dream.validate_review_plan({"remove": []}, ids) == {}
    for bad in [
        [], {"remove": "all"}, plan(("9", "stale")), plan(("1", "obsolete")), plan(("1", "stale"), ("1", "stale")),
        plan(("1", "duplicate")), plan(("1", "duplicate", "9")), plan(("1", "duplicate", "1")),
        plan(("1", "duplicate", "2"), ("2", "duplicate", "1")), plan(("1", "duplicate", "2"), ("2", "stale")),
    ]:
        try:
            dream.validate_review_plan(bad, ids)
        except ValueError:
            continue
        raise AssertionError(f"Accepted invalid review: {bad}")

    doc = lambda key, area, day, **extra: Document(page_content=key, metadata={
        "id": key, "area": area, "timestamp": f"2026-01-{day:02d} 10:00:00", **extra,
    })
    docs = [
        doc("main", "main", 1), doc("frag-new", "fragments", 9), doc("frag-old", "fragments", 2),
        doc("sol-new", "solutions", 8), doc("sol-old", "solutions", 3),
        doc("durable", "main", 1, autodream_source=True), doc("knowledge", "main", 1, knowledge_source=True),
        doc("episode", "episodes", 1),
    ]
    window = lambda cursor, limit: [d.metadata["id"] for d in dream.select_review_window(docs, cursor, limit)]
    assert window(None, 9) == ["sol-old", "sol-new", "frag-old", "frag-new", "main"]
    assert window(None, 2) == ["sol-old", "sol-new"]
    cursor = json.loads(json.dumps(dream.review_key(docs[3].metadata)))
    assert window(cursor, 2) == ["frag-old", "frag-new"]
    assert window(dream.review_key(docs[0].metadata), 2) == ["sol-old", "sol-new"]
    for budget, expected in [(12, ["sol-old"]), (3, ["sol-old"]), (14, ["sol-old", "sol-new"])]:
        with patch.object(dream, "MAX_REVIEW_INPUT_CHARS", budget):
            assert window(None, 9) == expected

    assert dream.split_memory_sections("Title", "About", "") == ["# Title\nAbout"]
    long_section = "## Long\n" + "A sentence that fills the section. " * 80
    sections = dream.split_memory_sections("Title", "About", f"# Title\n\nIntro.\n\n## One\nFirst.\n\n{long_section}")
    assert sections[:2] == ["# Title\nAbout\n\nIntro.", "# Title\nAbout\n\n## One\nFirst."]
    assert len(sections) > 3 and all(s.startswith("# Title\nAbout\n\n") for s in sections)
    assert all(len(s) <= dream.MAX_SECTION_CHARS + len("# Title\nAbout\n\n") for s in sections)
    assert "".join(s.split("\n\n", 1)[1] for s in sections[2:]).count("A sentence") == 80


async def check_related():
    """Related search looks past durable sections and memories the dream already has."""
    hit = lambda key, **extra: Document(page_content=key, metadata={"id": key, **extra})
    db = Mock()
    db.search_similarity_threshold = AsyncMock(return_value=[
        *(hit(f"durable-{i}", autodream_source=True) for i in range(6)), hit("seen"),
        *(hit(f"raw-{i}") for i in range(6)),
    ])
    with patch.object(Memory, "get_by_subdir", new=AsyncMock(return_value=db)):
        found = await dream.load_related_vector_memories("default", ["query"], {"seen"})
    assert [item["id"] for item in found] == [f"raw-{i}" for i in range(dream.RELATED_VECTOR_PER_QUERY)]
    assert db.search_similarity_threshold.await_args.kwargs["limit"] > dream.RELATED_VECTOR_PER_QUERY


async def check_index():
    """Durable files are indexed by section, and a failed file cannot be indexed twice on retry."""
    with TemporaryDirectory() as directory, patch.object(dream, "get_autodream_root", return_value=directory):
        memories = Path(directory) / "memories"
        memories.mkdir()
        for name in ("a.md", "b.md"):
            (memories / name).write_text(f"---\ntitle: {name}\ndescription: About\n---\n\n## One\nFirst.\n\n## Two\nSecond.\n")
        stored = {"legacy": Document(page_content="whole file", metadata={"id": "legacy", "autodream_source": True})}
        fail = ["b.md"]

        async def insert(documents, delete_ids=()):
            if documents[0].metadata["source_file"] in fail:
                raise RuntimeError("embedding unavailable")
            for key in delete_ids:
                del stored[key]
            ids = [f"{documents[0].metadata['source_file']}-{len(stored) + i}" for i in range(len(documents))]
            stored.update(zip(ids, documents))
            return ids

        db = Mock()
        db.db.get_all_docs.return_value = stored
        db.insert_documents = insert
        db.delete_documents_by_ids = AsyncMock(side_effect=lambda ids: [stored.pop(i) for i in ids])
        with patch.object(Memory, "get_by_subdir", new=AsyncMock(return_value=db)):
            try:
                await dream.sync_autodream_vector_memory("default")
            except RuntimeError:
                pass
            else:
                raise AssertionError("Index failure was ignored")
            assert sorted(d.page_content for d in stored.values()) == [
                "# a.md\nAbout\n\n## One\nFirst.", "# a.md\nAbout\n\n## Two\nSecond.",
            ]
            fail.clear()
            assert await dream.sync_autodream_vector_memory("default") == {"file_count": 2, "doc_count": 4}
            assert len(stored) == 4
            (memories / "a.md").write_text("---\ntitle: a.md\ndescription: About\n---\n\n## One\nChanged.\n")
            (memories / "b.md").unlink()
            assert await dream.sync_autodream_vector_memory("default") == {"file_count": 1, "doc_count": 1}
            assert [d.page_content for d in stored.values()] == ["# a.md\nAbout\n\n## One\nChanged."]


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

    await check_coverage(9, 17, review=5)
    await check_coverage(9, 17, "review", review=5)
    await check_coverage(1, 0, review=5)
    check_review()
    await check_index()
    await check_related()
    print("PASS superseded and reviewed memories are archived then removed; files are indexed by section")

    await check_coverage(2, 0, min_sessions=3)
    await check_coverage(3, 0, attempted=True)
    await check_coverage(1, 0, min_sessions=3, attempted=True, force=True)
    await check_coverage(0, 0, force=True)
    check_gates()
    print("PASS both gates must pass, attempts back off, and defaults match default_config.yaml")


if __name__ == "__main__":
    asyncio.run(main())

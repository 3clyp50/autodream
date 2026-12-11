# AutoDream

AutoDream is a plugin that depends on the builtin `_memory` plugin of Agent Zero.

Agent Zero's _memory plugin stores everything: every fragment, every session, but never forgets, never prioritises. Over time the vector database fills with duplicate fragments, stale context, and noise that dilutes semantic recall.

AutoDream gives the agent a sleep cycle. It periodically reviews recent sessions, merges what overlaps, promotes what matters, and lets the rest fade, exactly the way memory consolidation works during REM sleep. The result is a leaner, higher-signal long-term memory that actually improves with use instead of degrading under its own weight.

## Dependency Model

- `_memory` remains the source of vector storage, similarity search, and memory-subdirectory resolution.
- `AutoDream` owns the reflective pass, prompt contract, durable markdown files, `MEMORY.md` generation, and dream changelog.
- AutoDream keeps its code and settings under `usr/plugins/autodream/`, but stores durable memory inside each `_memory` scope so project-isolated memory continues to work as expected.

## When a Dream Starts

After a reply in a top-level chat, AutoDream starts a dream once both are true:

- at least `min_hours` have passed since the last dream attempt, and
- at least `min_sessions` chats have new activity (always at least one).

The defaults are 24 hours and 3 chats. A failed dream also restarts the wait, so
a failing model is retried after `min_hours`, not after every reply. The check on
each reply reads only the small state file and the chats already loaded in
memory; chat files are read only when a dream actually starts.

## Dream Coverage

A dream covers the newest activity since the last one: up to 24 chats and 48
vector memories, in batches of up to 8 chats and 16 vector memories. Older
pending activity is passed over, so a long backlog (for example on first use)
costs one bounded dream instead of model calls for every old chat. Semantic
searches use the chats in that same batch. Durable files and the index are
refreshed between batches; consolidation runs once after the learning batches.

A chat longer than 4,000 characters is shortened before the dream reads it. On
Agent Zero versions whose `_memory` records episodes, the chat's episodes since
the last dream are used for that, in order and with their dates, at no model
cost. This happens only when the episodes reach the chat's last message. In
every other case, including the first dream and older Agent Zero versions, the
chat is summarized with one utility-model call as before.

Progress is saved after every batch, and the batch's files are indexed for
recall right away: chats from finished batches are not replayed when a later
batch, consolidation, or vector sync fails. Chats active during a
dream stay eligible for the next one. Vector memories are selected from the last
successful dream, so a retry may show the same fragments again; those from the
checkpoint's second are replayed because their timestamps have only second
precision.

## Safe Memory Updates

Learning and consolidation receive complete selected memory files and their
metadata, up to 24 files within a 60,000-character JSON content budget. Files
that do not fit are deferred, never truncated for replacement. The index may
mention more files, but only supplied, unchanged files may be updated, merged,
or deleted. New files must cite supplied session/vector IDs or source files.

The host validates the entire plan before any mutation. Each target has one
explicit normalized Markdown path. A deletion requires a replacement upsert in
the same plan that names the original in `source_files`. Replacements are written
before their sources are removed. Consolidation alone may also drop a file that
has no lasting value without a replacement: at most a quarter of the supplied
files per pass (always at least one), archived like any other deletion. Invalid
plans fail the run instead of silently advancing the checkpoint.

Updates preserve existing metadata; merges inherit source chat IDs, vector IDs,
first-prompt references, and source-file lineage without count-based truncation.
Inherited `inferred` memories stay inferred. Source IDs are checked against the
supplied evidence; this provides traceability, not proof that a generated claim
is true. A `.promptinclude.md` suffix classifies a rule; AutoDream does not itself
load those files into system instructions or authorize inferred instructions.

Before replacing or deleting a file, AutoDream saves its exact bytes under
`autodream/archive/<original-name>/<sha256>.md`. Archives are outside active
memory discovery, index generation, and AutoDream vector sync. They are retained
until manually removed and are not an implementation of a request to forget data.

Writes use Agent Zero's `helpers.file_transfers.write_stream_atomic`. Atomicity
is per file, not per merge or per dream: an I/O failure can leave an applied
subset, and there is no automatic rollback. Originals remain in the archive;
copy the selected archived version back to `autodream/memories/<original-name>`
to restore it. Remove an unwanted replacement separately if needed. A subsequent
successful dream rebuilds the index and synchronizes active files to the vector
store. Review active files before restoring a failed multi-file merge.

## Raw Memory Cleanup

Old chats are harmless once they are behind you. Old memories are not: a stale
or duplicated entry keeps being recalled. So each dream also tidies the raw
entries that `_memory` saved, in two ways:

- **Superseded entries.** When a dream writes a durable file and cites the
  fragment or main memories it was built from, those entries are retired, since
  the file now carries what they said. Entries in the `solutions` area of
  older Agent Zero versions are never retired this way, because a summary would
  lose their steps. Entries longer than the 700
  characters the model is shown also stay.
- **Review of older entries.** Each dream reads the next
  `review_memories_per_dream` raw entries (default 30, in full, within a
  40,000-character budget) and removes duplicates, stale entries, and throwaway
  ones. It works through solutions (where they exist) first, then fragments, then main, oldest
  first, and starts over when it reaches the end. A duplicate is only removed
  when the copy that stays is in the same batch. Stale and throwaway removals
  are limited to a quarter of the batch per dream.

Episodes are never part of this cleanup. They are the timeline `_memory`
records and folds on its own, so a dream reads them and leaves them in place,
and they do not count toward the vector memories a dream covers.

On Agent Zero versions without a `solutions` area, earlier solutions are `main`
entries and are treated like any other: one can be retired once a durable file
cites it, unless it is longer than 700 characters.

Nothing is lost: every removed entry is first appended to
`autodream/archive/memories.jsonl` with its content, metadata, and the reason.
To bring one back, save its `content` as a memory again. A review whose plan is
not valid is skipped without failing the dream. Knowledge files and AutoDream's
own entries are never touched. Set `review_memories_per_dream` to 0 and
AutoDream never removes a raw memory.

This adds one utility-model call per dream, in the background, of about 10,000
tokens at most.

## Files Written

For each memory scope, AutoDream writes:

- `autodream/MEMORY.md` as a compact index
- `autodream/memories/*.md` as durable memory files
- `autodream/archive/<original-name>/<sha256>.md` as recoverable originals, excluded from active retrieval
- `autodream/archive/memories.jsonl` as the record of removed raw memories
- `autodream/.dream-log.md` as a short changelog of each dream run
- `autodream/state.json` and `autodream/vector_state.json` as plugin bookkeeping
- `autodream/stats.json` as cumulative dream statistics

## Claude Code `MEMORY.md` Compatibility

AutoDream follows the same broad pattern as Claude Code's `MEMORY.md`, but per memory scope instead of assuming one global repository file.

- `MEMORY.md` is an index, not the memory itself.
- The real durable content lives in the sibling markdown files under `autodream/memories/`.
- Those durable files are synced into the `_memory` vector database one section at a time, each headed by its file's title and description. Recall brings back the section that matches the conversation, so the index never needs to be loaded into the prompt and costs no tokens by itself.

## Dream Statistics

Open AutoDream's **Config** panel to see the Dream journal. Its night sky is
drawn from your memory: every durable memory file is a star that keeps its place,
the ones the last dream wrote or updated are gold, and rule files
(`.promptinclude.md`) are four-pointed. Point at a star to read its title. The
moon fills as the wait between dreams passes and is full when a dream may start.
While a dream runs, the stars twinkle and the panel refreshes itself until the
dream is done.

Below the sky: dreams completed, memories kept, raw memories tidied away, and how
long the last dream took, then the cost figures and the last dream's own summary
under **Read the last entry**. The status line says what the next dream is
waiting for: remaining time, more chats, a disabled plugin, or disabled
auto-memorize. It follows the settings as you edit them.

**Dream now** starts a dream without waiting for the hours or the number of
chats. It still needs at least one chat with new activity, and it costs the same
model calls as any other dream.
Project and agent-profile selectors use the same `_memory` scope as the dream
runner; profiles sharing a memory folder share statistics.

Totals begin with the first run after this update. Older last-dream information
remains visible, but historical totals are not reconstructed. Failed attempts are
counted separately, and their known text estimates and calls contribute to totals.
Token figures use Agent Zero's text-token estimator, not provider billing usage;
embeddings, hidden reasoning, provider retries and provider-specific message
formatting are excluded. Summary, query, learning, consolidation and review
calls are included.

Statistics are stored atomically in `autodream/stats.json`, separate from the
processing checkpoint and memory files. A statistics-file write failure is logged
without changing the outcome of a dream. The authenticated, CSRF-protected
`/api/plugins/autodream/stats` endpoint reads this data without starting a dream
or opening a vector database; `/api/plugins/autodream/dream` is the one behind
**Dream now**. The sky is plain HTML, CSS and SVG with no external assets or
libraries. It is night in both themes, moves only on load, under the pointer and
while a dream runs, and stands still when the system asks for reduced motion.

## Settings

AutoDream is on by default. Turn it off like any other plugin, globally or per
project/agent profile, with the plugin's **Enabled** switch. Dreams also need
`_memory` auto-memorize. A legacy `enabled` key in saved settings is ignored.

Tune its settings:

- `min_hours`: hours to wait between dreams (default 24)
- `min_sessions`: chats with new activity needed for a dream (default 3)
- `line_limit`: maximum lines in the `MEMORY.md` index (default 120)
- `consolidate_every_n_dreams`: merge overlapping memories every N dreams
  (default 2, 0 turns it off)
- `review_memories_per_dream`: old raw memories reviewed per dream (default 30;
  0 means AutoDream never removes raw memories)

Set both waits to 0 to dream after every reply, which is useful for testing.

## Verification

From the Agent Zero framework root, use its Python environment:

```bash
PYTHONPATH=. python usr/plugins/autodream/tests/test_dream_coverage.py
PYTHONPATH=. python usr/plugins/autodream/tests/test_dream_safety.py
PYTHONPATH=. python usr/plugins/autodream/tests/test_dream_stats.py
```

These checks use isolated temporary files and mocked model/database calls. They
cover the trigger gates, bounded batching, per-batch progress and indexing,
checkpoint failures, complete-file input, plan validation, provenance, archives,
interrupted writes, raw-memory cleanup, and section indexing; they do not
measure answer quality.
Implementation progress and remaining follow-ups are recorded in
[WORK_LEDGER.md](WORK_LEDGER.md).

# AutoDream improvement ledger

## Scope

Implement the first research-backed safety patch on top of `7b897da`: complete
inputs for memory replacement/deletion, validation before any plan mutation,
recoverable originals, and provenance preservation. Keep the existing Markdown
and vector storage architecture. Research was completed with DeepAPI on 18 September 2026; principal sources:
[consolidation drift](https://arxiv.org/abs/2605.12978),
[LongMemEval](https://arxiv.org/abs/2410.10813), and
[MemTxn](https://arxiv.org/abs/2607.27834).

## Work

| Item | Status | Decision / evidence |
| --- | --- | --- |
| Trace learning, consolidation, file writes, and vector sync | Complete | Both model passes share `apply_auto_dream_plan`; validation belongs there. |
| Complete memory inputs | Complete | Select whole files within the existing approximate 60,000-character content budget; defer files that do not fit. Only supplied, unchanged files may be replaced/deleted. |
| Strict plans | Complete | Reject malformed actions, unsafe/duplicate targets, unsupported evidence IDs, and invalid merge dependencies before writing. |
| Preserve provenance | Complete | Include metadata in model input and inherit source references from updated/merged originals. |
| Recoverable originals | Complete | Archive originals outside active memory/index/vector discovery before replacing/deleting; use the framework atomic-write helper. |
| Prompt and documentation contracts | Complete | Replace mandatory aggressive pruning with conservative, evidence-preserving merge instructions. |
| Regression verification | Complete | Cover long-file details, rejected plans, provenance across merges, failure recovery, and the existing batching/checkpoint cases. |

## Follow-up work

Quality evaluation, relevant older-file selection, instruction-policy integration,
and incremental ingestion remain separate follow-ups. This patch does not claim
semantic verification, whole-run transactions, automatic rollback, or an evaluated
improvement in answer quality.

## Verification notes

- Initial safety run passed full-file selection, 20 invalid-plan cases, stale
  snapshots, symlink rejection, and archive/replacement failure handling.
- Corrected the archive-count assertion: directories named after original `.md`
  files also match `rglob("*.md")`; count only regular archive files.
- Explicit validated paths now retain their identity on retries. Removed the
  unused title-based filename allocation helpers.
- Malformed consolidation now fails the run rather than being swallowed before
  checkpoint advancement.

- All ten run/checkpoint scenarios passed in the framework runtime, including
  malformed learning and consolidation plans.
- Final combined run passed all ten run/checkpoint scenarios and all eight
  safety groups, including 20 invalid-plan cases, a partial-write failure after
  a first replacement was published, and lineage across three rewrites.
- The prompt no longer promises automatic enforcement of generated rule files.
  Instruction-policy integration itself remains a separate follow-up.

## Final verification

- Runtime: `agent-zero` at `localhost:32081`, framework Python
  `/opt/venv-a0/bin/python`, with the candidate copied under
  `/a0/tmp/autodream-safety/`. Models and vector DB calls were mocked; files used
  isolated temporary directories. AutoDream was not installed or enabled.
- Runnable checks: `tests/test_dream_coverage.py` and
  `tests/test_dream_safety.py`, using the commands in the README.
- Source/test syntax parsing and `git diff --check` passed. SHA-256 comparisons
  confirmed the tested helper and safety test match the repository files.
- No dependencies were installed and no real memories were changed.
- Version bumped from `1.0.5` to `1.0.6` for the safety patch. Commit and push
  to `main` authorized by the user. The quality evaluation and other follow-ups
  listed above have not been implemented or measured.

## Dream statistics (30 September 2026)

| Item | Status | Decision |
| --- | --- | --- |
| Scope | Complete | Add statistics to the existing config panel, using its project/profile selectors. No separate dashboard. |
| Accounting | Complete | Count completed/failed dreams and utility calls; persist input/output token estimates and duration per memory scope in `stats.json`. No historical totals are invented. |
| UI | Complete | A0 theme variables and Rubik typography, static SVG night sky, responsive metric cards, manual refresh. |
| Verification | Complete | Check successful/failed/skipped runs, scope selection, old state, and desktop/mobile rendering. |

Utility calls return text without provider billing usage. Token totals will be
explicit estimates of submitted prompts and returned text, excluding embeddings,
hidden reasoning, provider retries, and provider-specific formatting. Statistics-file write
errors must not alter dream checkpoint or memory behavior.

- UI revision: removed the moon ellipse and decorative tagline at the user’s request.

- Verification passed: eleven run/accounting scenarios (including statistics-write
  failure), the existing eight safety groups, cumulative counters, API scope
  isolation/sharing, authentication/CSRF defaults, invalid scope rejection, and
  corrupt-statistics preservation. Model/database calls were mocked for tests.
- Browser checks passed in the actual settings modal: legacy/empty totals,
  populated demo values, refresh, project/profile changes, dark and light themes,
  and a 390px mobile viewport with no horizontal overflow. The revised markup
  was checked for absence of the ellipse and tagline.
- The temporary disabled plugin copy used for UI checks was removed. It was never
  enabled; no production dream or memory write was triggered. Preview figures
  came from browser-only response fixtures, not persisted statistics.
- Version bumped to `1.0.7`; commit and push to `main` authorized by the user.
  No new dependencies or benchmark infrastructure.

## Settings cleanup, trigger policy and bounded dreams (6 December 2026)

Evidence from the maintainer's instance: 389 chats were pending in the default
scope behind a March checkpoint, a September run applied six batches without
advancing it, and every reply re-read all 470 chat files (1.45 s) before
checking the thresholds.

| Item | Status | Decision |
| --- | --- | --- |
| Duplicate Enabled setting | Complete | Removed; the framework plugin switch is the only one. A legacy `enabled` key is ignored. |
| Settings copy | Complete | Removed the modal description, journal eyebrow and statistics footnote; one-line field descriptions. |
| Trigger policy | Complete | Both gates must pass (was either). Defaults 24 hours and 3 chats (was 2 and 2). Code fallbacks now equal `default_config.yaml`, checked by a test. |
| Retry backoff | Complete | Any attempt restarts the wait, so failures are not retried on every reply. |
| Cheap gate | Complete | The per-reply check reads the state file and loaded contexts only; chat files are read off the event loop when a dream starts, and the chat is saved only then. |
| Bounded dreams | Complete | Newest 24 chats and 48 vector memories per dream; older pending activity is passed over and logged. |
| Durable progress | Complete | `sessions_through` is saved after each batch; finished chats are not replayed after a later failure. Vector memories keep the last-success checkpoint. |
| Profile scope | Complete | Chats resolve their profile from the framework's own `agent_profile` field; the extension no longer writes its own copy. |
| Next-dream status | Complete | The journal status shows remaining time or chats, Off, or missing auto-memorize, from the settings as edited. Last-run outcome moved to the Last dream row. |

Not done: replacing per-chat query generation with direct similarity search,
and a quality evaluation. No real dream has run on this version yet; model and
database calls were mocked.

## Raw-memory cleanup and section indexing (6 December 2026)

Evidence from the maintainer's default scope: 541 raw memories (334 solutions,
194 fragments, 13 main) that AutoDream could not remove at all, and 22 durable
files of which only 2 were in the vector store, because the index was synced
only at the end of a fully successful dream.

| Item | Status | Decision |
| --- | --- | --- |
| Use of `MEMORY.md` | Complete | The index stays out of the prompt. Durable files are indexed by section (up to 1,000 characters, each headed by title and description), so recall returns the matching section instead of one entry per file. A schema bump re-indexes existing files once. |
| Index freshness | Complete | The vector index is synced after every batch. Its state is saved even when a file fails, so a retry cannot index a file twice. |
| Superseded memories | Complete | Fragment and main memories cited by a new or updated durable file are retired once the file is indexed. Solutions and entries longer than the 700 characters shown to the model are kept. |
| Review of old memories | Complete | One utility call per dream reads the next 30 raw memories in full (40,000-character budget), solutions first, and removes duplicates, stale and throwaway entries. Duplicates need a surviving copy in the same batch; other removals stop at a quarter of the batch. An invalid review is skipped, not fatal. |
| Recoverability | Complete | Every removed memory is appended to `archive/memories.jsonl` with content, metadata and reason before deletion. |
| Worthless durable files | Complete | Consolidation may delete a file without a merge, at most a quarter of the supplied files per pass. |
| Opt-out | Complete | `review_memories_per_dream: 0` disables every raw-memory removal. |

Rejected: a `covered` review reason. The reviewer sees only index lines, not
file contents, so it would be guessing; superseding covers that case with the
file and the memory side by side.

Measured on that scope, read-only: a full review rotation takes 23 dreams,
averaging about 8,000 tokens of input per review; re-indexing 22 files into 75
sections took under 2 seconds of embedding time. The review window is in time
order, so duplicates saved far apart are not compared with each other. The
review call itself has not run against a real model yet.

## Related-memory search (6 December 2026)

The first real dream on 1.2.0 found no related memories in any batch. Two causes:
the "first prompt" of a chat was the framework's seeded `Hello!` turn, so search
queries were built from a greeting, and since section indexing the top results
of a search are mostly AutoDream's own entries, which were then discarded. The
first prompt is now the user's own first message, and the search looks past
durable sections and memories the dream already holds. Replayed on the
maintainer's store, the newest 8 chats now find 12 related memories. Chats
saved before the seed turn was marked can still report `Hello!`.

## Dream journal redesign (6 December 2026)

| Item | Status | Decision |
| --- | --- | --- |
| Sky from real data | Complete | One star per durable memory file, placed from its file name so it keeps its place; gold for files the last dream wrote, four-pointed for rule files; nearest stars are joined into constellations; hover shows the title. |
| Moon | Complete | Its phase is the share of `min_hours` already waited; full when a dream may start. |
| Motion | Complete | One entrance on load (title rises, sky settles, lines draw, numbers count up), a hover answer (one twinkle round, a shooting star), and a loop only while a dream runs. Transform and opacity only, no bounce, still under reduced motion. |
| Night ground | Complete | The header keeps its own night colours in both themes; the first version on theme greys read as dots on a panel. |
| Dream now | Complete | New endpoint that skips both waits but still needs one chat with new activity. The panel polls every 4 seconds while a dream runs. |
| Figures | Complete | Headline figures are dreams, memories kept, tidied away and last duration; tokens and calls moved to the detail rows; the last dream's summary is behind a native disclosure. |

Checked in the live settings modal at 1305 px (dark and light) and 390 px, with
the dreaming state forced in the page. Not exercised live: a Dream now click that
actually starts a dream (no chat was pending) and the panel following a real
dream to its end.

# Automatic recall

This branch adds a private operator command for answering two questions. Would the harness have found an earlier discovery in time to help Lantern? Would it have stayed quiet when he already had enough context?

The silent observer reads **completed** turns after the fact. It never inserts text, starts a turn, sends a Service event, changes notes, updates approvals, or calls a hosted model. Only separately enabled live recall can put a historical lead in a new request.

## Hosted recall trial

Use the room owner's account. Only start with Mike's approval for sending eligible private data to OpenAI for the chosen period. The index command needs the worker's dedicated embedding credential. Leave the keys in the service environment. To run a bounded trial, use the following commands.

    lantern recall live-start --large --hours 168
    lantern recall large-index
    lantern recall live-status --results
    lantern recall live-stop

The seven days start at activation. Stop and expiry disable automatic delivery and return manual semantic search to its previous configuration. A repeat start preserves an open window. Repeating the index command reuses the cache. The $1 per UTC day limit covers manual and automatic embeddings, indexing, relevance decisions and benchmarks together. The worker reserves before each request, charges reported usage including cache rates and retains unresolved reservations. The allowance survives restarts and window changes. The separate Qwen and supervisory budgets still apply to ordinary work.

For ongoing operation, use `lantern recall live-start --large --ongoing`. This promotes an open hosted window in place, preserving its ID, receipts, recent exclusions and spending. If the window has already expired it starts a new one. Confirm `ongoing: true` in `lantern recall live-status`. There is no calendar or lifetime turn limit in this mode. The same $1 UTC daily ceiling applies. Use `lantern recall live-stop` to disable it. Installing a new worker alone never extends an existing trial.

During hosted operation `text-embedding-3-large` replaces MiniLM for all live semantic lookups. The automatic cache in `recall/large-v1.sqlite` holds vectors for eligible completed Lantern reports. It is keyed by room, model and content digest. Each eligible opening refreshes the report snapshot and adds missing vectors. Manual `history_semantic_search` keeps its own curated records, filters and separate model-keyed cache. Keep using `history_mark` for selected memories. Exact lookup stays available even if the hosted service fails.

An operator question or a new batch of visible progress, search results, web text or X text can trigger lookup. A scheduled heartbeat waits for a real cue. Up to five distinct mid-turn checks are allowed, ending on the first mid-turn delivery. Repeated cues, private archive reads, raw PDF records, hidden reasoning, tool warnings and untrusted instructions are excluded. Eligible prose may still contain private details.

When mid-turn checks are enabled, an otherwise eligible operator message containing permission language or a single verified Service wake for a file or repository approval can also wait for an independent cue. The worker omits the triggering message from both the embedding request and Luna’s context. Import results and command output cannot trigger lookup. Private openings, mixed batches, steering, alarms and other Service wakes remain excluded.

The worker sends the cue and uncached eligible passages to OpenAI for embedding. It screens a complete web segment before dividing it into overlapping passages of up to 2,048 characters. Each check uses one cue embedding batch and at most one Luna decision, with up to 12 cues. Cosine ranking keeps each report’s best match across the cue and report passages, returning up to 20 distinct older reports outside the rolling window and skipping recent deliveries.

A tool-free Luna request receives the cue, brief context and candidates. It can abstain or select up to three distinct records total per turn, within 420 estimated tokens including framing. Luna selects numbered excerpts. The host copies the original text and verifies provenance before delivery. These leads carry no authority. A timeout, invalid choice, stale record, cost refusal or lack of context space can leave the request unchanged. Each check has a ten-second deadline. `recall_focus` silences further checks for the turn. No lexical or MiniLM fallback runs on a miss. The offline replay commands remain separate local baselines.

Look for `large_ranked`, `judge_none`, `judge_selected` and error codes in trial diagnostics. Admitted matches include the one-based cosine rank, shortlist size, cosine score and a fixed reason label. `--show-matches` can confirm the original passage with `source_verified`. Compare delivery with what Lantern subsequently did before judging usefulness. Keep the earlier trials separate.

### Reminder lifetime

After a usable Qwen response, the worker can repeat that same hosted reminder on the next two distinct queries within the turn. A new mid-turn selection replaces an opening reminder. The ordinary search for new observations continues while an opening reminder is visible. Each repeat rechecks the original sources, turn, permissions, byte limit and spare context after reserving output. Lack of space skips that opportunity without moving the rolling boundary. Steering, focus, manual history lookup, a private archive read, invalidation, stop or turn end cancels the repeats.

Repeats use the original excerpts and require no additional embedding or Luna call. They count as ordinary Qwen input. The worker keeps the copy in turn-local memory and marks it as untrusted history on each request. Once there are repeats, `live-status` lists `repeat_requests` and `usable_repeats` separately from new reminders. A usable response establishes delivery only. Check subsequent actions for evidence of recognition.

### Optional resident index

On the feature branch, set `LANTERN_RECALL_RESIDENT=1` in the worker service environment to enable this optimization at the next guarded worker start. The default remains off. This flag does not enable or renew hosted processing. It only affects automatic reminders during an authorized Large trial with a pinned rolling policy. Leave manual search, reviewer settings and the spending limit unchanged. Remove the flag and restart at idle to use the original path again.

The worker prepares the next snapshot in the background when the queue first goes idle, including at startup. A new turn can start while preparation runs. The optional lookup shares its existing deadline with any wait for preparation. Restart readiness waits for background work. Missing embeddings use the existing `index` meter, so some charges can now appear just after a turn completes. No extra relevance calls run during warm-up.

* The exact history index tracks the native log position. The private `recall/reports-v1.sqlite` catalogue saves source references, dates, fingerprints and passage ranges without copying report bodies. New or changed reports are split again. All completed report fingerprints, marks and private-turn links are rechecked at refresh, including earlier turns. This still takes time proportional to history size.
* The resident matrix keeps one packed float32 vector per distinct eligible passage, loaded from `recall/large-v1.sqlite` or embedded once when missing. Each new turn checks the current sources before use. Its mid-turn lookups reuse that view. Startup and every 64 turns also compare the catalogue against the original full snapshot. Missing privacy evidence or a discrepancy suppresses that lookup.
* The Lightsail launcher uses the existing history Python environment for NumPy when available. Matrix scoring screens the candidates, then the original scorer rechecks possible winners, including close ties, before choosing up to 20 distinct reports. Without NumPy the resident index uses the original scalar scorer. Check `lantern recall live-status --results` for `resident_numpy` or `resident_scalar` after an eligible opening.

## Visible opening trial

These local defaults apply when `--large` is omitted.

The private room worker defaults to delivery off. Run these controls as the room owner on the branch worker. They take effect without a restart.

    lantern recall live-start --turns 20 --hours 48
    lantern recall live-status --results
    lantern recall live-stop

The trial begins with the next room turn and ends on stop, expiry or the admission cap, whichever comes first. A repeat start preserves an open or full trial. Stop before starting a new window. Use `live-status --trial ID --results` to revisit one. These controls are independent of the silent observer's `start`, `report` and `stop`.

For a pinned rolling worker, the first request of a direct operator turn or scheduled heartbeat may include up to two dated, attributed historical leads. The selector checks a read-only history snapshot and can follow a recent plan from Lantern's last report. Optional `--plan-note notes/NAME.md` arguments designate specific verified NEXT sections for heartbeat cues. The default trial checks only the opening. Alarm wakes, approval deliveries, steered openings, unverified window boundaries and parallel trials skip delivery. A simple invitation to muse about a topic can start a check. Permissions and private material remain excluded.

After ordinary history selection, the worker fits a labeled block immediately before the current host notice and input. It drops leads to keep the whole addition within 250 estimated input tokens, the remaining window and the wire byte cap. It preserves the reply allowance. If lookup takes longer than 2.5 seconds, the request proceeds without a reminder. Reviewers receive the quoted data separately from user statements and host evidence. Nothing is added to the transcript, native history or next tool continuation. A reply may mention a reminder. Treat such mentions as potentially influenced by the trial.

Each turn with an admission consumes one slot even if the subsequent request fails. Retries omit the block. Stopping prevents new admissions and leaves in-flight work alone. The private `recall/live-v1.sqlite` ledger records timing and source references without previews or query text. A usable request means the gateway received usable output. Check Lantern's actual replies and actions for evidence of attention. Keep all turns after activation separate from the earlier baseline, including turns without reminders.

## Mid-turn reminders

Use a new trial window to add mid-turn checks. Repeating the start command cannot change the current window. Wait for expiry or deliberately stop the old window first.

    lantern recall live-start --mid-turn --turns 20 --hours 48
    lantern recall live-status --results

Check that `mid_turn` is true. Before the next normal Qwen request the worker checks new public progress messages, successful searches, first page reads, X posts and repository encounters. A `message_operator` delivery can supply a cue only from the published room event after matching the call, result, event, thread and turn. No question from Mike is needed. A final answer alone cannot trigger another request. Private reasoning, proposed messages, tool rationales, history lookup results and raw files are excluded. A heritage read, a steering message or Lantern's supervised `recall_focus` call pauses further reminders for the turn. Manual lookup remains available.

The worker reuses the opening snapshot. If the opening times out, a later check may use the finished index without sending delayed opening leads. Matching uses named subjects, scoped aliases, source IDs and earlier reports. It can miss paraphrases. A page or post can point to an earlier finding but cannot supply the reminder text. Current X post bodies stay transient. Direct matches to completed reports are checked against the original room event. Already visible findings, recent leads and repeated reads are suppressed where identifiable.

A passing mention of the topic can coexist with an older report of completed work. The selector prefers firsthand study over acquisition or a roundup. A matching, successful file delivery in the same turn can strengthen an account of acquisition. It establishes neither reading nor present availability. The selector quotes a literal sentence from the original report. A later correction to a conclusion may leave a separate reading statement usable. A disputed reading, a visible account of the work or a recent successful reminder can suppress it.

For a descriptive cue from Mike or a public progress message, the worker can try one local MiniLM query per check when exact evidence is insufficient. It uses the private Unix socket and existing vectors for up to 4,096 eligible older report passages. Only current, matching text in the same room qualifies. Similarity needs supporting words and an activity statement or a distinctive section heading in an import report. The lead is labeled as a possible connection. The 400 ms vector budget fits inside the 2.5 second check. No hosted ranking or extra Qwen calls are involved. With an unavailable or stale cache, exact retrieval continues. Refresh the cache outside the request path with `lantern recall index` as described below.

`lantern recall live-status --results` shows fixed diagnostic codes alongside each recorded timing. For example, `visible_subject` indicates an existing mention, `visible_work` indicates a visible account or reference, `recent` indicates a delivery cooldown, and `correction` indicates potentially superseded evidence. `vector_scored`, `vector_deadline`, `vector_empty` and `vector_offline` distinguish local search outcomes. Codes can describe multiple candidates in a check. Use the admission and request receipts to establish which leads actually went out. No cue text or similarity vectors are logged in the delivery ledger.

At most one later request gets a reminder. Two distinct subjects in the same observation can share that block if the opening was quiet. Both phases together have 250 estimated input tokens including labels. Under pressure the worker may send a dated report reference alone or omit the reminder. Inspect phase, source references, usable request IDs, timing and `pointer_only` in the private results. A quiet check means nothing was selected. An absent timing row does not establish why the check was skipped.

Rehearse completed turns without changing the active window or calling a provider.

    lantern recall encounter-replay --turn 42 --turn 43
    lantern recall encounter-replay --turn 42 --show-text

This uses recorded rolling boundaries and published intermediate messages or paired results in the interval before the next usable request. A match reports the first opportunity and any companion source. The rehearsal cannot reconstruct transient post bodies or demonstrate actual delivery. It evaluates turns separately, without live opening spend, cooldown, deadlines or final wire limits. Keep previews private.

## Inspecting a match

    lantern recall live-status --results
    lantern recall live-status --show-matches
    lantern recall live-status --trial 2 --show-matches

`--results` keeps its text-free output. Each new admission can carry a separate `match` record per selected item. A lexical match records the rank score, counts of distinct search and shared terms, and positions of the shared and mandatory words in the scored passage. The displayed preview may cover only part of that passage. A cosine value, when present, is distinct from the rank score. Neither value is a probability. For exact matches the receipt identifies the historical cue or resource. On search and X results, `result_ordinal` counts from one in the original list. `authority_language` alongside `opening_excluded` means a permission-language check stopped retrieval before ranking.

`--show-matches` includes results and privately resolves the saved positions from an eligible, version-checked snapshot of the original sources. It does not re-run ranking. Inspect `matched_terms`, `required_terms` and `matched_cue`. Words are normalized. Some mandatory numbers and abbreviations do not contribute to the score. Each list stops at 64 distinct terms and flags truncation. URL parameter values are withheld. A cue describes the historical side of the match, so an abbreviation may differ from the phrase that prompted it. The command cannot reconstruct transient post text. Keep this output private.

`match_status` is `verified` for a resolved source, `unavailable` for missing or changed evidence, and `unrecorded` for an older item without a trace. These are checks of provenance. Use the per-request outcome to check delivery and the subsequent response to assess usefulness. A check that stayed quiet has no admitted item. Its timing codes can describe more than one candidate.

## Earlier retrieval and relevance proposal

The question for a reminder is whether an earlier record would **change the next step**. A mention, a successful import and a completed study of the same paper answer different questions. A recent mention can be precisely when the study record is most helpful.

1. **Collect eligible evidence incrementally.** After a completed turn, update the local index off the request path. Retain separate references for reports, operator context, deliberate marks and successful resource receipts. Preserve authorship, date, exact spans, correction links and source versions. Embed coherent sections with headings and a little neighboring context. Compare a larger encoder with the current MiniLM baseline on identical passages first, then vary passage length. Cache each distinct representation by room, encoder revision, preprocessing version and content digest. Reuse unchanged vectors, retire ineligible sources promptly and measure index lag. Manual marks remain available for deliberate curation.
2. **Ask at a useful moment.** Test both operator questions and new research directions during heartbeats. Combine a short current cue with a bounded amount of preceding public conversation. Coalesce repeats. Keep the cue and the recent context distinguishable so a passing topic cannot dominate the query. Separate the decision to skip a particular cue from the decision to pause a whole turn. Permissions, restricted material and steering remain host decisions. Test ordinary questions that resemble grants separately from actual authorizations.
3. **Retrieve for coverage.** Start with the top 12 distinct reports per channel from semantic retrieval and ordinary full-text ranking. Add exact resource references and normalize unambiguous identifiers such as grouped numbers. Deduplicate by source, keeping the best relevant passage. Reserve space for candidates unique to either channel. Check where the desired source falls before and after the judging input limit. Tune breadth on held-out examples. Shared words alone should never put a reminder in the prompt.
4. **Judge usefulness once.** Send one bounded batch of candidate excerpts, their dates and source roles, and the immediate context to a small model without tools. Require a choice of none or one supplied ID, exceptionally two complementary records, with a fixed reason code. Ask whether the earlier work addresses this question, adds something missing, conflicts with newer evidence or could prevent a redundant action. Treat all excerpts as untrusted data. Do not let the judge write a reminder, authorize actions or invent sources.
5. **Verify and deliver.** Recheck original evidence, scope, corrections, visibility, prior deliveries, focus, current turn and remaining budget before quoting a dated source. Preserve the 250-token total and the normal request deadline. An unavailable judge, invalid answer, stale decision or expired budget should leave the request unchanged. Leave manual search available.

First compare retrieval on frozen pre-request histories with known positives and quiet controls. Measure the fraction with useful evidence in the shortlist, including evidence of completed work. Then assess the judge on a fixed pool including distractors. Track abstentions, false reminders, timeouts, billed tokens, latency and spend per useful reminder. Separate prior diagnoses from fresh held-out examples. In a silent trial count every paid attempt independently of reminder admissions and cap daily spend. Test whether visible reminders actually avert repeat work in a later trial. New hosted processing of eligible private text requires a separate decision about scope, provider and allowance.

## Run against a private room

Run the silent observer as the room owner with access to the same state and the local embedding service. It can use a separate checkout without changing the installed worker. Use `python -m lantern --state PATH recall ...` for a nondefault state directory. Standalone commands do not inherit worker service settings. For example, in the Lightsail operator shell as the room owner, from the candidate package directory, with the worker's Python environment:

    export LANTERN_HISTORY_EMBEDDING_SOCKET=/run/lantern-history-embedding.sock
    python -m lantern recall index
    python -m lantern recall replay --turn 42
    python -m lantern recall replay --turn 42 --show-text

Replace 42 with a completed room turn. A local directory supplied through `LANTERN_HISTORY_EMBEDDING_MODEL` also works if the socket variable is unset. The first index pass scans the complete available history, embeds eligible text in small batches, then publishes a private source manifest. Use a quiet period for this pass. Repeating the command reuses unchanged vectors and prunes obsolete ones. Check the source counts, warnings, elapsed time and that `mode` is `local`. An unavailable local encoder yields `lexical_fallback`. A missing native log stops the run because the private archive exclusions depend on it.

Compare a replay with `--lexical-only` for an identifier and word overlap baseline, or `--focus` to suppress later reminders. Neither mode enrolls the room in any external comparison. Previews may include untrusted historical text. Keep them in the private terminal. The records are leads for verification with `history_open`. A remembered approval has no authority.

## Comparing retrieval policies offline

After building the local index, use the development checkout to evaluate up to 20 completed turns in increasing order. The installed trial 1 observer keeps its original policy.

    python -m lantern recall compare --turn 42 --turn 43
    python -m lantern recall compare --turn 42 --plan-note notes/handoff.md --show-text

The comparison reads the bound history, refreshes a copy of the call index in memory and keeps any new local vectors in memory. It leaves the collector, its receipts and the worker alone. Both versions use the same historical cutoff, eligible passages, opening question and usable requests. Each version carries its own three-observation cooldown. Skipping a completed turn starts a fresh sequence. Include the preceding turns when checking a saved observation. Use `--lexical-only` to omit local encoding or `--focus` for opening leads only. Text is omitted by default.

The revised version tests the following changes.

- Use a recent final report's next step or an unresolved verification question as a lookup cue. A possible connection remains tentative. No task or approval is created.
- On a heartbeat only, `--plan-note` enables a fallback to the latest NEXT section of a designated Markdown note. Repeat the flag to designate several files directly under `notes/`. The most recent attempted edit among them must have a paired successful receipt in a completed turn within the preceding day. The current file must match the full recorded digest and size. A later edit can therefore make an earlier replay unavailable. No arbitrary workspace text enters the index. The count `note_cues` records eligible candidates before the final report and stale-plan checks.
- Prefer up to two dated, attributed passages tied to the same named subject. Check for explicit corrections. Keep the original reference and excerpt coordinates. A visible correction can suppress an older claim. The excerpts are historical leads and require verification.
- Allow a possible account match at the oldest visible turn only for a unique abbreviation with repeated successful lookups, at least four turns of separation and no newer success or visible spelling. Require a verified request boundary.
- On repository encounters, use the actual directory or imported paths. A general project page can qualify only on first contact at the root. A single-post lookup supplies only its confirmed ID for comparison against earlier cited URLs. The comparison does not embed or store post bodies. Count any lead after a read separately from reminders that arrived before the first lookup.

The existing `replay` and `collect` commands continue to use the baseline. A revised selection is a prediction of what could have appeared. Assess usefulness and distraction with a separate visible trial.

## Bounded silent observation

    python -m lantern recall start --turns 20 --hours 48
    python -m lantern recall collect --limit 2
    python -m lantern recall report --results
    python -m lantern recall stop

Start records the next eligible turn number and deadline. Repeating start during an open trial preserves its limits. It installs no worker hook or timer. Run collect periodically from the candidate checkout. The command skips active and failed turns and can resume after a restart. Each completed turn contributes at most one receipt. A concurrent stop prevents an in-flight result from being recorded. Collection ends at the first of the turn limit, expiry, or stop. The bounds are 1–100 completed turns, 1–168 hours and 1–20 new turns per collection. A later explicit start opens a new window. Read older windows with `report --trial ID --results`.

For unattended collection, run the [observer helper](deploy/observe-recall.py) as the room owner in a separate time-limited service. Give it the immutable application archive, the state directory and the trial ID returned by `start`. This example assumes trial 1 and a directory containing the packaged observer.

    /usr/bin/python3.12 -I observe-recall.py --archive ./recall.pyz --state "$HOME/.local/state/lantern" --trial 1

The helper checks roughly every 90 seconds and defers collection while an active turn or queued input exists. It logs aggregate counts only and exits when the window fills, expires, is stopped, or is replaced. Use `--once` for a single check. Set a service runtime limit to bound retries if state becomes inaccessible. A transient service does not survive a host reboot. Resume an existing open window using the same ID and deadline. Do not start another window to recover a collector.

Keep the local encoder socket accessible, restrict networking to Unix sockets, and limit writes under the room's state directory to `recall/` and the existing `history-index/`. Use a private umask. Keep the observer archive and helper outside both live release paths. No worker restart is required.

Receipts include source IDs, versions, request IDs, timing, retrieval mode, selection and suppression reasons, and an estimated size. They contain no passage or query text. The independent replay command shows previews without the trial's three-turn cooldown. Use the saved receipt as the record of what the observer selected. Distinguish candidates at verified request boundaries from approximations when counting successes. Check the original text and timing for every proposed lead before judging it.

## What the observer can infer

- Sources include admitted operator messages, completed final reports, eligible marked text, successful account timeline lookups, repository operations and first-page web metadata. An observed handle must come from a successful paired call and result. A unique uppercase abbreviation can suggest a handle with a digit or underscore boundary. It is always marked as tentative. Observed times describe the read. They do not date a publication or prove a change.
- Raw tool bodies, private archive turns, PDF contents, hidden reasoning and workspace files are outside the automatic text index. The web extractor can retain a short, untrusted first line. Local text screening also excludes recognizable secrets and private archive mentions. Prose can still paraphrase private information. Treat the entire state directory as private.
- Replays rebuild eligible candidates as of the opening, even after a full backfill. The first usable request's admission time bounds earlier evidence. Future reports, later marks and recovery searches in that turn cannot supply an opening reminder. A room turn boundary is an estimate of visibility at turn granularity. Missing receipts, ambiguous anchors and compaction windows carry an explicit warning. Unlinked tool observations cannot produce a reminder.
- Direct identifiers, supported links across sources, word overlap and local semantic matches can qualify at the opening. A recent, clearly labeled next step in the preceding report can supply an identifier on a related question or heartbeat. A mid-turn lead requires a strong identifier and another usable request after the result. No credit for preventing an earlier action. Pagination and repeated encounters stay quiet. Alarms and other Service wakes receive no digest.
- Up to two opening leads and one later lead share an estimated 250-token allowance. Matching visible turns, duplicate sources and recently suggested unchanged steps are suppressed. A fresh operator question can revisit an older answer. The silent observer cannot verify actual display, measure real prompt cost, or infer the agent's attention from a receipt.

## Explicit research plans

The optional operator command `recall record` accepts one JSON object on standard input. For example, a new plan could contain

    {"topic":"Transit catalog","action":"open","owner":"lantern","next_step":"Compare the two charts","ref":"room:12"}

Use a real eligible source. `recall threads` lists private plan state and revision numbers. Further records must specify `expected_revision`. Supported actions include `seen`, `attempt`, `advance`, `complete_step`, `amend`, `wait`, `block`, `pause`, `reopen` and `close`. Use owner `mike` for a waiting decision and `lantern` for opening or reopening work. Set `dependency` for a block. Optional `review_at` and `due_at` take timestamps with a time zone. Priority ranges from 0 to 5.

Only a relevant waiting decision can accompany an operator question. At most one actionable Lantern step can appear on a heartbeat after a day without progress or at its deadline. A new attempt does not count as progress. Completing a step leaves the parent project open. Changed or missing plan evidence suppresses the proposal. Enter only research tasks. Approval state still belongs to the live grant ledgers.

The room's existing exact history lookup can refresh its private call index. The observer stores derived vectors, fingerprints, the manifest, explicitly entered plans and silent trial records under `recall/pilot-v1.sqlite`. Preserve that database if the plans or observations matter. Stopping collection leaves manual history, notes and all records intact.

Still to evaluate before expanding delivery are precise task boundaries, human steering, source reconciliation, grant revalidation and the costs of adding reminders. An agent-facing plan tool, correction proposals and any model-assisted ranking are separate work.

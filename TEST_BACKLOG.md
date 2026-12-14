# Deferred acceptance tests

Keep this list with the release. When a test runs, record the date, revision, outcome and a reproducible check. Keep evidence from the private room in the private evaluation notes.

## Public X browsing

- [x] **Credentialed adapter check.** On December 5, 2026 (US Central), the Lightsail candidate at `ef2caf5` searched recent NASA posts, opened a source URL, checked the author, date and conversation root, and navigated direct replies and quotes. The second pages contained distinct IDs. X also returned ordinary reposts on its quote endpoint. Request `exclude=retweets` there and retain the local check of the quoted ID.
- [x] **Links and photos in the room, December 8, 2026.** Mike confirmed the live trial on `1e5240f`, and the saved room history contains a successful `x_view_image` receipt. An independent Lightsail check opened NASA post `2116173868326846654`, expanded its t.co link to the photo permalink and fetched a 680 × 510 image. A two-process test with real Codex and a mock model endpoint verified that the resumed thread received the source reference.
- [x] **Reopen a source in the live room, December 8, 2026.** On `51ad8cf`, Lantern reopened a post from an earlier turn and shared its photo in the room. The later `x_read_post` receipt matched the earlier post ID. The successful `share_image` call used the same post ID and media key as the earlier `x_view_image` call.
- [x] **Account timeline, December 14, 2026.** The Lightsail candidate at `53db8a6` retrieved 30 public quote posts in three pages from one account. The third page resumed a saved cursor in a fresh process and reached December 6. Check the author ID, newest-first order, distinct post IDs, quoted sources and absence of replies and reposts on the default view. The harness estimated $0.19 for the three pages.
- [ ] **Billing reconciliation.** Compare the host’s resource-count estimates with the project’s actual billed usage on X.

## Compaction notices

- [x] **Retrospective search and open.** On November 27, 2026, Lantern reported that it paged through the retrospective notices on release `5293c35` using `history_search` with source `service`, query `compaction`, and no end date. It opened a result with `history_open` and checked both neighboring messages, the original checkpoint time, the later recording time and the retrospective label.
- [ ] **First live notice.** After a natural compaction, search again and open the new `room:` reference. Verify that the conversation shows one timestamped Service entry for that compaction.
- [ ] **Browser indicator.** During a natural compaction with the room open, observe the temporary label above the message box and its disappearance on completion. The browser polls every 1.5 seconds, so a short compaction can finish between polls.

## Semantic history search

- [ ] **File-import permission.** Ask about a previously approved document in natural language using the approved-file-imports filter. Verify that one match identifies the right file and mode. Open the decision and follow its scoped receipt, if present. Compare against the first, unfiltered trial using the same question.

- [ ] During the live local/OpenAI pilot, check the first paired result and its original source references. Review timings separately for new and cached passages. Reconcile OpenAI input-token totals, rate-based cost estimates and incomplete receipts with the provider's usage report for the pilot credential. Grade retrieval quality against original evidence on the held-out questions below.
- [ ] **After semantic search has been live long enough for Lantern to mark useful passages,** test independent discovery with fresh paraphrased questions that omit the historical keywords. Include a question whose answer is absent. Give exact search and exact-plus-semantic search the same clean starting context, eligible history, cutoff and evidence budget. Keep the answer key and earlier test discussions out of both inputs.
- [ ] Score two things separately: whether retrieval returned the original evidence, and whether Lantern used it accurately. Check citations, authorship, timing, scope and acknowledgement of missing data. Compare the calls, latency and cost. The three existing exact-search trials are recorded privately. The third recovered sources after compaction with topic words still present in the checkpoint.
- [ ] After marks have accumulated, try “What did I conclude about …?” on held-out questions. Compare Lantern’s marked conclusions with a sample of completed final reports at the same evidence budget. Check missed conclusions, progress-only turns, copied archive material, index size and query latency before expanding automatic selection. Keep score for this category separately from broader operator-message indexing and reranking.

## Rolling context

- [x] **Development baseline.** On November 28, 2026, verified the running compaction worker and tagged `740488c` as `pre-rolling-context`. Branch work starts at that revision.
- [x] **Offline replay.** Read original native items across checkpoint boundaries and compare maximum-fit with batched scrolling on the same turn openings. Regression tests cover interleaved calls and results, repeated opens after restart, oversized required input, missing or unbalanced history, and the cache-friendly cadence of equal-size turns. Private replay results belong in the operator’s evaluation notes.
- [x] **Isolated gateway rehearsal.** Verify the complete wire request at a turn opening and after a tool result against the original native events. Compare scroll notices, restored cursors and admission receipts across the three fixture arms. Reject an unmatched cutoff before spending.
- [x] **Native checkpoint and return to compaction.** Force a checkpoint, recover its original evidence on a rolling turn, execute a synthetic tool once, verify the outgoing tool continuation, then resume ordinary compaction on the same native thread. Exclude both the checkpoint's replacement history and its saved assistant output using native provenance.
- [x] **Bounded comparison worker.** Run named, frozen text steps in separate ledgers; exercise the offline responder and a simulated provider stream; match costs and outcomes by admission ID. Actual provider sampling remains a separate trial.
- [ ] **Capacity and long sessions.** Calibrate the trial's text and image token allowances against provider input receipts before judging maximum-fit cost. Measure source-scan time on room-size histories and exercise native inputs approaching the gateway's 2 MiB limit. Check controlled recovery when the required active turn is too large.
- [ ] **After the measurement release goes live,** run `lantern context-costs --start-day YYYY-MM-DD --end-day YYYY-MM-DD --calls` and compare a sample of new request IDs with `lantern usage --day YYYY-MM-DD --calls`. Include tool continuations, retries and failures when observed. Check cache and cost coverage and the first natural compaction. Collect the baseline under ordinary use before enabling rolling mode. At the start of rolling development, tag the verified running compaction revision.
- [ ] Count compactions over the measured observation interval and per 100 completed turns. Use request receipts to measure the compaction and subsequent turn costs, then compare with window shifts on matched work.
- [ ] On the development branch, compare maximum-fit and batched scrolling on matched tasks with the same route and output reserve. Check the earliest event, complete tool-call/result pairs, room for large outputs and recovery after restart. Measure cache-read tokens as a share of input tokens, latency, retrieval accuracy and settled cost per completed turn.
- [ ] Rehearse returning to the tagged production release using a copy of the eventual trial room. Verify original references, a new turn and cost reporting. The synthetic mode switch tests the native thread; the deployment rollback remains to be exercised.

## Reviewer follow-up (lower priority)

- [ ] Reproduce a November 28 review in which a restriction on consulting notes during a blind search was applied again after the search results had been reported. Inspect what the reviewer could see about the completed test and the subsequent correction. Check that it can distinguish a premature lookup from a later verification while continuing to enforce the restriction during the blind phase.

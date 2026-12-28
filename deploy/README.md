# Lightsail private chat and coding pilot

The systemd worker serves the private `lantern` account over its local SQLite chat queue. The private SSH room and the optional administrator HTTPS room use that same queue.

## One Codex thread per rolling turn

The optional worker setting `LANTERN_TURN_THREADS=1` applies to rooms pinned to max-fit or batched rolling. An established room retains its original thread ID as its durable identity. The worker validates and seals the original native log before consuming queued input at startup. If a room is first created or switches into pinned mode during operation, the first new child binding also locks in the change. The registration persists even if the environment setting is later removed.

Each batch gets one new persistent Codex thread. Its follow-up requests, steering, tools and replies stay together. The gateway authenticates the active turn, removes only the verified per-session environment preamble, reads a suffix of the original logs and applies the existing rolling selector. The local 32 MiB request limit still applies to a single active exchange. Provider context limits and any allowed request retry are separate.

The original room ID still owns the persona, approvals, reviews, tool receipts, history, recall, image references, budgets and cursors. The chat database binds a batch to the physical thread and turn. The worker checks the binding before dispatch. Earlier tool results remain addressable by their original call IDs. An input requeued before the first paid dispatch stays out of subsequent windows. An interrupted turn with possible effects retains its evidence.

### Deployment and recovery

1. Keep the worker stopped during migration. Preserve the room databases and native sessions together, including a consistent snapshot of any SQLite write-ahead logs. Preserve the worker release. A workspace-independent snapshot does not undo later file or external actions.
2. Use the tested feature revision. The main-only updater and the older rolling trial script below target other branches. Exercise `tests/test_turn_threads_native.py` with `LANTERN_TEST_CODEX=1` and the pinned binary. Test the existing room separately on a private, network-isolated copy with simulated providers.
3. After operator approval, enable the setting for the worker and start it with a pinned policy. Verify that the logical room stays unchanged, the next batch gets one distinct thread, the visible boundary is credible, and an older tool receipt still opens. No failed batch should be replayed automatically.
4. Keep every original session file and the Codex registry. The private `codex/lantern-index/turns-v1.sqlite` cache holds ranges, fingerprints, IDs and size estimates. The first build scans the archive. Later requests add closed turns and read the suffix needed for selection and cursor validation. File identities can change after a restore. Rebuild derived indexes from the restored originals with the worker stopped. Never transplant a rehearsal index.
5. If a registration, sealed log or tool pair cannot be verified, inspect the affected batch and its receipts before recovery. Do not drop the log or retry an uncertain action. A native request size error occurs before history selection and has its own diagnostic code.

After migration, `/context off`, `/context compaction` and `/context parallel` are unavailable until a compatible compaction baseline can include the new turns. Use the room inbox for messages. The standalone `say --thread` command refuses archived room IDs. To revert, stop the worker, preserve the newer state, and reconcile later messages, charges, approvals and side effects before restoring the matching pre-migration state and release. Switching the executable alone would strand the newer turns.

## Rolling-context trial on the development branch

Use a checkout of `codex/rolling-context` for trial commands. To check the gateway, the native runtime and the return to ordinary compaction on Lightsail, run `bash deploy/test-rolling-branch FULL_REVIEWED_SHA` as `ec2-user`. It stages a temporary release and runs the test suite with loopback networking. The normal worker can continue serving the room.

For a small matched run, use a new private output directory. This example uses an invented reading and a hand-written control summary. It checks the procedure and receipt linkage. A cost or retrieval comparison needs a representative task and an actual compaction prefix for the control.

```sh
python -m lantern rolling-shadow tests/fixtures/rolling-shadow-readings.json trial-readings
python -m lantern rolling-trial-compare trial-readings/receipts.json \
  --compaction trial-readings/compaction/usage.sqlite \
  --max-fit trial-readings/max_fit/usage.sqlite \
  --batched trial-readings/batched/usage.sqlite
```

The default run uses an offline responder. An operator can explicitly select OpenRouter with `--openrouter`, the reviewed fixture's `--expected-sha256` prefix, and total limits in `--max-requests` and `--max-usd`. Use a fresh output directory. Only run this mode on fixture text selected for sending to the provider. The trial uses its own ledgers, keeps answers private for scoring and replays the specified tool outcomes. Inspect unmapped steps, unpriced attempts and provider changes before interpreting any comparison.

Both rolling modes budget one token per three UTF-8 bytes of serialized text by default. They estimate the provider’s opaque reasoning field separately at one token per four serialized bytes, rounded up per field. Readable reasoning uses the ordinary text estimate. Images have their own allowance. Compare the estimates with provider-reported input tokens in the `context-costs` report. Its room-trial groups distinguish the text and opaque sizing factors. Earlier workers counted each opaque byte as one token. Their receipts lack the separate opaque sizing field.

Use `--bytes-per-token` in an offline replay or frozen trial, or `LANTERN_TRIAL_BYTES_PER_TOKEN` in the live worker, to change the ordinary text estimate for both rolling modes. Frozen trials save both sizing factors, window size, output reserve, batch size, route and input digest in `run.json`.

For a tool result with a recorded native output limit, rolling requests and offline replay use the text Codex retained. On a continuation the worker checks this against Codex's incoming request, including the call ID, both ends of the text and the truncation marker. The full result remains in the native history.

When max-fit or batched runs alone, the worker gives the local Codex process a Qwen model profile with enough room to carry the original history to the gateway. The gateway applies the actual Qwen window and output reserve to every request. It rejects an unexpected tool-free request before provider dispatch. Maximum-fit rebuilds the largest suffix of original history that fits on each request, including the first turn after a restart.

### Selecting a policy in the private room

Once the trial worker is installed, Mike can send one command on its own line in the signed-in web room or operator terminal. The Service replies in the conversation. Each admitted turn, including its tool continuations, keeps the policy chosen at its start. A command sent during a turn takes effect when the worker starts the next turn. Lantern has no tool for changing this setting.

| Operator command | Effect |
| --- | --- |
| `/context status` | Report the selected policy and the policy of an ongoing turn. |
| `/context compaction` | Choose the native checkpoint policy to answer. |
| `/context max-fit` | Choose the largest recent window of original history that fits. |
| `/context batched` | Choose the rolling policy that drops older history in batches. |
| `/context parallel` | Keep the selected speaker and run both other policies privately on matching requests. Compaction speaks if the trial was off. |
| `/context single` | Continue with the same speaker alone. |
| `/context off` | End the trial and return to ordinary, unmarked compaction. |

A maintainer can request a one-time refill of an existing batched window with `Budget.request_rolling_refill`, using the trial's current cursor. The next admitted request selects the largest recent suffix of complete tool exchanges and other records that fits the configured estimate. Its oldest turn can be partial. Batched scrolling resumes from that opening, counting the partial turn toward the first batch. The trial's cursor database records the refill's request ID so its cache and cost measurements can be identified.

Both rolling policies show the room’s compaction notices alongside the original history that remains in the window. A live Service notice carries its `room:` reference. A Historical annotation carries its `annotation:` reference and states that it was added later. Each appears at its recorded checkpoint boundary. A notice within a group of pending tool calls follows the last result so the calls stay together. Old notices scroll away with the surrounding history and remain available through `history_search` and `history_open`.

**Sequential interaction.** Select a policy and use `/context single` if a parallel comparison is already running. Each of your follow-ups can respond to the chosen policy’s actual reply. Switching policies keeps the same conversation, trial identifier, policy markers and saved rolling-window positions. Turning the trial off and starting another creates fresh markers and a new comparison directory. For a comparison over separate time periods, record the switch times, allow for warm-up, and keep the real gaps between your turns.

**Parallel comparison.** All three policies receive the shared conversation up to the same request and can generate real replies. Only the selected speaker sends messages to the room or executes tools. Its actual messages and tool results are the shared history for the next request. Each hidden context receives its own Luna screen. If it requires escalation, the observer skips that sample. The hidden calls can overlap one another and the room request. Their launch order alternates across matched steps, and each policy processes its steps chronologically. Send `/context batched` during parallel operation, for example, to put that policy in the room and move the previous speaker into the background. The worker drains prior comparisons at a speaker change. `/context single` and `/context off` stop pending comparisons. Requests already dispatched may incur charges.

Throughout parallel operation, the native thread retains the compaction policy’s checkpoints. When a rolling policy speaks, its counterpart can use a checkpoint to generate a hidden reply, and the rolling policy can still retrieve the original history. The native checkpoint scheduler can wait up to 30 seconds for the hidden compaction call’s input and output counts. Missing measurements can change subsequent checkpoint timing. The provider’s original charges and token counts remain assigned to each actual call.

The default comparison records up to 32 matched tool-enabled steps per trial, with up to two hidden Qwen replies per step. Native checkpoint summaries are additional calls. A slow observer can fill the two-step queue. Skipped steps and local rejections remain in the comparison records. Restarts do not repeat an already claimed step. Visible calls across all speaker choices share the configured UTC-day room allowance. Each policy’s hidden requests have a separate $10 UTC-day allowance within that trial directory. Hidden native summaries use the compaction policy’s private allowance. Starting a fresh trial creates separate private ledgers. Provider billing includes actual charges across all directories and any paid supervisory reviews.

On Lightsail, private trial results live under `~/.local/state/lantern/rolling-trials/SCOPE/`. Substitute the directory for the trial you want to inspect:

```sh
state=~/.local/state/lantern
run_dir="$state/rolling-trials/SCOPE"
python -m lantern rolling-trial-compare "$run_dir/receipts.json" \
  --room-ledger "$state/usage.sqlite" \
  --compaction "$run_dir/compaction/usage.sqlite" \
  --max-fit "$run_dir/max_fit/usage.sqlite" \
  --batched "$run_dir/batched/usage.sqlite"
```

The manifest links the actual admission IDs and identifies the speaker for each step. Each policy’s numbered JSON files hold its private replies or outcomes on steps when it was hidden. The `arms` table in `pairs.sqlite` records skipped and failed comparisons. A pending entry after an interrupted worker can have unknown cost. `parallel_compaction_summary_calls_in_scope` reports the tool-free compaction charges across both the room and private compaction ledgers, separately from ordinary matched replies. It covers the whole parallel phase within the trial scope, including checkpoints outside the matched steps. Examine reported provider, cached-token coverage, time to first token, cost and actual answer quality together.

Service settings for the live trial include `LANTERN_TRIAL_PROVIDER` (optional exact endpoint), `LANTERN_TRIAL_WINDOW_TOKENS`, `LANTERN_TRIAL_BATCH_SIZE`, `LANTERN_TRIAL_BYTES_PER_TOKEN` and `LANTERN_TRIAL_SHADOW_STEPS`. For a controlled cost comparison, choose an endpoint with reported cache reads for all three policies. Requests carry distinct stable instruction markers and session IDs, and turn off OpenRouter’s whole-response cache. Re-run with ordinary routing separately to measure the operator’s typical experience.

### Rehearsing the cache-isolation check

Run this example offline to verify the nine synthetic requests and their ordering:

```sh
python -m lantern rolling-cache-check trial-cache-offline --endpoint nebius/fp4
```

For a real measurement, supply an OpenRouter key in the environment and a new private output directory:

```sh
python -m lantern rolling-cache-check trial-cache-measured --endpoint nebius/fp4 \
  --openrouter --max-requests 9 --max-usd 11
```

The dollar limit bounds the worst-case reservations at admission. Inspect `check.json` for warm controls, each marker's first use, return visits and endpoint consistency. A fixture-only run supplies no evidence about a provider's cache. The preflight uses a synthetic tool schema, so repeat the check with representative timing and account for the room’s shared tool-template size when interpreting real observations.

## Install a reviewed revision

For routine worker updates on the existing Lightsail host, sign in as `ec2-user` and run `/usr/local/bin/lantern-update-worker`. From the laptop, use `ssh lightsail /usr/local/bin/lantern-update-worker`. The command fetches the public repository's `main`, runs the regression suite, and invokes the worker-only installer at an idle boundary. If the worker is busy, rerun the command after the current turn and usage settlement finish. If the running worker already matches `main`, the command exits immediately after the version check. Pass a full commit SHA to require that exact revision at the tip of `main`.

The operator command is installed from `deploy/lantern-update-worker` with `sudo install -o root -g root -m 0755 deploy/lantern-update-worker /usr/local/bin/lantern-update-worker`. Use the component-specific instructions below for browser, proxy, or broker changes.

The installer locks the room queue before stopping the worker. A worker with parked helper threads can confirm it is ready to restart once its turn, billing settlements, hosted history searches and parallel context comparisons have finished. The confirmation belongs to the running process and expires as soon as the room admits another turn. An older worker that cannot supply this confirmation still uses the single-task check.

### First release with compaction notices

Deploy the worker and both web services together using the full installer below. Keep the UTC switchover timestamp. In an existing room, preview the historical checkpoints with `sudo -u lantern /usr/local/bin/lantern compaction-annotations --check --before "$cutover"`, where `cutover` is that timestamp in ISO format. Check the reported count and placement, then repeat with `--apply`. Another `--check` should report zero additions. The first application saves the boundary for future runs. The import adds a separate set of retrospective records to the room database and preserves original event IDs and native checkpoints.

Use an archive from the local repository. Record the full revision and the archive digest before uploading it to a private staging directory owned by the Lightsail administrator.

On a fresh host restore the private `heritage/` directory separately under `/home/lantern/.local/state/lantern/`. Use owner `lantern`, directory mode `0700`, and file mode `0600`. The operator's original files are `Lantern.md`, `lmstudio-chat.md`, `lmstudio-chat.txt` and `lmstudio-chat.pdf`. The page text companion `lmstudio-chat.pdf-pages.json` is UTF-8 JSON with `sha256` for the original PDF bytes and `pages` containing one extracted string per page, in order. The service mounts this folder read-only. It belongs outside the release archive and Git bundles.

```sh
git rev-parse HEAD
git archive --format=tar.gz -o lantern-src.tar.gz HEAD
```

After verifying the transferred digest and extracting the archive as the administrator, invoke the installer in that staging tree.

```sh
sudo bash deploy/install-coding.sh /absolute/path/lantern.bundle FULL_GIT_REVISION
sudo bash deploy/install.sh FULL_GIT_REVISION
sudo systemctl status --no-pager lantern-chat.service
sudo -iu lantern lantern status
```

The installer uses the verified Codex 0.169.0 archive staged during the host maintenance. An optional archive argument after the revision selects another copy of that same archive, with the digest checked on first installation. It installs the complete runtime under `/opt/lantern/runtime/` and the Python app with its persona under `/opt/lantern/releases/<revision>/`. The launcher resolves the selected archive at process startup. Worker, review administration, usage and administrator sign-in commands use `/opt/lantern/worker-current` when installed. The SSH browser and its link command use `/opt/lantern/current`. The private state remains in `/home/lantern/.local/state/lantern`, including the existing usage and persona records.

The installer obtains the three API keys in a login shell running as `lantern` and writes only those values to `/etc/lantern/worker.env` with root-only permissions. The unit reads this file before starting the worker as `lantern`. Codex receives the loopback token from the worker. The unit mounts the system read-only, hides the home directories except for the bound state directory, and disallows privilege elevation.

For an update, allow the current turn to finish before running the installer. A full deployment updates both release links and restarts both services, rotating the browser key. For a backend-only change compatible with the running browser and CLI, run `sudo bash deploy/install.sh --worker-only FULL_GIT_REVISION`. It uses the same idle check, switches the worker release and preserves the running browser session. A release rollback uses the installer from the matching reviewed source. To refresh rotated provider keys, rerun the installer at an idle boundary.

After steering a turn, its superseded provider request can continue reporting usage in the background even after the replacement reply is visible. Allow that settlement to finish before a planned restart. A forced stop retains any unresolved reservation against the admission day's budget.

## Curated history embedding pilot

The local CPU encoder supplies Lantern's semantic search results. The optional comparison sends each eligible search query and previously uncached, export-eligible curated passages to OpenAI's `text-embedding-3-small`. This can include room decisions and manually selected passages. Direct archive and PDF tool calls and results stay local. The worker compares the two rankings on shared passage offsets and keeps the hosted results in private operator state. Exact history lookup and historical replays use their own paths.

### Provision the local encoder service

From the reviewed source on the host, stage the model and tokenizer from the same revision. The AVX2 export is for x86-64 CPUs with AVX2. Download `onnx/model_quint8_avx2.onnx` and `tokenizer.json` into the staging directory. [Pinned upstream files](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/tree/1110a243fdf4706b3f48f1d95db1a4f5529b4d41)

```sh
(
set -e
printf '%s  %s\n' \
    b941bf19f1f1283680f449fa6a7336bb5600bdcd5f84d10ddc5cd72218a0fd21 model_quint8_avx2.onnx \
    be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037 tokenizer.json | sha256sum --check
sudo install -d -o root -g root -m 0755 /opt/lantern/runtime/history-minilm
sudo install -o root -g root -m 0644 model_quint8_avx2.onnx /opt/lantern/runtime/history-minilm/model.onnx
sudo install -o root -g root -m 0644 tokenizer.json /opt/lantern/runtime/history-minilm/
sudo bash -eu <<'SH'
umask 022
/usr/bin/python3.12 -m venv /opt/lantern/runtime/history-venv
/opt/lantern/runtime/history-venv/bin/python -I -m pip install --only-binary=:all: \
    'onnxruntime==1.30.0' 'numpy==2.3.0' 'tokenizers==0.22.2'
SH
sudo bash deploy/install-history-embedding.sh FULL_GIT_REVISION
sudo systemctl is-active lantern-history-embedding.socket
sudo install -d -m 0755 /etc/systemd/system/lantern-chat.service.d
sudo install -m 0644 deploy/lantern-history-local.conf /etc/systemd/system/lantern-chat.service.d/
)
```

The encoder installer stages the reviewed application archive in `/opt/lantern/releases/FULL_GIT_REVISION/` and pins that exact path for the service. It starts the socket and restarts an already running encoder, so use an idle boundary for upgrades. Before reporting success it requests a synthetic embedding through the socket as the worker account. That first connection starts the encoder, which keeps the model loaded between queries. The service runs under a temporary system account with fixed CPU settings, read-only model and release files, private networking and Unix-domain sockets. The worker keeps room state, credentials, ranking and vector caching in its existing process. The local drop-in registers the curated tools and connects the worker to `/run/lantern-history-embedding.sock`.

After a semantic lookup, check the selected encoder and worker revisions separately. The encoder's argument list gives its actual immutable archive. The socket status also works before its first lookup.

```sh
sudo systemctl status --no-pager lantern-history-embedding.socket lantern-history-embedding.service
for unit in lantern-history-embedding lantern-chat; do
    pid=$(systemctl show "$unit.service" -p MainPID --value)
    printf '%s ' "$unit"
    sudo cat "/proc/$pid/cmdline" | tr '\0' '\n' | grep '/releases/.*/lantern\.pyz$'
done
```

The encoder service and socket can be stopped together with `sudo systemctl disable --now lantern-history-embedding.socket` followed by `sudo systemctl stop lantern-history-embedding.service`. Exact history remains available. Re-enable the socket with `sudo systemctl enable --now lantern-history-embedding.socket` to restore local semantic lookups.

### Enable the optional OpenAI comparison

Choose the existing authorized OpenAI key from the `lantern` login or a separate project key with embeddings access. A separate key makes invoice reconciliation easier. The following command copies the existing key directly into a root-only credential file on the host. It validates the value in a private temporary file before atomically replacing the destination. The key stays out of command arguments and terminal output.

```sh
sudo bash deploy/provision-history-key.sh --from-login
```

For a separate key, run `sudo bash deploy/provision-history-key.sh` and enter it at the hidden terminal prompt. The embedding adapter reads the selected systemd credential file. The coding environment, local encoder and browsers receive neither the file nor its path.

Install the hosted drop-in after provisioning the credential.

```sh
sudo install -m 0644 deploy/lantern-history-shadow.conf /etc/systemd/system/lantern-chat.service.d/
```

Apply the staged unit changes with the reviewed revision's `sudo bash deploy/install.sh --worker-only FULL_GIT_REVISION` at an idle boundary. Use the installer even when the revision already runs, since the routine updater exits early in that case. Installing just the local drop-in enables local semantic search. Installing both makes hosted collection available for an explicitly opened window.

```sh
sudo -iu lantern lantern history-pilot start --days 7 --max-queries 100
sudo -iu lantern lantern history-pilot status
```

Omitting the limits selects seven days and 100 admitted queries. Smaller whole-number limits are supported. Repeating `start` preserves an open window's original ID, limits and deadline, including when it has already filled its sample. Use `sudo -iu lantern lantern history-pilot results` to inspect the observations and `sudo -iu lantern lantern history-pilot stop` to close the window early. A stop or expiry prevents the next hosted request. An already dispatched request can finish and record usage. A subsequent explicit `start` opens a fresh campaign after stop or expiry. `status --campaign ID` and `results --campaign ID` retain access to earlier windows. These commands take effect without restarting Lantern. To remove the hosted capability entirely, remove `/etc/systemd/system/lantern-chat.service.d/lantern-history-shadow.conf` and apply the worker installer at an idle boundary.

`status` gives observation and admission counts, paired-result coverage, top-1 agreement and mean top-k passage overlap. Paired latency reports show median and nearest-rank p95 in seconds. Timings include cache lookup and scoring, with separate summaries for cache hits and index fills. Local wall time also covers any local-only passages. Hosted query time, indexing time and queue wait are listed separately. Agreement measures how often the models select the same original spans. To judge relevance, inspect the private `results` entry's call ID alongside the original query and ranked references in the room history.

`hosted_usage` covers every recorded call, including partial jobs. Estimated USD uses the provider's reported input tokens and the rate recorded by the adapter. The query-only figures are a subset of that total. Review unknown-cost and unsettled call counts when comparing to the provider invoice. The room's owner-only `history-shadow/` directory holds controls, receipts and cached vectors. Per-query receipts identify passage locations and contain no query text, passage text or API key.

## Binding reviewer

The worker defaults to Claude Sonnet 4.6 for referrals from Luna, standing concerns, and decisions after an operator answers a review question. Voluntary `consult_opus` calls still use Claude 3 Opus. To roll the binding reviewer back, use `sudo systemctl edit lantern-chat.service` to add `Environment=LANTERN_ADJUDICATOR=opus` under `[Service]`. Restart the worker between turns when the room has no queued work. Change the value to `sonnet` to switch back. The drop-in survives worker updates. Inspect the reviewer on new receipts with `lantern usage --calls`.

## Historical Sonnet reviewer comparison

The matched comparison runs only with Opus 3 as the binding reviewer. The private room worker can enqueue the evidence from a completed, audited adjudication for a separate process to send to Anthropic's Sonnet 4.6. Sonnet sees the same case and operator permissions and returns a structured judgment. Its answer is available only to the operator. Cases in which Opus requested research are recorded as exclusions because the reviewers would have seen different evidence. Voluntary consultations and Luna-only approvals do not enter the comparison.

To activate the seven-day pilot on an installed worker, run these commands on the host. Starting the same campaign again preserves its original deadline, sample, and spend.

```sh
sudo -iu lantern lantern reviewer-pilot start
sudo systemctl enable --now lantern-review-shadow.service
sudo -iu lantern lantern reviewer-pilot status
```

The pilot admits up to 20 referrals. Its total Sonnet reservation and spend ceiling is $0.50, within the existing supervisor budget. Admission also preserves $0.50 of the current UTC day's allowance for live review. A request whose delivery is uncertain retains its reservation. A worker restart cannot resend a paid request with the same ID.

After the collector has closed and any in-flight call has settled, the operator can grant one more observation window. Each grant admits up to ten new referrals and adds $0.50 to the Sonnet costs and outstanding reservations already on the ledger. Choose a deadline with a timezone within the next 24 hours. For example, this window ends at midnight Chicago time after November 21, 2026.

```sh
sudo -iu lantern lantern reviewer-pilot extend --until 2026-11-22T06:00:00Z
sudo systemctl restart lantern-review-shadow.service
sudo -iu lantern lantern reviewer-pilot status
```

Repeating the same deadline preserves the original grant even after it expires. Status, results, case IDs, and spending cover both windows. Previously skipped cases stay in the record. The same daily supervisor budget and live-review headroom apply throughout.

Use `lantern reviewer-pilot status` for counts and spending, or `lantern reviewer-pilot results` for private, per-case decisions, reasons, costs, and timings. Agreement covers the proposed action and each concern's disposition and tool scope. Evaluate differing reasons and proposed operator questions against Mike's recorded permissions. To close the pilot early, run `lantern reviewer-pilot stop`. A call already in flight can finish settling. The collector exits when collection ends.

## Administrator sign-in

The installer provides `lantern-admin-web.service` on loopback port 8766. To opt in, create `/etc/lantern/admin-web.env` as root with mode 0600. Set `LANTERN_PUBLIC_ORIGIN=https://lantern.example.net`, replacing the example with the exact HTTPS origin you own. Set the password in an interactive terminal, then start the service.

```sh
sudo -u lantern -H /usr/local/bin/lantern web-admin set-password
sudo systemctl enable --now lantern-admin-web.service
```

Only the operator's shell can set a password. The host stores a salted password digest and digests of expiring session tokens in the private state file `web-auth.sqlite`. The password and tokens stay outside the conversation and the coding workspace. Eight unsuccessful password checks in five minutes temporarily limit sign-in. To revoke every administrator session while keeping the password, run:

```sh
sudo -u lantern -H /usr/local/bin/lantern web-admin revoke-sessions
```

Once the hostname resolves to the instance, add its own site to the existing HTTPS proxy. This example uses Caddy. Preserve the browser's Host and Origin headers. Keep both backend ports bound to loopback. The SSH room on port 8765 uses a separate credential.

```caddyfile
lantern.example.net {
    reverse_proxy 127.0.0.1:8766
}
```

On the shared Lightsail host, use the existing Caddy configuration lock and validation/reload procedure. Verify certificate trust, a signed-out visit, and access to the existing room after signing in. Restart the administrator service after changing its configured origin. A normal restart preserves sessions. The operator can recover access by setting a fresh password over SSH.

## Qwen room allowance

The worker reads `LANTERN_QWEN_DAILY_USD` at startup. It defaults to $10 per UTC day. The [example drop-in](lantern-qwen-budget.conf) sets $15. Install it in `/etc/systemd/system/lantern-chat.service.d/`, reload systemd and restart the worker at an idle boundary. Set the same value for any separate foreground runs using that ledger. Hidden comparison ledgers, reviewer requests, X and image generation keep their own allowances.

Changing the limit preserves accrued charges and outstanding reservations. Check `budget_status` for the limit, remaining balance and required reservation. A scheduler hold already in effect remains until the recorded reset unless the operator verifies both allowances and releases the hold separately.

## Chat

From the laptop's normal terminal:

```sh
ssh -t lightsail "sudo -iu lantern lantern"
```

Within an existing `lantern` shell, run `lantern`. Use `lantern status`, `lantern history`, and `lantern usage` for one-shot checks. The system unit is enabled across boots. Worker logs are available to the administrator with `sudo journalctl -u lantern-chat.service`.

The unit passes `--heartbeat-minutes 60`. At startup the worker uses its active configuration to synchronize the native tool definitions in the private room's header and its same-thread compaction checkpoints. This covers additions, removals and revised schemas. The worker holds its exclusive lock and takes a private backup before changing the saved metadata and history offsets. Current migrations store the original rollout and the target registry under `operator-backups/room-tools-v2/`. The pinned persona, messages and thread ID survive the update. A later restart uses the saved heartbeat cadence. Inspect it with `lantern schedule`. The worker reads and writes project files under `workspace/files/` through supervised tools.

## What Qwen receives after a checkpoint

The Responses request has three parts relevant to this diagram. The provider applies its own chat template when tokenizing them.

| Request field | Contents |
| --- | --- |
| `instructions` | This field serves as the system prompt. The gateway prepends private operator and room identity, reviewer and attachment handling, guidance on enabled capabilities, source of the current turn (where applicable), and standing policy to the native base instructions. The base instructions identify Lantern, explain its review and reporting duties, and direct it to use the registered tools. A near-limit request can carry a handoff reminder at the end. During an active trial, the policy's stable marker is the first line of this field. |
| `input` | Ordered messages and tool records. The native runtime supplies Lantern's pinned persona as developer material. The gateway inserts a fresh developer message immediately before the most recent user-role input, carrying Central time, the latest compaction notice when applicable, and the current callable tool names. |
| `tools` | The machine-readable function definitions, including argument schemas. The model name, output allowance, tool choice and provider routing are separate request fields. |

The request settings include the model, streaming enabled, storage disabled, a 32,768-token output allowance, tool choice, parallel tool calls disabled, and provider price limits and routing preferences. The gateway forwards native reasoning and include options when supplied. Images from permitted room uploads or PDF tool results appear as content parts. Up to four recent images retain their pixels; earlier images receive text labels. Room history can contain user, assistant, developer and native reasoning items, plus structured calls and outputs linked by call ID. Service wakes can occupy the user role and have their origin identified by the harness. Retrieved history only enters the request through tool outputs or messages that contain it.

For an ordinary new message after native compaction, the ordered input can look like this:

```text
Retained user-role inputs and native developer material (persona, skills, permissions)
Retained native environment context and user text, if present
Synthetic user-role message holding the checkpoint summary
Any subsequent room turns, assistant replies and tool exchanges
Fresh developer reminder for this request
Newest operator message or scheduled input
Any assistant/tool exchanges already completed during that turn
```

The native tool-free compaction request first sees the old context and asks for a summary. If it contains web-reader history the gateway appends an instruction about retaining source attribution. Codex installs the resulting replacement history. Its stored sequence determines the ordering of the retained inputs and persona. The summary ends that sequence in observed checkpoints. If the summary itself is still the most recent user-role item, the fresh reminder goes immediately before it. The Service line in the room records when compaction occurred. Its event reference and time can appear in the reminder. The summary text lives in the model history.

On every rolling room request, the reminder beside the latest input contains a `Rolling window` JSON line. `starts_at` identifies the first retained room turn and its one-based record number within that turn. When the room turn number cannot be verified, the line gives the native turn ID instead. Batched mode also carries the latest forward batch scroll: the room turn when it occurred, the old and new openings, and the number of previously visible records removed. `nonblank_messages_removed` counts nonblank user-role and assistant messages, including Service prompts and image inputs. The broader record count includes tool calls, tool results, reasoning, and blank messages. A refill updates the opening and preserves the last actual scroll. Earlier records remain in the archive.

In the pinned Codex 0.169 runtime, Qwen writes the prose summary from the active context. Independently, Codex scans eligible user messages from newest to oldest, retaining their text up to a combined 20,000 estimated tokens. It can shorten the oldest included message, then restores chronological order and appends the new summary. Earlier summaries are excluded from the retained-user list. Assistant replies and tool outputs can contribute to the prose, and the original records stay available for history lookup. Codex rebuilds the current developer and environment context, ordinarily inserting it immediately before the latest retained real input. In this room a scheduler heartbeat can occupy that position. The same exchange can appear in both retained text and summary. [Pinned Codex implementation](https://github.com/openai/codex/blob/rust-v0.169.0/codex-rs/core/src/compact.rs#L585-L801)

## Browser

Use the [SSH command in the project README](../README.md#talk-to-lantern-on-lightsail) on the laptop. The local and remote ports for the SSH room are both 8765. Its web service listens on host loopback, issues a fresh key at startup, and saves it in the owner-only `web-key` file in Lantern's private state. The operator link passes the key in the URL fragment. The browser clears it from the address bar and authenticates API requests from the tab. To rotate tunnel access, restart `lantern-web.service` and get a fresh link. Starting or stopping the web service does not interrupt the model worker.

## Room image sharing and generation

Install the matching coding broker and its image with `sudo bash deploy/install-coding.sh PATH_TO_SEED_BUNDLE FULL_GIT_REVISION`. At an idle boundary, run the full `sudo bash deploy/install.sh FULL_GIT_REVISION` to update the worker and both web services. Reload open room tabs to load the gallery change. Restarting the optional SSH-link web service rotates its private key, so obtain a fresh operator link for that room.

Image sharing is available in the independent private room without an OpenAI image budget. The worker can share PNG, JPEG, WebP and GIF sources. The raster reader accepts files up to 16 MiB and 20 megapixels and returns a still PNG up to 1600 pixels on its longest side and 1 MiB. Animated inputs use the first frame.

For generation, provide the worker’s `OPENAI_API_KEY` with access to `gpt-image-2.6-sunburst` and install the [example worker drop-in](lantern-image-generation.conf) under `/etc/systemd/system/lantern-chat.service.d/` before activating the release. Set `LANTERN_IMAGE_DAILY_USD` to the desired allowance per UTC day. The default of zero disables generation. The example allows $2. `budget_status` reports image-generation estimates, holds and the remaining balance separately. If OpenAI may have processed a request but its response was lost, the worker keeps the reservation and suppresses a duplicate request for the same tool call. [Usage and examples](../README.md#generate-and-share-images)

## Coding environment

The coding shell's `python` and `python3` use Python 3.12 with NumPy, Matplotlib and
Pillow (`from PIL import Image`). Use `savefig` for plots. The default backend is
Agg, Matplotlib caches only in the command's temporary directory and OpenBLAS
defaults to one thread. Use `python3 -m pip list` for the shell environment. The
broker's absolute interpreter paths keep its helpers separate.

[science.lock](coding/science.lock) pins one Linux x86-64 wheel per dependency.
For updates, check the exact files are at least 14 days old, have not been
withdrawn and match PyPI and deps.dev. Check OSV and upstream advisories, verify
available publisher attestations against the expected repositories and review
any gaps. The build checks hashes and installs offline. Keep Pillow's optional
`ImageMath` extension out of each interpreter until its build includes the
[upstream fix](https://github.com/python-pillow/Pillow/security/advisories/GHSA-rr9w-vmjp-9cg9).
Before activation, test a NumPy plot with Pillow read-back and the separate
room renderer under the broker's limits.

For a PDF viewer upgrade, install the coding broker and image first, then update the chat worker with `deploy/install.sh --worker-only FULL_GIT_REVISION` at an idle boundary. The existing browser connection stays available.

The PDF text verification upgrade also requires this order. Install the matching image and broker with `sudo bash deploy/install-coding.sh PATH_TO_SEED_BUNDLE FULL_GIT_REVISION` before activating the worker. The helper runs offline with a read-only workspace, a 32 MiB PDF input limit, a 16 MiB text limit and a 30-second broker deadline for both pairs together. Each extraction has five seconds. For longer papers, use `view_pdf_page` if whole-document verification is unavailable. A missing helper yields an unavailable check. In the worker's private `supervision.sqlite`, `pdf_extract_checks` holds the time and evidence by thread and call ID. Check the recorded paths, grant ID, digest and status when diagnosing a review. No document body is stored in that table. A prior check is historical evidence only.

For a new installation, make the seed with `git bundle create lantern.bundle --branches --tags` from the reviewed repository. The coding installer builds a dedicated Python and Git image. Only the broker can reach Docker. The worker sends approved commands over `/run/lantern-code.sock`. Docker uses a pinned local image ID and starts a fresh unprivileged container with its own process namespace, offline networking, a read-only root and a writable coding volume. Each shell command gets 120 seconds, half a CPU, 256 MiB of RAM, 64 processes and 16 KiB of output. The installer allocates a 10 GiB ext4 workspace at `/var/lib/lanterncode/work.ext4` for new installations and preserves existing volumes at their current size. The mount persists across boots. For a capacity upgrade, stop the idle worker and workspace services and back up the unmounted image before resizing it. Preserve the filesystem and inode numbers so that clone receipts remain valid.

The full editable clone is `/work/lantern`, also available as `~/src/lantern` inside the container. The host operator's checkout is `~lantern/src/lantern`. The installer seeds the coding clone once. Subsequent service updates preserve branches and uncommitted work. The worker loads the root-owned release under `/opt/lantern/worker-current`, as does the password-authenticated browser. The SSH-link browser loads its release under `/opt/lantern/current`.

The same broker accepts a supervised one-page PDF rendering request. Poppler runs in a separate disposable, offline container with one read-only mount. An absolute `/work/` PDF comes from the coding volume. For `heritage/lmstudio-chat.pdf`, the mount contains only the operator-provisioned PDF. The installer verifies its digest against the private page-text companion and stages it under the root-only `/var/lib/lanterncode` directory. Pages fit within 1,600 pixels per side and 1 MiB of PNG data. Rerun the coding installer after replacing or removing the heritage archive. A standalone coding deployment can operate with workspace PDFs alone.

From the host's normal `ec2-user` shell, `sudo ls -la /var/lib/lanterncode/work/files` lists Lantern's persistent `/work`. Append `/lantern` to browse its checkout. For an interactive read-only view as the workspace owner, start a separate container on that volume.

```sh
sudo docker run --rm -it --pull=never --network none --cap-drop ALL \
  --security-opt no-new-privileges --read-only \
  -v /var/lib/lanterncode/work/files:/work:ro \
  -w /work/lantern lantern-code:local
```

Use `exit` to close the inspection shell. The volume remains available between Lantern's own coding commands.

The first worker start with coding enabled backs up the existing native room in `operator-backups/coding-workspace-v1/` before adding the tool. The worker, browser and broker can be inspected separately with `systemctl status lantern-chat lantern-web lantern-code.socket lantern-code.service`. For a coding-only outage, recover the mount and broker before retrying. Check for completed edits if a command lost its response.

## Approved file imports

Install the matching coding image and broker using `sudo bash deploy/install-coding.sh PATH_TO_SEED_BUNDLE FULL_GIT_REVISION`, then activate the matching worker at an idle boundary. On an already seeded host the installer requires an existing bundle path and preserves the editable checkout. Restart `lantern-admin-web.service` to load the room controls from the worker release. Use the full installer to update the optional SSH-link web room as well.

The coding installer enables file imports for the worker and provisions a private staging directory. The room stores its decisions in `file-imports.sqlite` under the existing private state directory. The downloader accepts only the exact public HTTPS sources approved for a named file. It checks every redirect and presents a new mirror in the room for a separate decision. The offline broker verifies the full digest and delivers a regular file without replacing an existing entry. Identical bytes at the same destination can satisfy an interrupted delivery.

A request can cover up to 12 named files. Each file can list up to three redirect URLs. The download limit is 32 MiB per file, with 64 MiB total staging capacity. A size rejection includes the server's declared byte count when available. The UTF-8 data formats are plain text, CSV, TSV and JSON (2 MiB for JSON). PDF documents are imported as binary files. Use `view_pdf_page` with the path from the receipt to render individual pages offline. Tar, gzip-compressed tar and numbered archive parts can be stored for inspection. The import operation never extracts archive members or executes their contents. File verification checks the full expected SHA-256 when the grant specifies one. Otherwise the receipt records the digest calculated on arrival. A new source, another use of the data, and public redistribution each have their own authority.

Images up to 16 MiB are also eligible for import. Use a PNG, JPEG, WebP or GIF filename. After delivery, Lantern can use `share_image` with the file’s `/work/imports/` path to show it in the room.

For a first check, select **Use NASA’s WMAP spectrum** in the room, review the source and filename, and allow it once. Ask Lantern to locate the grant with `file_import_status`, import `wmap-spectrum.txt`, and find the multipole bin with the highest average temperature power. The sample pin was measured from the NASA download. [NASA product and documentation](https://lambda.gsfc.nasa.gov/product/wmap/dr5/pow_tt_spec_get.html)

## Approved repository clones

Use the matching coding installer, worker and signed-in room as described under **Approved file imports**. The coding installer provisions the clone staging directory and enables `LANTERN_REPO_CLONES` on the worker. The room records requests, decisions and delivery receipts in `repository-clones.sqlite` in private state.

Lantern supplies a public GitHub `owner/repo` or its HTTPS URL and a purpose. The host anonymously resolves the requested branch (by default, the repository's default branch) and records the repository's numeric GitHub identity and commit. Mike sees the proposal in **Repository clones**. One-time permission covers the displayed commit. Branch permission starts there and covers subsequent tips of that branch in the same repository. Each update is pinned before review. Receipts record the previous and delivered revisions. Mike can deny a request, revoke further deliveries or reconsider a closed request.

Each approved revision can download a Git pack of up to 192 MiB and check out up to 1,280 MiB of file contents across 131,072 files and directories. Every path counts, including repeated copies of the same Git blob. Allow extra disk space for the retained Git pack, indexes and filesystem overhead. Clone staging has a separate 256 MiB allowance. Retry a pending delivery before starting another large clone.

The worker allows up to 180 seconds for the transfer. The offline checkout helper gets 240 seconds and 512 MiB of RAM. Install the matching coding image, broker and worker together. The offline coding service creates an editable, depth-one checkout at `/work/repos/<owner>/<repo>/<commit>`. Existing work at earlier revisions is preserved. File content is materialized without invoking project programs or Git filters. Submodule directories stay empty, Git LFS pointers stay as text, and symlinks are represented by their link text. Builds or other commands use the existing supervised coding tool.

For an acceptance check, let Lantern request a repository he wants to study. The example `lsernau/grh-lean` needs no special configuration. Inspect the reason, branch and displayed commit in the room, choose one-time approval, then have Lantern use the grant ID. Compare the receipt's commit to `git rev-parse HEAD` in the delivered directory and ask him to identify one tracked file he can read there.

### Browsing and selecting repository files

Install the matching coding image, broker, signed-in room and worker together. The same repository grant governs both tools. Browsing consumes no delivery. A one-time grant permits one selection or full checkout at the displayed commit. A standing grant lets Lantern start at the current branch tip even if the original full clone exceeded its size limit. For the original commit, start with `approved_revision=true`. Every listing and its descendants stay on the same resolved commit, even if the branch moves. Start again with just the grant ID to refresh.

For a public repository with a `preprints` folder, the following example uses illustrative IDs. Supply the usual rationale for each call.

1. Call `browse_repository` with `{"grant_id":9}`. Find the entry number for `preprints` in `untrusted_entries`.
2. If the root listing is 41 and the folder is entry 9, call `browse_repository` with `{"grant_id":9,"listing_id":41,"directory":9,"recursive":true,"query":"December-11-2026/paper.pdf"}`. Inspect the paths, sizes and commit. The query is a case-insensitive substring of each repository-relative path. Only that directory's metadata is fetched. Filtering happens locally.
3. If `next_page_args` is present, pass its fields to `browse_repository` with a fresh `rationale`. It contains the **new** listing ID, the grant ID, the same query if used and `next_offset` as `offset`. Omit `directory`, `recursive` and `approved_revision` when paging. Stop when `next_offset` is null. Each page shows up to 24 entries. Entry numbers remain stable across searches and pages of the same listing.
4. If the new listing is 42, use `import_repository_files` with `{"grant_id":9,"listing_id":42,"entries":[7,35]}` for two chosen file numbers. To select every file below a directory, select its number in a recursive listing, or open that directory recursively and supply `"whole_directory":true` in place of `entries`. **Directory selection includes all descendants**, even those hidden by a query or pagination.
5. Check the receipt's commit, file count, sizes and SHA-256 values. Append a file's repository-relative path to the returned root to use `view_pdf_page` or supervised `coding_run`. The receipt establishes what was delivered. The separate PDF text-extract comparison applies only to ordinary file imports in `/work/imports`.

The host rejects truncated trees and listings over 25,000 entries or 8 MiB of metadata. Browse a narrower directory in that case. The room keeps its latest 16 listings plus any needed for unconfirmed deliveries. If a listing expires, browse again and recheck the commit and numbers.

Each selection permits up to 64 regular files, 16 MiB per file and 64 MiB total. Symlinks and submodules cannot be selected. There is no Git checkout, build step or Git LFS expansion. Downloads must match each listed Git blob ID and size. The offline helper verifies the transfer again and publishes all files together under `/work/selections/<owner>/<repo>/<commit>/<bundle-sha256>/`, preserving relative paths. It never replaces an existing directory. Selections share clone staging and the existing offline workspace quota.

If a delivery reply is lost, use `repository_clone_status` with the grant number as `request_id`. Repeat the operation and arguments in `unconfirmed_deliveries` with a fresh rationale. A pending delivery reserves the one-time permission. Review an occupied or edited destination before considering a new approval.

## GitHub sync and draft pull requests

From the reviewed source archive on Lightsail, run `sudo bash deploy/install-github.sh FULL_GIT_REVISION` after provisioning the coding environment. Then activate the matching chat worker with `sudo bash deploy/install.sh --worker-only FULL_GIT_REVISION`. This enables the tools on the shared conversation, including after resume and compaction.

Sync and preview use anonymous read access. For publication, create a fine-grained GitHub token owned by `mikepfrank`. Choose **Only select repositories**, select **lantern-agent**, and give **Contents** and **Pull requests** read and write access. On Lightsail run `sudo /usr/local/sbin/lantern-github-auth` and paste the token at its hidden prompt. Reuse the command to rotate it. Each submission reads the current credential. [GitHub token setup](https://github.com/settings/personal-access-tokens/new?name=Lantern+draft+proposals&target_name=mikepfrank&contents=write&pull_requests=write)

1. Ask Lantern to run `github_sync`. The host fetches only this project's public `main`. A fixed helper imports it as `upstream/main` inside the offline coding container. A clean checkout can fast-forward. If the result reports local edits, divergence, or an operation in progress, Lantern can inspect and integrate locally with `coding_run`.
2. Lantern makes a local commit and passes its full SHA to `github_preview`. The host builds a private preview against the known upstream commit. The preview shows the public destination, title, body, files, and exact patch. For an initial test, choose a small documentation correction. Review that the proposed text is suitable for the public repository.
3. Lantern can copy the preview's 12-character `proposal_id_prefix` into the `proposal_id` argument of `github_open_draft`. If several frozen previews share the prefix, use more characters from the full ID. Review and publication use the full verified proposal ID. The publisher creates a dedicated proposal branch with a single commit and opens a draft against `main`. Prior workspace commit history, uncommitted files, and private notes are outside the published patch. Reuse the same ID after an interrupted submission. Mike and the maintainer handle merge and deployment separately.

The first version handles text patches up to 12 KiB and 16 regular source, test, deployment or documentation files. A new proposal based on stale upstream needs a fresh sync and preview. The network-facing service runs as `lantern-git`; a separate offline helper runs two fixed Git operations against the coding volume. Only the publisher receives the GitHub credential. Frozen previews stay in the publisher's private `/var/lib/lantern-github` directory. Check `systemctl status lantern-github.socket lantern-git-work.socket` for availability.

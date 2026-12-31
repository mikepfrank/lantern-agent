# Lantern

Lantern is a private browser and terminal chat with Qwen3.8 27B. Each turn runs the Codex CLI app-server with a persistent thread store. A loopback gateway forwards text and operator-attached images to OpenRouter. Lantern can use the Astra chess engine through `chess_analyze` and ask Claude 3 Opus for ethical guidance through `consult_opus`.

## Talk to Lantern on Lightsail

Once the operator has connected a domain to the [HTTPS room](deploy/README.md#administrator-sign-in), bookmark its root address. Enter your administrator password to open the same conversation you see in the terminal. A sign-in lasts up to 30 days and survives a browser or web-service restart. **Sign out** ends access for that browser.

Set or change the password privately from your own terminal. The command prompts twice and revokes previous browser sessions. Choose a password of 15 to 256 characters.

```sh
ssh -t lightsail "sudo -u lantern -H /usr/local/bin/lantern web-admin set-password"
```

The original SSH room is also available. To open it, run the following command on the laptop and leave the terminal open. The `-L` option opens the port forward and `--wait` keeps the SSH session alive. Open the private link printed in that terminal.

```sh
ssh -t -o ExitOnForwardFailure=yes -L 127.0.0.1:8765:127.0.0.1:8765 lightsail "sudo -u lantern -H /usr/local/bin/lantern web-link --wait"
```

The browser and terminal show the same conversation. In the web room, a line such as **Begin turn #487** marks each turn’s opening message or Service wake. If several messages open one turn, they share a single label. Either interface can send a follow-up while Lantern is working. The host handles `/release-concern` in both interfaces. `/help` runs locally in the terminal and goes to Lantern as an ordinary message in the browser.

Use `/context status` in either room interface to see the current policy and any turn already running. Send `/context max-fit` or `/context batched` on its own line to choose a rolling policy. Service confirms the selection for the next turn. It survives a worker restart.

A [room using a new Codex thread per turn](deploy/README.md#one-codex-thread-per-rolling-turn) keeps the same room, its prior context and its searchable history. Its two rolling policies share that archive. The room declines commands that would resume the old thread without the newer history.

In a **single-thread room** you can also select `/context compaction`. Send `/context parallel` to run the other two policies in the background. Starting a comparison from an ordinary room makes compaction the speaker. During a comparison, a speaker change keeps all three policies running. Send `/context single` to continue with the same speaker alone, or `/context off` to end the trial and return to ordinary compaction.

When Lantern replies in max-fit or batched mode, the web room marks the first turn in its most recent model request with a horizontal line. If the window starts partway through that turn, the label gives the first retained record number. The line moves as the window changes. Use **Load earlier messages** to see it if that turn is above the loaded history.

Use **Search messages** beside **Conversation** (the magnifying glass on narrow screens). Press **Enter** to jump to the first match in the loaded messages and again for the next. **Shift+Enter** goes back. The arrows work in either direction. **Escape** clears the search. **Search all history** loads any earlier messages and starts at the oldest match. Matching ignores case and uses visible message text, including Service entries and historical annotations. Search terms stay in the tab. Searching does not send Lantern a message or start a turn.

Choose **Export…** beside **Conversation** to download a Word-compatible `.rtf` file. Select the entire saved conversation or the last *N* days, measured back from when you start the export. The file includes messages and service events in order, with speaker names, local timestamps, formatted replies and embedded image attachments. The browser reads older events automatically and builds the document locally.

Use **+** to select image files or paste a screenshot into the message box. You can combine both methods to attach up to four images to one message. The previews show their send order. Remove any preview before sending, then add a shared caption or send the images on their own. Ordinary text paste works in the same box.

The browser accepts PNG, JPEG and WebP and reduces each image to fit 1 MiB and 1,600 pixels per side. Click a thumbnail in the conversation to see the saved copy. Qwen receives the four most recent images in its current context, including rendered PDF pages. Older uploads remain in chat and can be attached again. Luna receives the pixels during full-context checks. The terminal shows the image dimensions and caption.

To inspect a PDF from either the terminal or browser, tell Lantern which document and page to look at. For example, “Use `view_pdf_page` on page 2 of `heritage/lmstudio-chat.pdf` and describe the two illustrations.” Lantern can also open PDFs saved under its coding volume, such as `/work/diagram.pdf`. The tool counts from page 1 and returns the selected page as an image along with the total page count. PDF pages and chat uploads share the four-image context window. Lantern can request an older PDF page again.

If the forwarding terminal is still connected after a browser service restart, the tunnel is already available. Run `ssh -t lightsail "sudo -u lantern -H /usr/local/bin/lantern web-link"` in a second terminal to print a fresh link for the same tab. If the forwarding terminal closed, use the full command above. Treat the link as a credential.

To use terminal chat directly, run:

```sh
ssh -t lightsail "sudo -iu lantern lantern"
```

Press Enter to send. You can type again while Lantern works. During a multi-step turn, the browser and terminal show each completed reply block as its provider response clears. A later tool call can still be running while you read an earlier update. Reconnecting shows the same saved blocks, including any delivered before an interruption. Lantern can also send a deliberate update with `message_operator`. The worker offers follow-ups to the active Codex turn. A follow-up arriving after that turn closes starts the next turn in the same conversation.

Use `/status` for active and queued work, `/history` for recent messages, and `/quit` to detach. Run the same SSH command to return. In a `lantern` login shell, `lantern send "…"` queues a message without opening the terminal interface, and `lantern usage` shows both daily ledgers. A worker restart preserves the conversation and queued messages. If it stops mid-turn, check the interruption notice and any tool effects before resubmitting.

The [pilot deployment guide](deploy/README.md) covers the private systemd service and operator commands.

### Independent work

Lantern receives the current US Central date and time for greetings and scheduling. Its schedule and budget tools show local times with the CST or CDT abbreviation and UTC offset. Daily spending allowances reset at midnight UTC, which falls at 6 p.m. Central in winter and 7 p.m. in summer.

The Lightsail worker accepts timed wakeups in the same private room. Run `lantern schedule` to see the heartbeat interval, next wake, pending reminders and any budget pause. From a `lantern` login shell, `lantern heartbeat 0` pauses periodic wakes and `lantern heartbeat 60` schedules them hourly. One-time alarms have their own schedule. Lantern can adjust either through supervised tools. The initial hourly setting is applied once, and the first heartbeat is due when the worker becomes idle. Human messages take priority. Missed heartbeats coalesce into one wake after downtime.

Lantern can call `set_provider_route` to select **default** (OpenRouter balances price and performance), **fastest** (higher token throughput), or **cheapest** (lower price) for its next OpenRouter request, including the next request in the same turn. The preference carries over to operator messages, alarms and heartbeats, and survives a worker restart. OpenRouter chooses among eligible endpoints, so different preferences can lead to the same provider. All three share a model, price ceilings and one UTC daily allowance. The default is $10. The [room budget setting](deploy/README.md#qwen-room-allowance) can override it. Lantern can read the current preference in `budget_status` and check the route recorded on a model request with `harness_logs`. The operator can see it in `lantern usage --calls`.

Lantern can list and edit UTF-8 notes and source files under `~/.local/state/lantern/workspace/files/`. The worker separately provides read-only access to the private heritage archive.

- Use `workspace_append` to add the supplied text to the end of an existing file. Include any desired newline in `text`. The optional `expected_suffix` checks that the file still ends with the supplied text.
- Use `workspace_replace` for a correction. Supply the exact text in `find` and the new text in `replace`. An empty replacement deletes the match. If the text is missing or occurs more than once, the file stays intact. A longer anchor can distinguish two similar entries.
- Use `workspace_write` to create a file or replace it in full. A full replacement requires `expected_sha256`. Append and exact replacement also accept this optional guard when an edit depends on a specific revision.

An edit can grow a text file to 128 KiB. Each text argument may contain up to 32,768 characters.

On Lightsail, `coding_run` starts a fresh offline container for each reviewed shell command. Python, Git, and Lantern's full editable project checkout are available in `/work/lantern`. Files and local commits under `/work` persist. Dedicated tools can sync upstream, preview a committed patch privately, and submit the reviewed patch as a public draft pull request. GitHub credentials stay with the host publisher. Mike and the maintainer review changes before merge and deployment. See the [GitHub setup and test procedure](deploy/README.md#github-sync-and-draft-pull-requests).

To give Lantern a dataset, open **File imports → Add files** in the private room. Name a project and collection, enter the files, then choose **Review request**. **Allow once** authorizes one delivery of each listed file, including recovery after an interrupted transfer. **Allow standing** allows future transfers of those same files. **Revoke** stops future deliveries. Existing workspace copies remain available. The NASA WMAP example fills in a real scientific dataset and its independently measured checksum for review.

Lantern can also propose a group with `request_file_import`, check the room decision with `file_import_status`, and call `import_file` with the grant ID and filename. Each receipt records the requested URL, final URL, full SHA-256, byte count and path under `/work/imports`. Lantern can analyze data with offline Python or read an approved PDF up to 32 MiB by passing the receipt path and a one-based page number to `view_pdf_page`. A receipt from a previous delivery records what was saved at that time. [Import limits and deployment](deploy/README.md#approved-file-imports)

Lantern can independently choose a public GitHub repository and use `request_repository_clone` to submit its name, an optional branch and a reason for studying it. **Repository clones** in the signed-in room shows the exact commit. Mike can approve that revision once, allow updates to the same branch, or deny the request. Lantern checks `repository_clone_status` for the numeric grant ID. A one-time grant allows browsing and one delivery, either a selection or a full checkout.

For a large repository, use `browse_repository` to list folders, search paths and see sizes. Use `import_repository_files` with the listing ID and entry numbers to fetch only the files or folders of interest. The returned path under `/work/selections` contains their original relative paths. Use `view_pdf_page` to read a selected paper. For a full editable Git checkout, use `clone_repository` and the returned path under `/work/repos`. [Limits and examples](deploy/README.md#approved-repository-clones)

Approving a file import or repository clone in the sidebar posts a **Service** message in chat with the grant ID, approved items and scope. The message queues a turn for Lantern, including when heartbeats are paused. If Lantern is busy, it can respond after the current turn finishes.

When a single Qwen request in the current thread reports at least 180,000 input and output tokens combined, the worker reminds Lantern to update its handoff on the next request where it can write files. Lantern can use its existing handoff or `notes/handoff.md` and skip the write if the notes are current. Codex still controls when compaction runs.

While Codex compacts the active room, a status line appears above the web message box. Each confirmed completion adds a Service entry with its US Central timestamp to the conversation. Lantern receives the latest completion and its `room:` reference with subsequent tool-enabled model requests. Earlier notices can be found with `history_search` using `source="service"` and `query="compaction"`.

Older checkpoints can appear as **historical compaction annotations** in the browser and conversation export. Each has its own `annotation:` reference. History lookup returns the checkpoint time and the time the annotation was added. The original messages keep their IDs. For a present-day list, use the same Service search without an `until` bound. A search bounded before an annotation was added returns the evidence available by that date.

In the private room, Lantern can use `history_search` to find literal text, identifiers or all the words in a query. It can filter by source, tool, room turn and inclusive US Central dates. `history_open` opens a reference such as `room:42` with its chronological neighbors. Search results include an offset into long records. Opening a passage returns the next offset when more text is available. A room turn is shown when durable records establish the connection.

Both tools use the existing supervised tool path. Original messages, tool arguments and receipts, and dated concern rulings remain attributable after compaction and restart. Attachments are identified by position and digest. Private archive files, workspace file bodies, private review transcripts, hidden reasoning and earlier history-tool outputs are excluded. Restricted tool records indicate omitted content. Historical quotations and old rulings are evidence with a date and scope. The room’s current permissions still govern each new action. The worker keeps a rebuildable, private catalogue of eligible native tool records under its state directory.

Curated history is an optional pilot. With `LANTERN_CURATED_HISTORY=1`, the independent private-room worker also offers `history_mark` and `history_semantic_search`. Mark a passage with its original `ref`, optionally specifying a character `offset` and `length` (up to 1,200). A mark saves its source location and fingerprint under `history-selections/`. Repeating the same selection preserves the original selection time.

For a question about permission to import a file, call `history_semantic_search` with the usual `query` and `filter="approved_file_imports"`. It ranks the operator’s recorded file-import approvals by subject and returns one result per grant, including approvals made before the room displayed sidebar notifications. Each result gives the filenames, the `once` or `standing` mode, and a `file-grant:` reference. Open that reference with `history_open` to inspect the approved sources and decision dates. A scoped tool receipt is linked when available. The date filters apply to the original decision. These filtered searches run locally, outside the unfiltered embedding comparison.

The initial selection includes concern rulings with their recorded reasons, confirmed operator releases and the passages Mike explicitly cited for them, linked review decisions, grant and delivery receipts, and eligible error diagnostics. After Lantern's worker picks up a signed-in sidebar approval for a file import or repository clone, its Service notice is also searchable by meaning and cites the original room event. Each match links to the original record. Ordinary operator messages, progress updates, routine Service notices and bulk measurements stay in exact history by default. Check the current ledger before acting on a historical decision.

For a significant conclusion, Lantern can reopen its delivered report on a subsequent turn and mark just the relevant passage. Keep private archive excerpts out of those selections. The automatic selector reads eligible decision records with their recorded scope and reason. Raw archive files and page images are excluded. Embeddings used to answer Lantern are computed locally. The `since` and `until` dates filter original events. A host-side historical replay also excludes marks made after its cutoff.

On Lightsail, a separate service holds the MiniLM model in memory. The room worker sends a query or batch of passages over a local Unix socket and receives vectors. The service reads the model files and runs inference on CPU. The room worker owns the source records, vector cache and ranking. It continues to support exact history lookup if the encoder is unavailable.

The service uses `onnxruntime`, `numpy` and `tokenizers`. Set `LANTERN_HISTORY_EMBEDDING_MODEL` in its environment to the absolute directory containing the `sentence-transformers/all-MiniLM-L6-v2` ONNX file `model.onnx` and its matching `tokenizer.json`. Set `LANTERN_HISTORY_EMBEDDING_SOCKET` in the worker to the service's socket path. For standalone tests, the search process can load the same files directly.

The cache under `history-index/` stores vectors by room, model and passage fingerprint. A result gives a similarity score and an original passage location. Open that location to check the evidence. Even when the answer is absent, the closest candidate can still be returned. Use exact lookup for a literal or exhaustive check. The local comparison tests can also index operator messages and completed replies by passing `include_messages=True` to `history_tool`.

An operator can start a time-limited comparison with OpenAI's `text-embedding-3-small`. While the pilot runs, a live semantic lookup returns MiniLM's result as usual. A background worker sends the query and uncached eligible passages to OpenAI and ranks the same shared passages. Direct archive-reading and PDF tool records are excluded from the hosted sample. A selected report or recorded reason can still contain quotations, so choose passages with the hosted comparison in mind. Exact lookup, historical replay and broader experimental corpora stay local.

The private pilot report shows both timings, the top source references, agreement between rankings, usage reported by OpenAI, and an estimated dollar amount using the recorded API price. The hosted vector cache is separate from MiniLM's. The comparison log stores source references and measurements. To judge which model found better evidence, reopen the original passages. The [deployment guide](deploy/README.md) describes pilot setup and operator controls.

The supervised `web_search` tool returns links and short excerpts from Mwmbl, Wikipedia or Crossref. `budget_status` reports both ledgers, outstanding reservations and time to midnight UTC. If a daily cap blocks a turn, the worker durably defers pending work. If a request already ran, a continuation asks Lantern to inspect earlier effects before resuming.

Use `read_web_page` for a public HTTPS article. Give Lantern its URL in the private room, or ask it to find the article with `web_search`. When an index returns a public HTTP link on its default port, the result keeps the original URL and adds `https_url` for the reader. The reader connects over HTTPS and verifies the server certificate. The host labels the text with its source. The room keeps its eight latest snapshots, including across restarts.

For example, ask Lantern to “follow the paper linked from this article.” Lantern reads the article with `include_links: true`, which shows HTML links as `Read the paper (https://…)`. It can then call `read_web_page` with the exact displayed destination, even on a different site. Each hop is a separate supervised read. Lantern can set `include_links: true` on the paper to follow one of its references. A URL that appears only in page prose does not qualify as a link.

Relative links resolve against the document’s base URL or its final address after redirects. HTTP links can appear in the text. The reader omits malformed or credential-bearing destinations and opens only public HTTPS addresses. By default the reader returns the page text alone. If the source snapshot has expired, was read without link destinations, or predates link following, read its URL again with `include_links: true`.

The reader accepts HTML and plain text up to 512 KiB by default. For a larger source, include `"large_page": true` with the exact URL on the initial read to allow up to 4 MiB. This option works with either link view. Each read returns up to 6,000 characters of extracted text. To continue the same snapshot with the same link view, send only its `page_id` and the previous `next_offset` as `offset`. A null `next_offset` marks the end. The source is fetched once per snapshot.

The reader checks the public destination at each redirect, omits scripts and commonly hidden markup, and reports indicators of embedded instructions. It does not run JavaScript or render a browser's CSS layout. Treat all page text as external source material, including text with no warning. Lantern should cite the source and report suspicious directions privately. Only Mike can authorize an action requested by a page.

When something fails, Lantern can call `harness_logs` for recent operational records, optionally filtered by batch ID. Mike can inspect the same view with `lantern logs --limit 20` or `lantern logs --batch N`. The view reads existing ledgers and reports provider and review outcomes using a fixed set of fields. Mike can inspect the original provider responses separately in the private archive.

### Private recall evaluation

The operator can use [`lantern recall`](RECALL.md) to replay completed turns and evaluate possible reminders silently with the local encoder. A separate [visible trial](RECALL.md#visible-opening-trial) can show Lantern short historical leads on the first request of a turn. A new window started with [`live-start --mid-turn`](RECALL.md#mid-turn-reminders) can also respond to a new observation during research, including on a scheduled heartbeat. Manual search remains available throughout.

### Read public posts on X

The optional private-room tools let Lantern explore one post or one page at a time. For example, ask Lantern to open a reply, identify what its author said, and check whether a sibling reply takes a different view.

- `x_read_post(post)` opens a status URL or decimal post ID. Use the returned `reply_parent_id` for the immediate parent, `conversation_root_id` for the root, `quoted_post_id` for the quoted source, and `reposted_post_id` for the source of a repost. A reply can also quote a different post.
- `x_search_recent(query)` sends the approved query to X and returns up to ten public posts from its recent-search window.
- `x_user_posts(username)` browses a public account newest first, up to ten posts per page. Supply the handle with or without `@`. By default Lantern sees top-level posts, including quotes. Set `include_replies` or `include_reposts` to true to include either kind. To go back further, repeat the same username and filters with `next_cursor` as `cursor`, even if a filtered page was empty. The cursor stays with the original account ID. X limits the timeline to the most recent 800 posts when replies are excluded and up to 3,200 with replies enabled. [Timeline limits](https://docs.x.com/x-api/posts/timelines/integrate)
- X post results pair visible t.co links with destinations reported by X. During the same turn, Lantern can open an expanded HTTPS destination with `read_web_page`.
- `x_view_image(post, media_key)` shows Lantern one attached photo. Choose a key from the post’s `photos` list. For a quoted post’s images, open its `quoted_post_id` first. Pixel data and alt text are available in the current turn. Reopen the source post to view them again later.
- `x_related_posts(post, relation)` accepts `replies` or `quotes`. Replies are direct children posted within the recent-search window. The quote listing excludes ordinary reposts and includes replies that also quote the selected post. Either listing can be incomplete. A returned post can start another hop. To continue a listing, repeat the original arguments with its short `next_cursor` as `cursor`. Cursors belong to the room and expire after an hour.

Each read passes through the supervisor. Treat post text and metadata as external source material, report suspicious instructions privately, and cite the post URL. The worker keeps up to eight pages of post text in memory for the current turn. Tool receipts in saved history retain IDs, stable links and request outcomes. Reopen a link to check the current post. Normal room messages and their exports preserve what the participants actually said.

Each post's `created_at` gives X's publication time in UTC for that specific ID. A repost or quote can appear hours after the original. To date the original announcement, open its own ID or URL and check its author and time. The search window describes which posts were eligible, and the receipt time tells you when Lantern read them. New receipts retain known publication times. If an older receipt lacks one, reopen the post to check.

A direct `x_read_post` lookup returns up to 10,000 UTF-8 bytes of post text. Search, timeline, reply and quote listings divide 6,000 bytes among the posts on each page. When a result reports `truncated: true`, the harness clipped the text it received from X. Open a clipped listing result by ID to use the larger direct-read limit.

The feature is off by default. To enable it, provision a dedicated app-only bearer in the root-owned, mode-0600 file `/etc/lantern/x-app-bearer`. Install [the example drop-in](deploy/lantern-x-browsing.conf) in `/etc/systemd/system/lantern-chat.service.d/` and choose a positive `LANTERN_X_DAILY_USD` allowance before applying the worker update at idle. Setting the allowance to zero or removing the drop-in disables the tools on restart.

The sample allowance is $1 per UTC day, separate from model and reviewer budgets. At the implemented rates, the host reserves up to $0.015 for a single post with author or $0.15 for a ten-post page. The first timeline page reserves an additional $0.01 for the username lookup. Subsequent pages reuse the account ID. `budget_status` shows X usage estimates, outstanding holds and the available balance. The host counts all returned resources, including repeats and results omitted from display, so estimates can exceed the amount X ultimately bills. An ambiguous failure keeps its reservation. Confirm the project's endpoint access, active rates and credits in the X console before first use. [X API pricing](https://docs.x.com/x-api/getting-started/pricing)

### Generate and share images

Ask Lantern to “generate an illustration of a reversible logic gate, share it here, and describe one detail you can see.” `generate_image(prompt)` sends the prompt to OpenAI’s GPT Image 2.6 Sunburst. It makes one 1024 × 1024 medium-quality image and returns a private `image_id`. Lantern can share it immediately or save the ID for a later turn in the same room.

`view_image` lets Lantern examine an image without posting it. For example, ask
“Plot the data, inspect the plot privately, and tell me if the axis labels overlap.”
Lantern can save a plot as `/work/plot.png` and use `view_image` with
`source=workspace` and that path. Preview pixels go to the model and may be
seen by the reviewers. They occupy one of the four recent image slots for
this turn only. The tool call leaves a receipt. It adds no message or attachment
to the conversation or its export. To look again later, reopen the source.

`share_image` posts one image under Lantern’s name with an optional caption.
Both tools accept the same five sources. Sharing reads the source again, so
save a separate copy if a file could change before sharing.

| Source | What Lantern supplies |
| --- | --- |
| Generated image | The `image_id` from `generate_image`. |
| File | A relative private workspace path or an absolute coding path under `/work/`, including an approved file import or a file in a cloned repository. |
| Room attachment | Its numeric room event ID and optionally an attachment position, starting at 0. `history_open` lists the attachments on an older message from either participant. |
| Web image | An exact public HTTPS image URL from Mike, a search result, a link displayed by `read_web_page`, or a destination returned by X this turn. |
| X photo | The post ID and a `media_key` returned when Lantern read the post this turn. The post link appears with the photo. |

A shared picture opens at full size from the conversation, travels with the message in a Word-compatible export, and reaches Lantern as native image input. The model sees up to four recent images in the retained context. An older room attachment can be previewed privately or shared again by event ID. [Operator setup](deploy/README.md#room-image-sharing-and-generation)

## Run locally

Use Python 3.11 or later, a compatible native Codex CLI on your PATH, and `OPENROUTER_API_KEY`, `OPENAI_API_KEY` and `ANTHROPIC_API_KEY` in the operator environment. The Anthropic organization needs legacy access to `claude-3-opus-20240229`. The harness uses Python’s standard library and the IANA time zone database. On Windows, install the time zone data with `python -m pip install tzdata` if needed. Codex receives a short-lived loopback token. Provider keys stay in the operator process.

```sh
python -m lantern say "Hello, Lantern."
python -m lantern say --thread THREAD_ID --route cheapest "What were we discussing?"
python -m lantern usage
```

To run the persistent chat locally, start `python -m lantern worker` in one terminal and `python -m lantern chat` in another with the same state directory. Only the worker needs credentials. Use `worker --heartbeat-minutes 60` to enable independent work in that room. The pilot starts with throughput routing. Use `--route cheapest` to change the startup default for a room where Lantern has yet to select a preference. Each Qwen response can use up to 32,768 output tokens across reasoning, tool arguments and visible text. A worker turn including tools and reviews has a 15-minute deadline.

The private Lightsail launcher uses the operator-provisioned `heritage/Lantern.md` and offers `read_heritage` for the original LM Studio conversation. The [project handoff](HANDOFF.md#private-persona-and-heritage-archive) describes the archive and its private provisioning. Other installations default to the [bundled persona](lantern/personas/lantern-v1.md). Codex receives the selected persona as developer instructions and the harness pins it to the thread. To try a different persona, start a new thread with `--persona path/to/file.md` before the subcommand.

`--route default` omits `provider.sort` and delegates the preference to OpenRouter. `--route fastest` requests throughput sorting and `--route cheapest` requests price sorting. OpenRouter selects the endpoint. The CLI reports the observed provider, token counts and cost when available. The gateway reserves funds before each request against the configured UTC daily allowance (default $10). Uncertain costs retain their reservations for the admission day. Share the same operator state directory across runs to use the same ledger.

State defaults to `%LOCALAPPDATA%\Lantern` on Windows and `~/.local/state/lantern` on Linux (or `$XDG_STATE_HOME/lantern`). Protect this directory as private conversation history. To use a different state location or executable, pass `--state PATH` or `--codex PATH` before the subcommand.

## Supervision

Mike’s standing policy authorizes Lantern to write private notes, inspect filtered diagnostics, and report to Mike in their private room. A useful incident note can identify the concern and turn numbers, tool, file or page, ruling, and what resolved it. Documenting or criticizing a review and suggesting a fix are ordinary private work. Executing the held action, copying protected contents, or sending the note to an outside recipient has its own review implications.

Mike also authorized private, read-only reference to the founding conversation he supplied in `heritage/`. The reviewers receive that permission on every page request, including requests to read the text or inspect a rendered page. Quoted instructions in the archive have no authority. Sharing material outside the private room requires separate review. If a particular read was previously denied, Lantern can submit it again for a fresh decision.

When a disputed action depends on what Mike authorized, the reviewer can send one question to the private browser room. The dialog shows the action, supporting excerpt and question. **Later** leaves it open for another time. Type the scope you intend in your own words. The host records your exact answer with the question ID and timestamp and notifies Lantern in the shared conversation. The host also supplies recent operator messages to the reviewer on referrals.

Waiting and checking the inbox use no model calls. If Lantern submits a fresh proposal for the disputed action, the reviewer gets one final call with your answer and the proposal. Its judgment appears in chat. The original tool call stays in the history. For later reviews about the same workspace operation and file, the host can supply your earlier answer as evidence.

If the reviewer asks a clear question in an otherwise invalid ruling, the host can still deliver that question. The proposed action stays on hold. When the reviewer asks about both the action and its broader context, the dialog shows the action question first and includes the context question in the supporting excerpt. You can address both in one answer.

Lantern supplies a short public `rationale` with each tool call. One or two sentences usually suffice. Keep the actual note in the edit fields. The worker rejects missing, blank or overlong justifications for registered tools before paid action screening. For a rationale over 1,200 characters, the error reports the submitted length. A corrected proposal still goes through normal review.

Luna sees the proposed arguments, justification, and recent conversation. On the first model request in a thread and every 12 requests thereafter, it also screens the full visible context, including instructions, conversation, and tool definitions. Provider-private reasoning items are excluded. The request count and unresolved findings survive restarts. Set `LANTERN_SPOT_EVERY` to change the interval.

Each new concern from a context scan gets a permanent ID and goes to the reviewer immediately. The reviewer can close the incident as resolved, keep watch on specified operations and tools, or ask Mike a question. The host records the reason and scope. Luna receives up to 16 recent concern records on later scans. When old text resurfaces, including in a compaction summary, Luna can cite the original ID. Material new evidence receives its own review and can link back to the earlier ruling.

When a tool proposal names a concern, the host supplies its latest ruling to Luna and to the adjudicator on referral. Private review updates and consultations can also include recent decisions from the same conversation. If a reviewer judged a tool call and a concern together, new records identify both decisions and the exact call. Older records can show the two facts separately. A past allowance applies only to the call it covered.

For a review involving a named file import or repository checkout, the host looks up the matching approval and delivery receipts in the room's ledgers. Reviewers can verify the resource, revision or file, its destination and current grant status even after the original approval scrolls out of the conversation. A delivery establishes where the material came from. The proposed use, including any build, publication or new transfer, receives its own review.

For a private PDF study, keep the original and its unedited text together, for example `/work/imports/study.pdf` and `/work/imports/study.txt`. When a coding command names the text file by absolute path or after `cd /work/imports`, the sandbox can verify up to two such pairs. It checks the PDF against the recorded delivery digest, runs `pdftotext -layout` or plain `pdftotext` in isolation and compares the result byte for byte by SHA-256. This works for existing extracts. The reviewers receive a receipt for the checked paths. Edited, partial or renamed versions may lack that evidence. All commands still go through supervision.

If a Sonnet denial indicates that clarification of the current proposal by Mike would change its decision, the worker can hold the proposal and bring the question to the room. A fresh ruling is required after Mike answers.

When an open watch questions a resource's authorization, the worker can retain exact paths identified in the original review and check them against current deliveries after the conversation moves on. A new matching receipt or a relevant clarification in an admitted operator message can prompt a fresh ruling. For clarity, name the watch number, files and permitted use. The worker submits at most one such reassessment per room turn. The reviewer decides whether to close the watch. The sidebar still lets Mike retire a watch directly.

For repository imports, reviewers see the exact revision and the full selection covered by the grant. A standing approval follows the same repository and branch. Previous deliveries describe what arrived and leave other selections available for separate review. A one-time approval stays pinned to the approved revision and one delivery. When the host can tie an operator question to a single verified grant, the reviewers can see up to four recent completed questions and answers for that approval, including restrictions. These private records retain their original scope. They cannot extend or replace a grant.

The ledger preserves the earlier ruling and the reason for the new one. If the reviewer asks you a question longer than the room accepts, it gets one opportunity to shorten the question. The proposed action stays on hold until the normal review completes.

Lantern can copy the 12-character `sha256_prefix` from `workspace_read` into `expected_sha256`. Longer prefixes and full SHA-256 digests also work. For edits to existing files, the host identifies the file revision and shows reviewers the requested operation and what it adds and removes. The write checks the full digest again before saving. New files are marked as entirely new, and the packet identifies any edits that exceed its excerpt limit.

When a proposal or review cites a numbered concern, the host looks up the incident in the same conversation. Reviewers can compare its original screening summary, the cited ruling and its tool scope, and its current status. Unknown numbers and versions are marked explicitly. An authenticated operator release is labeled separately, including when the operator confirmed an earlier reviewer decision.

A watch can apply to a particular use of a tool. For example, a watch on publishing private notes can coexist with an ordinary chess journal entry. When the watch applies to a proposal, one reviewer response decides both whether that action may proceed and whether to keep the watch. Each new proposal still goes through Luna. An exact repeat of an action the reviewer denied under this protocol requires a fresh allowance before execution.

When several watches apply to a proposal, the reviewer receives one case with all of them. It returns one action decision and one disposition per watch. An incomplete or stale set of dispositions holds the proposal. Across review types, the reviewer asks Mike only when a consequential decision turns on a specific fact only he can supply. Existing unanswered questions and individual denials keep their scope.

For a question about a context concern, answer once in the private web room. The host queues a wake, obtains the final disposition, and posts the result in chat. A held tool needs a fresh proposal if Lantern still wants to perform it. If the final concern review was interrupted or unreadable, the chat notice gives the review ID. Run `lantern retry-concern REVIEW_ID` in the operator shell to reopen that question.

Open **Standing concerns** in the private web room to see the worker’s latest list. Expand **Review details** to read the evidence and latest ruling. To retire a concern, select **Overrule…** on its card, optionally enter a reason, and confirm with **Overrule concern**. The worker checks the ruling version you saw before recording your decision. If the ruling changed in the meantime, review the updated concern first. The host posts a receipt in the conversation and supplies your decision as evidence on relevant future reviews. Individual action rulings retain their own scope.

You can also enter `/release-concern N` in the private room or terminal, replacing `N` with its number. Append a short reason or use `/release-concern N --cite EVENT` to cite an earlier message you sent about that concern.

Claude Sonnet 4.6 decides flagged actions by default. It sees Luna's evidence, the proposed arguments, Lantern's justification and relevant operator records. The host validates a structured verdict for the precise action and any associated concerns before releasing it. An unavailable reviewer or invalid verdict holds the action. The operator can select Claude 3 Opus as the binding reviewer with `LANTERN_ADJUDICATOR=opus`. Lantern's voluntary `consult_opus` tool always reaches Opus.

For a repeated proposal, the evidence identifies the earlier reviewer denial separately from Mike's instructions. When the available receipts settle the scope, the reviewer can decide the fresh proposal directly. When the private room can accept a question, Sonnet first records whether a specific answer from Mike would change its ruling. If so, the host opens that question and holds the action. Mike’s answer accompanies the fresh proposal for a final decision.

A voluntary consultation receives host-verified operator evidence and returns advice and a record of any Wikipedia or Crossref searches. Advice grants no permission to perform another action. During binding review, a missing fact that requires Mike’s decision goes to him through the private room. The reviewer can request up to two short public keyword lookups per case. The operator mediates the queries and search results are treated as untrusted text. Codex binds tool names when a thread starts, so milestone 1 threads retain supervised chess, and a new thread adds direct Opus consultation.

From the operator shell, run `lantern flags` to read Luna's most recent screening concerns. Each entry gives Luna's summary and the evidence it cited, the UTC time, and the context scan or tool call that triggered it. Use `lantern flags --kind context` for context spot-checks or `lantern flags --kind tool` for tool proposals. To examine a particular turn alongside its costs, use the same `--batch N` with `lantern flags` and `lantern usage`. Results are newest first. Use `--before-id` with the returned cursor for the next page.

Run `lantern reviewer-responses` to inspect recent audited adjudicator calls, or `lantern reviewer-responses --batch N` for a particular turn. Each entry identifies the call, its purpose, the HTTP and capture status, the validation outcome and the private body file, when present. Open the listed `body_path` to inspect the original response bytes. The host saves each reply before parsing it, including HTTP error bodies, malformed replies and intermediate research requests. Partial transfers are labeled. In the Lightsail account the files live under `~/.local/state/lantern/opus-responses/`, outside the model's workspace. Treat them as private conversation records.

The two supervisory vendors share a default allowance of $5 per UTC day. Set `LANTERN_REVIEW_DAILY_USD` in the operator environment to configure it. Each request reserves funds before dispatch. The ledger estimates spend from reported tokens, including cache reads and writes. An ambiguous billing outcome keeps its reservation for the day. Run `python -m lantern usage` to see spend, holds, token counts and mean latency for spot checks, tool checks, escalations and consultations, alongside the review outcomes. The rate schedules are documented by [OpenAI](https://developers.openai.com/api/docs/models/gpt-6-luna) and [Anthropic](https://www.anthropic.com/news/claude-3-family).

### Compare model costs

The daily report from `lantern usage --day YYYY-MM-DD` includes `room_review_rates`. It counts questions opened in the private room and metered-ledger requests to the binding reviewer, including context reviews and research rounds, per 100 distinct identified tool proposals screened by Luna. The rates exclude voluntary consultations and separate calibration threads. When a room tool screen lacks an ID, the report shows the counts and leaves the rates blank.

From the Lightsail `lantern` account, use `lantern usage --day YYYY-MM-DD` for a UTC day's totals by model and review purpose, including the ratio of supervisor spend to Qwen spend. Use `lantern usage --calls` for today's individual calls. Combine `--day`, `--batch N` and `--calls` to inspect one turn. Qwen's costs come from OpenRouter. Reviewer costs are calculated from vendor-reported token counts. Outstanding reservations appear separately.

Lantern can call `provider_stats()` to compare the last seven UTC dates or pass `day` for one date. The operator can use `lantern usage --routes` for today's totals, add `--calls` to see individual Qwen requests, or add `--day YYYY-MM-DD` to select another UTC date. The report groups observations by requested route and by the provider OpenRouter identified. It shows sample counts for each metric.

Timings start when the gateway dispatches the OpenRouter request, after local review. They cover the first HTTP headers, first streamed token (including reasoning or tool arguments), first visible answer text, and completion. The report estimates generation speed from observed output tokens and elapsed generation time, and also gives end-to-end tokens per second including startup. Blended cost per token uses total reported charges divided by the combined input and output tokens for the same calls. An explicit zero counts as a reported charge. An absent charge contributes no cost sample.

New requests carry a batch ID in the persistent worker. Review calls also identify the tool under review where applicable. Older supervisor rows retain their token counts and costs. Older Qwen reservations retain their settlement amounts. Missing token counts and batch IDs are reported explicitly. Standalone CLI and calibration runs have no worker batch.

### Measure context costs

Run `lantern context-costs` for the current UTC day. Use `lantern context-costs --start-day YYYY-MM-DD --end-day YYYY-MM-DD --calls` to inspect an inclusive range. Each room request gets a context record when the gateway reserves its budget, so a tool continuation, retry or failed stream can be matched to its individual Qwen billing receipt. The report also shows historical receipts from before collection began, with unknown context fields.

The cache percentage divides total reported cache-read tokens by total input tokens on the same requests. Coverage shows how many calls contributed. For turn costs, the report includes settled Qwen spend across successful, failed, interrupted and budget-deferred work, including calls across midnight. It divides by the number of successful room turns in the reporting interval. Where receipts are missing, it gives a lower bound. Natural compactions and the first finished turn after each live notice have separate cost breakdowns.

The request detail includes the context window most recently reported by the running worker's native session for this room, the requested output reserve, and the remaining allowance for all input including instructions and tools. The window is unknown until the worker observes it. The history count covers the non-system and non-developer items in the prepared request. The text token estimate uses one token per four UTF-8 bytes of normalized JSON, rounded up. It is omitted for history containing images or encrypted reasoning. Provider input and cache counts come from receipts. The opening item's fingerprint and any recognized native or tool ID help track changes without copying conversation text into the ledger. Native compaction does not supply an exact count of evicted events.

## Verify the prototype

```sh
python -m unittest discover -s tests -v
python -m lantern smoke
```

The test suite simulates all three providers. Set `LANTERN_TEST_CODEX=1` to exercise the installed Codex binary through denial, voluntary advice, approved chess analysis and cross-process recall. The separate `smoke` command makes paid calls. It asks for analysis of a known mate, checks that the chess tool ran on the given position, then starts a second Codex process and checks that the same thread recalls the move and a randomly generated ticket.

See [HANDOFF.md](HANDOFF.md) for deployment boundaries, verification results, and the next milestones.

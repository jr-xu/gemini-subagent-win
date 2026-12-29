---
name: gemini-subagent
description: >-
  Offload token-heavy workspace tasks — deep code/architecture reviews, audits,
  adversarial cross-verification, cross-track synthesis, research, planning,
  long drafting, multi-turn analysis, or bounded coding/debugging/test authoring
  — to Primary Windows Gemini Desktop (`gemini.app`) via the `gemini-subagent`
  MCP server (`gemini_run_task`, `gemini_followup`, `gemini_list_sessions`,
  `gemini_task_status`, `gemini_dock_info`, `gemini_cancel_task`). Runs in
  Task Mode Fast-Submit Concurrent Mode (`cwd` required, default `model: "neon"`)
  with pure-file `.gemini-bus/` host command execution, sync (`wait: true`) or
  async (`wait: false`) submission, zero-token CLI `dock wait`, and automatic
  `result.md` reconciliation.
---

# Gemini Subagent

Offload token-heavy workspace work to the user's signed-in **Primary Windows
Gemini Desktop** (`<install-dir>`) via the `gemini-subagent` MCP server.

Tasks run in **Task Mode Fast-Submit Concurrent Mode** (`cwd` required on new
tasks, default `model: "neon"`): the server borrows Gemini Desktop briefly
(~5s) to submit and capture `conversation_id`, restores the previous view, and
tracks `<cwd>\.gemini-bus\dock\<task_id>\result.md` (synchronously when
`wait: true`, or via a server background watcher when `wait: false`, with UIA
reply fallback if Gemini replies only in chat).

## Core Rules

1. **Token-Offloading First (Thin Host Control Plane)**:
   - **Core purpose**: `gemini-subagent` exists to move token-heavy work (broad
     codebase reading, exploration, deep reviews/audits, research, adversarial
     cross-verification, cross-track synthesis, long drafting) onto `gemini.app`
     so the host agent stays an ultra-thin control plane. If the host still
     burns heavy tokens re-reading the repo or duplicating analysis, delegation
     defeats its own purpose.
   - **Keep ALL heavy reading stages on `gemini.app`**: Never spawn host-side
     research/review subagents to perform Tier-1 adversarial cross-verification
     (checking `tests/` contracts, verifying each sub-claim independently, and
     re-reading source without trusting primary line numbers/counts) or
     cross-track synthesis. Delegate every heavy follow-on stage to an
     independent `gemini-subagent` session (`new_chat: true`).
   - **Zero-copy path handoff between stages**: Do NOT read bulky Stage N
     `result.md` files into host context just to paste them into Stage N+1.
     Pass Stage N's `result_path` (`<cwd>\.gemini-bus\dock\<task_id>\result.md`)
     directly in Stage N+1's short prompt so `gemini.app` reads it via native
     `view_file`. Checkpoint each stage's `task_id`, `session_id`, and
     `result_path` so you can reconcile after an interruption and resume
     without rerunning completed stages.
   - **Synthesis**: Pass at most 2–3 verified reports (≤ 35 KB total).
     Tell Gemini to use only those reports, skip re-reading the repo, and
     write one `result.md` with an inline digest block (< 8 KB).
   - **No pre-reading & tight local spot-checks**: Before dispatch, collect
     only lightweight file lists/line counts and boundaries — do not pre-read
     large source files in the host. After read-only reviews, locally
     spot-check ONLY P0/P1 and disputed findings (exact lines), never re-reading
     all P2/P3 code or full intermediate reports. For code edits, always inspect
     `git diff` and run host tests locally before signing off. Skip delegation
     only for trivial 1-step lookups or exact single-file edits faster inline.
2. **Workspace `cwd` & `.gemini-bus/` lifecycle**:
   - `gemini_run_task` requires both `prompt` and `cwd` (absolute local path);
     `gemini_followup` inherits `cwd` and `model` from `session_id`.
   - Each task auto-starts `BusWorker`, syncs `<cwd>\.gemini-bus\` (`in/`,
     `out/`, `logs/`, `INSTRUCTIONS.md`), adds `.gemini-bus/` to
     `.git/info/exclude`, writes `<cwd>\.gemini-bus\dock\<task_id>\prompt.md`,
     and reads `result.md`.
   - When targeting a disposable directory or read-only snapshot, run
     `gemini-bus.cmd detach <cwd>` afterward so `attached_projects` stays clean.
3. **Keep default model `"neon"`**: Omit `model` (or pass `"neon"`) on new
   conversations; follow-ups inherit the session's saved model. Never pick
   `"auto"`, `"helium"`, or `"carbon"` unless explicitly requested.
4. **Sync (`wait: true`) vs. async (`wait: false`) & zero-token waiting**:
   - Many MCP clients enforce a ~3-minute per-call RPC timeout regardless of
     `timeout` or `dock_task_timeout`.
   - **Short single tasks (<2 min, ~1–4 files)**: Use default `"wait": true`
     with `"timeout": 150` (<= 165s).
   - **Long tasks (>2 min) and ALL parallel fan-outs**: Always pass
     `"wait": false` with `"timeout": 600`–`900`. Submission returns in ~5s
     with `status: "running"`, `task_id`, `session_id`, `conversation_url`, and
     `result_path`.
   - **Wait at zero host token cost**: Run a background shell command
     `<install-dir>\gemini-bus.cmd dock wait <task_id...> [--any] [--timeout 900] --json`
     and wait for its exit notification. It reconciles `result.md` and
     returns compact metadata without `reply_text`. Use `--any` to act on
     each terminal task as it arrives. The default waits for all tasks.
   - **Approval**: `needs_approval` is terminal for `dock wait`. A single-task
     or `--any` wait exits immediately with `ok: false`. Ask the user to open
     `conversation_url` and click `允许`. Never bypass approval. Gemini resumes
     the same task; wait for `result.md` to appear, then call
     `gemini_task_status(task_id, include_reply=false)` to reconcile (`dock wait`
     on a `needs_approval` task only harvests an already-written `result.md` and
     otherwise exits immediately with `ok: false`).
5. **Parallel dispatch, prompting & isolation**:
   - **Never fan out on an unmounted folder**: Check `mounted_folders` via
     `gemini_dock_info` first. If `<cwd>` is missing, send **one** task first
     so the user can complete the 1-time `关联文件夹 -> 允许` approval without
     causing `window_blocked_by_approval` on sibling tabs.
   - **Self-contained, contract-first prompts**: New chats start cold — specify
     the goal, owned files (or upstream `result_path`s), invariants, forbidden
     touches, and expected `result.md` format (concise 2–4 KB brief; avoid
     line-by-line pseudocode).
   - **Read-only override**: The server prepends `.gemini-bus/in/` command
     instructions to every `prompt.md`. For read-only tasks, lead the prompt
     with: `"READ-ONLY TASK: do not modify project files and do not queue
     commands via .gemini-bus/in/; use native view_file/search only and write
     your final report only to <result_path>."`
   - **Track balance & isolation**: Partition parallel tracks by file count and
     navigation hops (`timeout: 900` for heavy tracks). To protect a live repo
     during read-only reviews, mirror a read-only snapshot (preserving
     `.gemini-bus/`) and `detach` when finished. For parallel write/command
     tasks sharing a worktree, assign distinct `.gemini-bus/in/` ID prefixes
     and run cross-file builds/tests centrally (or isolate heavy coupled edits
     in separate `git worktree` clones).
6. **Pure-file `.gemini-bus/in/` host execution**:
   - Inside Task Mode, native file tools work reliably while sandboxed shell
     commands may be blocked.
   - When host commands (tests, builds, scripts, git) are needed, instruct
     Gemini to write a UTF-8 JSON request to
     `<cwd>\.gemini-bus\in\<unique_id>.json`
     (`{"id":"<id>","cwd":"<cwd>","cmd":"<command>"}` or `engine` + `script`),
     wait ~1–2s, and read `out\<unique_id>.json` (and `logs\<unique_id>.log`).
7. **Safety, sessions & circuit-breaking discipline**:
   - **Never bypass security or primary protection**: Never auto-approve
     `关联文件夹` (`needs_approval`), bypass `needs_login`, drive Gemini
     Desktop UI / scrape `gemini.google.com` directly, terminate Primary Gemini
     Desktop, modify `%APPDATA%\Gemini\settings.json`, or invoke
     `gemini-subagent` recursively. Fall back to
     `<install-dir>\gemini-bus.cmd dock ...` only when MCP is unavailable.
   - **Session discipline**: Omit `session_id` (or pass `new_chat: true`) for a
     fresh conversation; use `gemini_followup` with `session_id` to continue an
     existing conversation (call `gemini_list_sessions` if `session_id` is
     unknown).
   - **Single-shot dispatch & circuit-breaking**: Never spin up repeated
     cold-start LLM polling loops, never autonomously spawn duplicate
     `new_chat: true` retries after RPC timeouts, stop dispatching remaining
     sibling tracks immediately on `dock_busy`, never broadcast concurrent
     `gemini_cancel_task` storms, and gate downstream stages on verified
     non-empty outputs.

## Step 1: Preflight (When State Is Unknown)

Call `gemini_dock_info` on the first call in a session or after any error:
- Verify `ok: true`, `default_model: "neon"`, `bus_worker_alive`,
  `mounted_folders`, `has_doc`, `has_input`, `iconic`, and `active_task_ids`.
- `needs_login: true` → ask the user to sign in before submitting.
- `busy: true` → wait until idle (or confirm Gemini Desktop is backgrounded)
  before dispatching a batch; abort remaining sibling submissions on `dock_busy`.
- Keep Gemini Desktop **unminimized in the background** behind other windows
  during long or parallel runs. With `iconic: true, has_input: false`,
  minimizing may have suspended Chromium, causing `startup_timeout` or stalled
  watchers. Ask the user to restore the window.
- With `iconic: false, has_input: false`, inspect `controls_summary` and `url`.
  A blocking modal such as a pending cancel/stop confirmation may hide the
  WebView DOM. Ask the user to dismiss it before retrying.
- If `<cwd>` is missing from `mounted_folders`, submit just one task first.
- On `needs_approval: true`, pause submissions. The `needs_approval` status
  is terminal for `dock wait` (a single-task or `--any` wait exits immediately
  with `ok: false`). Ask the user to open `conversation_url` and click `允许`
  (never bypass). The same task resumes; wait for `result.md` to appear, then
  call `gemini_task_status(task_id, include_reply=false)` to reconcile (`dock
  wait` on a `needs_approval` task only harvests an already-written `result.md`
  and exits immediately with `ok: false` while Gemini is still generating).

## Step 2: Invoke MCP Tools & Zero-Token Wait

- **Long task or parallel fan-out (default for heavy work)**:
  ```json
  {"prompt": "<self-contained brief>", "cwd": "<project-dir>", "new_chat": true, "wait": false, "timeout": 600}
  ```
  Keep the MCP server running while background watchers are active; wait with a
  background CLI call (0 host tokens):
  ```powershell
  <install-dir>\gemini-bus.cmd dock wait <task_id_1> <task_id_2> --timeout 900 --json
  ```
  Add `--any` to wake immediately as each track lands for streaming handoff into
  the next `gemini-subagent` stage via its `result_path`.
- **Short single task (<2 min)**:
  ```json
  {"prompt": "<focused brief>", "cwd": "<project-dir>", "new_chat": true, "timeout": 150}
  ```
- **Follow-up in an existing session** (supports `"wait": false`):
  ```json
  {"session_id": "<session_id>", "prompt": "<follow-up>", "wait": false, "timeout": 600}
  ```
- **Inspect / recover / cancel**:
  - `gemini_list_sessions` (`limit`, optional `cwd`): list tracked sessions.
  - `gemini_task_status` (`task_id`, optional `include_reply`): returns status,
    `stop_confirmed`, `reply_source` (`result_file` or `uia`), and `reply_text`;
    **automatically reconciles valid `result.md`** for `queued`, `running`,
    `needs_approval`, `timed_out`, unconfirmed `cancelled`, and reaped
    `interrupted` (`owner_exited` / `stale_lease_expired`) tasks and releases
    `session_busy`. Pass `include_reply: false` for lightweight status checks,
    batch reconciliation, or stage handoffs (omits `reply_text`, keeps
    `summary`, `result_path`, metadata, and `reply_chars`).
  - `gemini_cancel_task` (optional `task_id`): cancel one task without
    disturbing siblings (omitting `task_id` stops all active tasks in this
    server).

## Step 3: Recover, Verify & Report Back

1. **MCP client RPC timeout recovery (`timed out` / `context deadline exceeded`)**:
   Never blindly launch duplicate `new_chat: true` retries or parallel cancels.
   Call `gemini_list_sessions(cwd=...)` to find `last_task_id`, then call
   `gemini_task_status(task_id=last_task_id, include_reply=false)` to reconcile
   `result.md`. If `status: "cancelled"` with `stop_confirmed: false`
   (`finished_at: ""`), Gemini may still be finishing — wait and re-check
   before cancelling serially.
2. **Error handling reference**:

| Status / `error_code` | Action |
|---|---|
| `needs_login` | Ask the user to sign in. |
| `needs_approval` | Terminal for `dock wait`. Single-task or `--any` waits exit immediately with `ok: false`. Ask the user to open `conversation_url` and click `允许` (never bypass). The same task resumes; wait for `result.md` to appear and call `gemini_task_status(task_id, include_reply=false)` to reconcile (`dock wait` on a `needs_approval` task only harvests an already-written `result.md` and otherwise exits immediately with `ok: false`). |
| `window_blocked_by_approval` / `user_draft_present` | Ask user to resolve the pending approval at `blocked_url` or clear/send their unsent composer draft; never overwrite drafts. |
| `dock_busy` | Foreground or target conversation is busy; stop dispatching remaining batch tracks and wait until idle. |
| `startup_timeout` | Check `gemini_dock_info` (`iconic`, `has_input`, `url`, `controls_summary`): ask user to restore a minimized/suspended window or switch back to `/app`. |
| `timed_out` / `interrupted` (`owner_exited`, `stale_lease_expired`) | Call `gemini_task_status(task_id, include_reply=false)` first to reconcile any late `result.md`; otherwise inspect `conversation_url` or retry with `wait: false` and a higher `timeout`. |
| `cancel_unconfirmed` (`stop_confirmed: false`, `stop_unconfirmed`, `stop_lock_timeout`) | Avoid parallel cancel storms; check `gemini_task_status(task_id, include_reply=false)` or retry `gemini_cancel_task` serially once. |
| `session_busy` | Active or unconfirmed-cancelled task on `session_id`; call `gemini_task_status(task_id, include_reply=false)` to reconcile, wait, cancel serially, or start `new_chat: true`. |
| `conversation_not_found` / `conversation_switch_mismatch` | Verify Gemini Desktop is not minimized/suspended, then retry or start `new_chat: true`. |
| `worker_not_running` / `config_error` | Ask user to run `<install-dir>\一键启用.cmd` (`gemini-bus.cmd start`) or repair `<install-dir>\state\config.json`. |
| `invalid_cwd` / `invalid_result_file` / `result_too_large` | Fix non-absolute/disallowed `cwd`, or inspect `<result_path>` (must be a regular non-symlink file <= 2 MiB). |

3. **Validate before handoff**: Even for `status: "completed"`, inspect
   `reply_source`, `result_file_missing`, and `reply_chars`. If the file is
   missing or `reply_source: "uia"`, inspect `reply_text` for short chat-only
   failures or workspace bridge errors such as “device unreachable” or
   “设备不可达”. Verify the requested artifact exists and contains the expected
   work before accepting it or passing its path downstream.
4. **Verify & report**: For code or file edits, inspect `git status` /
   `git diff` and run host tests independently before signing off. For read-only
   reviews, spot-check only P0/P1 and disputed findings locally. Always return a
   concise summary alongside `session_id` and `conversation_url`.

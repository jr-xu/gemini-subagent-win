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
  with structured `host_commands` control, `request_id` idempotency, 165s sync
  wait cap, zero-token CLI `dock wait`, and automatic `result.md` reconciliation.
---

# Gemini Subagent

Offload token-heavy workspace work to the user's signed-in **Primary Windows
Gemini Desktop** (`<install-dir>`) via the `gemini-subagent` MCP server.

Tasks run in **Task Mode Fast-Submit Concurrent Mode** (`cwd` required on new
tasks, default `model: "neon"`): the server borrows Gemini Desktop briefly
(~5s) to submit and capture `conversation_id`, restores the previous view, and
detects completion when `<cwd>\.gemini-bus\dock\<task_id>\result.md` is written
and stable (with UIA reply fallback if Gemini replies only in chat).

**Token-offloading first**: Keep the host an ultra-thin control plane and final
gate. Move heavy reading, exploration, adversarial cross-verification, and
cross-track synthesis to `gemini.app`. Never pre-read large files, ingest bulky
intermediate reports, or spawn host LLM agents for polling, slice verification,
synthesis, or automatic local fallback. Skip delegation only for trivial 1-step
lookups, exact tiny single-file edits, or local-only tools/credentials/pushes.

## Execution Rules

1. **Preflight & scope (`gemini_dock_info`)**:
   - Call `gemini_dock_info` on the first use in a session or after any error.
     Check `ok`, `default_model: "neon"`, `bus_worker_alive`,
     `mounted_folders`, `has_doc`, `has_input`, `iconic`, `busy`, and
     `active_task_ids`.
   - `needs_login: true` → ask the user to sign in first. `busy: true` → wait
     until idle before dispatching a batch.
   - Keep Gemini Desktop **unminimized in the background** behind other windows
     during long/parallel runs. With `iconic: true, has_input: false`, Chromium
     may be suspended (`startup_timeout` / stalled watchers) — ask the user to
     restore it. With `iconic: false, has_input: false`, inspect
     `controls_summary` and `url` for a blocking modal and ask the user to
     dismiss it.
   - **Never fan out on an unmounted folder**: If `<cwd>` is missing from
     `mounted_folders`, dispatch **one** probe task first so the user can finish
     the 1-time `关联文件夹 -> 允许` approval without blocking sibling tabs.
   - **Model & slice sizing**: Keep default `model: "neon"` (omit `model` on
     follow-ups to inherit); never pick `"auto"`, `"helium"`, or `"carbon"`
     unless requested. Plan cohesive parallel slices from lightweight signals
     (file trees, LOC counts, boundaries): target **~1,500–2,500 core LOC** per
     slice (exclude bulky tests unless targeted), with `timeout: 900`–`1500`
     for deep reviews.

2. **Workspace `cwd`, permissions & isolation**:
   - `gemini_run_task` requires `prompt` and absolute local `cwd`;
     `gemini_followup` inherits `cwd` and `model` from `session_id`.
   - **Structured permissions (`host_commands`)**:
     - **Read-only / file-only tasks**: pass `"host_commands": false` (skips
       `BusWorker` startup, skips adding `<cwd>` to `attached_projects`, omits
       `.gemini-bus/in/` command instructions, and tells Gemini to use native
       file tools only).
     - **Tasks needing host commands** (tests, builds, git, scripts): keep
       default `"host_commands": true`. The server auto-starts `BusWorker`,
       syncs `<cwd>\.gemini-bus\`, and instructs Gemini to write UTF-8 JSON to
       `<cwd>\.gemini-bus\in\<unique_id>.json`, wait ~1–2s, and read
       `out\<unique_id>.json` / `logs\<unique_id>.log`.
   - To protect a live repo during read-only reviews, mirror a read-only
     snapshot (preserving `.gemini-bus/`). For parallel write/command tasks in
     one worktree, assign distinct `.gemini-bus/in/` ID prefixes and run
     cross-file builds/tests centrally (or isolate heavy coupled edits in
     separate `git worktree` clones).
   - **Scoped cleanup**: After finishing, remove/`gemini-bus.cmd detach <cwd>`
     only the temporary snapshots or worktrees created by this run.

3. **Contract-first brief & incremental progress (`draft.md` -> `result.md`)**:
   - New chats (`new_chat: true`) start cold. State: goal, exact core files (or
     upstream `result_path`s), editable files, explicit exclusions, known
     intentional behavior, invariants, acceptance checks, failure modes, and
     expected `result.md` format (concise 2–4 KB brief; avoid line-by-line
     pseudocode). **Never include secrets** in briefs or follow-ups.
   - **Incremental `draft.md` + single final `result.md`**: For long tasks,
     instruct Gemini to write incremental notes/evidence to the sibling
     `draft.md` in the task handoff directory (preserved and reported as
     `draft_path` / `draft_bytes` on timeout) and write `result.md` **once when
     completely finished** (never write partial drafts to `result.md`, because
     the watcher completes as soon as `result.md` is non-empty and stable). For
     long reports, require a top digest (< 8 KB) and a standalone trailing
     `DONE` line to confirm non-truncated completion.

4. **Dispatch, idempotency, zero-token wait & circuit-breaking**:
   - **Default async path (`wait: false`)**: Prefer `"wait": false` with a
     unique `"request_id"` (1–128 chars) and realistic `"timeout"` (600–1500s).
     Submission returns in ~5s with `task_id`, `session_id`, `conversation_url`,
     and `result_path`. Keep the MCP server running while watchers are active.
     (If `"wait": true` is used without shell access, the server hard-caps sync
     waiting at **165s** and detaches longer tasks to background returning
     `status: "running", sync_wait_capped: true` rather than tripping client
     ~3-minute RPC timeouts.)
   - **Zero-token wait (default for 1..N tasks)**: Run a background shell call:
     ```powershell
     <install-dir>\gemini-bus.cmd dock wait <task_id...> [--any] [--timeout 900] --json
     ```
     It reconciles `result.md` and omits `reply_text`. Use `--any` for
     streaming handoff as each track finishes.
   - **Idempotent retries & sessions**: Reusing the same `request_id` with
     identical params replays the existing task cleanly without duplicate chats
     (mismatched params return `request_id_conflict`). Omit `session_id` (or
     pass `new_chat: true`) for a fresh chat; use `gemini_followup` with
     `session_id` to continue (`gemini_list_sessions` if unknown). Never spin
     up LLM polling loops or blind duplicate `new_chat: true` retries.
   - **Circuit-breaking & retries**: Stop dispatching sibling tracks
     immediately on `dock_busy`. Never broadcast concurrent `gemini_cancel_task`
     storms (after one cancel, wait for terminal status; omit `task_id` only to
     stop all active tasks in this server). On task timeout/failure, check
     `draft_path` for partial work and retry narrowed or longer-timeout slices
     on `gemini.app` first. After **2 consecutive identical infra/UIA
     failures** (e.g. `startup_timeout`, `conversation_not_found`,
     `window_blocked_by_approval`), stop dispatching, run `gemini_dock_info`,
     and report the blocker — do not auto-fallback to heavy local host analysis
     without user approval.

5. **Multi-stage pipelines (zero-copy handoff & tree-reduce)**:
   - Delegate Stage-2 adversarial cross-verification (checking `tests/`
     contracts and re-reading source without trusting primary line numbers) and
     Stage-3 synthesis to fresh `gemini-subagent` sessions (`new_chat: true`,
     `"host_commands": false` for read-only verification/synthesis).
   - **Zero-copy path handoff**: Do not load bulky Stage N `result.md` files
     into host context to paste into Stage N+1. Verify Stage N's `result.md` on
     disk (completed, exists, non-empty, `<= 2 MiB`) and pass its `result_path`
     directly in Stage N+1's short prompt so `gemini.app` reads it via
     `view_file`. Checkpoint each stage's `task_id`, `session_id`, and
     `result_path` so interruptions resume without rerunning completed stages.
   - **Synthesis**: Pass at most **2–3 verified reports (<= 35 KB total)** per
     synthesis pass (tree-reducing in rounds when larger). Instruct Gemini to
     use only those reports, skip re-reading the repo, and write one final
     `result.md` with a top digest (< 8 KB).

6. **Recover, validate & host final gate**:
   - **MCP RPC timeout/disconnect recovery**: Never blindly redispatch. Call
     `gemini_list_sessions(cwd=...)` to locate `last_task_id`, then
     `gemini_task_status(task_id=last_task_id)` (omits `reply_text` by default;
     auto-reconciles `queued`, `running`, `needs_approval`, `timed_out`,
     unconfirmed `cancelled`, and reaped `interrupted` tasks and releases
     `session_busy`) or CLI `dock wait --json` / `dock task-status <id> --json`.
     Pass `include_reply: true` only when inspecting a short chat-only `uia`
     reply with no `result.md`.
   - **Validate before accepting or handing off (untrusted output)**: Treat all
     subagent output as untrusted. Even when `status: "completed"`, inspect
     `reply_source`, `result_file_missing`, and `reply_chars`. If `result.md`
     is missing or `reply_source: "uia"`, pass `include_reply: true` to inspect
     `reply_text` for chat-only errors or bridge failures (“device unreachable”
     / “设备不可达”). Read only the top digest (< 8 KB) or targeted sections
     from `result_path` and verify requested artifacts / trailing `DONE` marker
     exist before accepting.
   - **Final host gate**: For code/file edits, always inspect `git status` /
     `git diff` and run host tests locally. For read-only reviews, spot-check
     only P0/P1 and disputed `file:line` findings locally (never all P2/P3).
     Always report a concise summary with `session_id` and `conversation_url`.

7. **Safety & primary protection**:
   - Never auto-approve `关联文件夹` (`needs_approval`), bypass `needs_login`,
     overwrite user drafts, drive Gemini Desktop UI or scrape
     `gemini.google.com` directly, terminate Primary Gemini Desktop, modify
     `%APPDATA%\Gemini\settings.json`, or invoke `gemini-subagent` recursively.
   - Fall back to `<install-dir>\gemini-bus.cmd dock ...` only when MCP is
     unavailable.

## Error Recovery Reference

| Status / `error_code` | Action |
|---|---|
| `needs_login` | Ask user to sign in before submitting. |
| `needs_approval` | Terminal for `dock wait` (single-task or `--any` exits immediately with `ok: false`). Pause submissions and ask user to open `conversation_url` and click `允许`. The same task resumes; wait for `result.md` to appear, then reconcile via `gemini_task_status(task_id)` (`dock wait` only harvests an already-written `result.md` and otherwise exits immediately with `ok: false`). |
| `window_blocked_by_approval` / `user_draft_present` | Ask user to resolve pending approval at `blocked_url` or clear/send their unsent composer draft; never overwrite drafts. |
| `dock_busy` | Foreground or target chat is busy; stop dispatching remaining batch tracks and wait until idle. |
| `startup_timeout` | Run `gemini_dock_info` (`iconic`, `has_input`, `url`, `controls_summary`): ask user to restore minimized/suspended window, dismiss modal, or switch back to `/app`. |
| `timed_out` / `interrupted` (`owner_exited`, `stale_lease_expired`) | Call `gemini_task_status(task_id)` first to reconcile any late `result.md` and check `draft_path`; otherwise inspect `conversation_url` or retry narrowed/longer-timeout slice with `wait: false`. |
| `cancel_unconfirmed` (`stop_confirmed: false`, `stop_unconfirmed`, `stop_lock_timeout`) | If `finished_at: ""`, Gemini may still be finishing — wait and re-check via `gemini_task_status(task_id)` or retry `gemini_cancel_task` serially once; no parallel cancel storms. |
| `session_busy` | Active or unconfirmed-cancelled task on `session_id`; call `gemini_task_status(task_id)` to reconcile, wait, cancel serially, or start `new_chat: true`. |
| `request_id_conflict` | `request_id` was already used with different parameters (`existing_task_id`); inspect that task or pick a fresh `request_id`. |
| `conversation_not_found` / `conversation_switch_mismatch` | Verify Gemini Desktop is not minimized/suspended (`gemini_dock_info`), then retry or start `new_chat: true`. |
| `worker_not_running` / `config_error` | Ask user to run `<install-dir>\一键启用.cmd` (`gemini-bus.cmd start`) or repair `<install-dir>\state\config.json` (or pass `host_commands: false` if no commands are needed). |
| `invalid_cwd` / `invalid_result_file` / `result_too_large` | Fix non-absolute/disallowed `cwd`, or inspect `<result_path>` (must be a regular non-symlink file `<= 2 MiB`). |

---
name: gemini-subagent
description: >-
  Delegate self-contained workspace tasks — coding, debugging, test authoring,
  research, deep reviews/audits, planning, drafting, or multi-turn problem
  solving — to Primary Windows Gemini Desktop via the `gemini-subagent` MCP
  server (`gemini_run_task`, `gemini_followup`, `gemini_list_sessions`,
  `gemini_task_status`, `gemini_dock_info`, `gemini_cancel_task`). Runs in
  Task Mode Fast-Submit Concurrent Mode (`cwd` required, default `model: "neon"`)
  with pure-file `.gemini-bus/` host command execution, sync (`wait: true`) or
  async (`wait: false`) submission, and automatic `result.md` reconciliation.
---

# Gemini Subagent

Delegate workspace tasks to the user's signed-in **Primary Windows Gemini
Desktop** (`<install-dir>`) via the `gemini-subagent` MCP server.

Tasks run in **Task Mode Fast-Submit Concurrent Mode** (`cwd` required on new
tasks, default `model: "neon"`): the server borrows Gemini Desktop briefly
(~5s) to submit and capture `conversation_id`, restores the previous view, and
tracks `<cwd>\.gemini-bus\dock\<task_id>\result.md` (synchronously when
`wait: true`, or via a server background watcher when `wait: false`, with UIA
reply fallback if Gemini replies only in chat).

## Core Rules

1. **Delegation & orchestrator boundary**:
   - **Delegate to `gemini-subagent`**: self-contained workspace work — deep
     code/architecture reviews, audits, research, planning, drafting,
     multi-turn analysis, and bounded coding, debugging, or test authoring on
     explicitly assigned files. Skip delegation for trivial 1-step lookups or
     exact single-file edits faster to do inline.
   - **Keep in the main agent**: requirements alignment, task decomposition,
     workspace/worktree isolation, final sign-off, independent `git diff` +
     host test verification for code edits, and local spot-checking of P0/P1 or
     disputed findings for read-only reviews.
   - **Multi-stage heavy read-only work**: For broad multi-track reviews or
     audits, continue delegating heavy repo-reading follow-on stages — such as
     Tier-1 adversarial cross-verification (checking `tests/` contracts first,
     verifying each sub-claim independently, and re-reading source without
     trusting primary line numbers/counts) or cross-track synthesis — to
     independent `gemini-subagent` sessions (`new_chat: true`) rather than
     re-reading the full repository inside the host orchestrator.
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
4. **Sync (`wait: true`) vs. async (`wait: false`)**:
   - Many MCP clients enforce a ~3-minute per-call RPC timeout regardless of
     `timeout` or `dock_task_timeout`.
   - **Short single tasks (<2 min, ~1–4 files)**: Use default `"wait": true`
     with `"timeout": 150` (<= 165s).
   - **Long tasks (>2 min) and ALL parallel fan-outs**: Always pass
     `"wait": false` with `"timeout": 600`–`900`. Submission returns in ~5s
     with `status: "running"`, `task_id`, `session_id`, `conversation_url`, and
     `result_path`; collect results later via `gemini_task_status(task_id)`.
5. **Parallel dispatch, prompting & isolation**:
   - **Never fan out on an unmounted folder**: Check `mounted_folders` via
     `gemini_dock_info` first. If `<cwd>` is missing, send **one** task first
     so the user can complete the 1-time `关联文件夹 -> 允许` approval without
     causing `window_blocked_by_approval` on sibling tabs.
   - **Self-contained, contract-first prompts**: New chats start cold — specify
     the goal, owned files, invariants, forbidden touches, and expected
     `result.md` format (concise 2–4 KB brief; avoid line-by-line pseudocode).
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
7. **Safety, sessions & low-cost async orchestration**:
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
   - **Low-cost async waiting & circuit-breaking**: Wait for `wait: false`
     tasks with non-busy delays or zero-cost disk checks on `result_path`,
     calling `gemini_task_status` once outputs land or on long stalls — never
     spin up repeated cold-start LLM polling agents. Keep submissions
     single-shot (no blind duplicate `new_chat: true` retries), stop sibling
     dispatch immediately on `dock_busy`, never broadcast concurrent
     `gemini_cancel_task` storms, and gate downstream stages on verified
     non-empty outputs.

## Step 1: Preflight (When State Is Unknown)

Call `gemini_dock_info` on the first call in a session or after any error:
- Verify `ok: true`, `default_model: "neon"`, `bus_worker_alive`,
  `mounted_folders`, `has_doc`, `has_input`, `iconic`, and `active_task_ids`.
- `needs_login: true` / `needs_approval: true` → stop and ask the user to sign
  in or resolve the pending approval card before submitting.
- `busy: true` → wait until idle (or confirm Gemini Desktop is backgrounded)
  before dispatching a batch; abort remaining sibling submissions on `dock_busy`.
- `iconic: true` and `has_input: false` → driver attempts stealth wake and
  fails fast (~15s) with `startup_timeout` if Chromium stays suspended; ask the
  user to restore the minimized window once.
- `<cwd>` missing from `mounted_folders` → send ONE task first and wait ~45–60s
  before the first `gemini_task_status` check so the approval probe lands on
  `needs_approval`. After the user clicks `允许`, Gemini resumes that same task
  and `gemini_task_status` reconciles its `result.md`.

## Step 2: Invoke MCP Tools

- **Long task or parallel fan-out (default for heavy work)**:
  ```json
  {"prompt": "<self-contained brief>", "cwd": "<project-dir>", "new_chat": true, "wait": false, "timeout": 600}
  ```
  Keep the MCP server running while background watchers are active; even after
  restarts or late writes, `gemini_task_status` reconciles valid `result.md`.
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
  - `gemini_task_status` (`task_id`): returns status, `stop_confirmed`,
    `reply_source` (`result_file` or `uia`), and `reply_text`; **automatically
    reconciles valid `result.md`** for `queued`, `running`, `needs_approval`,
    `timed_out`, unconfirmed `cancelled`, and reaped `interrupted`
    (`owner_exited` / `stale_lease_expired`) tasks and releases `session_busy`.
    For lightweight status checks or batch `result.md` reconciliation, set
    `include_reply: false` to omit `reply_text` and retain `summary`, metadata,
    and `reply_chars`. Omit the option to get the full reply.
  - `gemini_cancel_task` (optional `task_id`): cancel one task without
    disturbing siblings (omitting `task_id` stops all active tasks in this
    server).

## Step 3: Recover, Verify & Report Back

1. **MCP client RPC timeout recovery (`timed out` / `context deadline exceeded`)**:
   Never blindly launch duplicate `new_chat: true` retries or parallel cancels.
   Call `gemini_list_sessions(cwd=...)` to find `last_task_id`, then call
   `gemini_task_status(task_id=last_task_id)` to reconcile `result.md`. If
   `status: "cancelled"` with `stop_confirmed: false` (`finished_at: ""`),
   Gemini may still be finishing — wait and re-check `gemini_task_status`
   before cancelling serially.
2. **Error handling reference**:

| Status / `error_code` | Action |
|---|---|
| `needs_login` / `needs_approval` | Ask user to sign in or open `conversation_url` and click `允许` once; never bypass. After approval, `gemini_task_status` auto-reconciles `result.md`. |
| `window_blocked_by_approval` / `user_draft_present` | Ask user to resolve the pending approval at `blocked_url` or clear/send their unsent composer draft; never overwrite drafts. |
| `dock_busy` | Foreground or target conversation is busy; stop dispatching remaining batch tracks and wait until idle. |
| `startup_timeout` | Check `gemini_dock_info` (`iconic`, `has_input`, `url`, `controls_summary`): ask user to restore a minimized/suspended window or switch back to `/app`. |
| `timed_out` / `interrupted` (`owner_exited`, `stale_lease_expired`) | Call `gemini_task_status(task_id)` first to reconcile any late `result.md`; otherwise inspect `conversation_url` or retry with `wait: false` and a higher `timeout`. |
| `cancel_unconfirmed` (`stop_confirmed: false`, `stop_unconfirmed`, `stop_lock_timeout`) | Avoid parallel cancel storms; check `gemini_task_status(task_id)` or retry `gemini_cancel_task` serially once. |
| `session_busy` | Active or unconfirmed-cancelled task on `session_id`; call `gemini_task_status(task_id)` to reconcile, wait, cancel serially, or start `new_chat: true`. |
| `conversation_not_found` / `conversation_switch_mismatch` | Verify Gemini Desktop is not minimized/suspended, then retry or start `new_chat: true`. |
| `worker_not_running` / `config_error` | Ask user to run `<install-dir>\一键启用.cmd` (`gemini-bus.cmd start`) or repair `<install-dir>\state\config.json`. |
| `invalid_cwd` / `invalid_result_file` / `result_too_large` | Fix non-absolute/disallowed `cwd`, or inspect `<result_path>` (must be a regular non-symlink file <= 2 MiB). |

3. **Verify & report**: For code or file edits, inspect `git status` /
   `git diff` and run host tests independently before signing off. Always
   return a concise summary alongside `session_id` and `conversation_url`.

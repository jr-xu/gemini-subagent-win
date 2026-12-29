---
name: gemini-subagent
description: >-
  Delegate any general-purpose workspace task — coding, debugging, testing/builds,
  research, second-opinion reviews, audits, planning, drafting, or multi-turn
  problem solving — to Primary Windows Gemini Desktop via the `gemini-subagent`
  MCP server (`gemini_run_task`, `gemini_followup`, `gemini_list_sessions`,
  `gemini_task_status`, `gemini_dock_info`, `gemini_cancel_task`). Runs in
  Primary Gemini Desktop Task Mode Fast-Submit Concurrent Mode (`cwd` required
  on new tasks, default `model: "neon"`) with pure-file `.gemini-bus/` host
  command execution, sync (`wait: true`) or non-blocking async (`wait: false`)
  submission, and automatic `result.md` disk reconciliation.
---

# Gemini Subagent

Delegate end-to-end engineering, research, review, writing, or multi-turn
workspace tasks to Primary Windows Gemini Desktop (`<install-dir>`)
via the `gemini-subagent` MCP server.

Every task runs on the user's signed-in **Primary Gemini Desktop** in **Task
Mode Fast-Submit Concurrent Mode** (default `model: "neon"`, `cwd` required for
new tasks): the orchestrator borrows Gemini Desktop non-intrusively for ~5s to
submit and capture the `conversation_id`, restores the previous view
immediately, and tracks `<cwd>\.gemini-bus\dock\<task_id>\result.md` on disk
(either synchronously when `wait: true`, or via a server background watcher when
`wait: false`).

## Core Rules

1. **General-purpose workspace subagent & clear orchestrator boundary**:
   - **`gemini-subagent` owns**: self-contained workspace tasks — deep code /
     architecture reviews and second-opinion audits, research, planning /
     drafting, multi-turn discussions, and bounded coding / debugging /
     independent test authoring within explicitly assigned files.
   - **Main agent (orchestrator) owns**: requirements alignment, multi-wave DAG
     decomposition (`dag-flow`), `git worktree` / snapshot isolation,
     final sign-off on P0/P1 & disputed findings, independent diff verification
     for code edits, branch merging, and host-wide verification gates — never
     delegate orchestration, code-change acceptance, or final sign-off to
     `gemini-subagent`.
   - **Tiered verification for large read-only reviews**: for broad multi-track
     read-only reviews, you may delegate Tier-1 adversarial cross-verification
     of each primary report to an independent `gemini-subagent` (`new_chat:
     true`) with 3 hard rules — (a) check `tests/` for explicit contract
     assertions before accepting a bug, (b) verify every sub-claim
     independently, and (c) re-read source directly without trusting primary
     line numbers/function names/counts — then have the main agent spot-check
     only the filtered P0/P1 and disputed findings locally (running any quick
     repro command directly). For code-modifying tasks, always perform full
     local `git diff` review and host test verification.
   - **Routing alongside code-only executors** (e.g., `codex-handoff`): route
     read-only reviews, audits, research, design discussions, and long
     multi-turn tasks to `gemini-subagent` (and skip delegation for trivial
     1-step lookups or exact single-file edits faster to do inline); during
     implementation waves, either executor (or both in disjoint worktrees) may
     implement contract-locked slices.
2. **Always provide `cwd` on new tasks (`.gemini-bus/` always enabled)**:
   - `gemini_run_task` requires both `prompt` and `cwd` (an absolute local
     project path). `gemini_followup` automatically inherits `cwd` and `model`
     from the existing `session_id`.
   - Each task ensures the background `BusWorker` daemon is running, syncs
     `<cwd>\.gemini-bus\` (`in/`, `out/`, `logs/`, `INSTRUCTIONS.md`), adds
     `.gemini-bus/` to `.git/info/exclude`, writes the full brief to
     `<cwd>\.gemini-bus\dock\<task_id>\prompt.md`, and collects the final report
     from `result.md` (with automatic UIA reply fallback if Gemini answers only
     in chat).
   - **Clean up temporary workspaces**: When running against a disposable
     directory or read-only snapshot, run `gemini-bus.cmd detach <cwd>` once
     done so `attached_projects` does not accumulate stale directories.
3. **Always keep model `"neon"` (the default)**: New conversations default to
   `"neon"` and follow-ups inherit the session's saved model. Omit `model` (or
   pass `"neon"`); NEVER select `"auto"`, `"helium"`, or `"carbon"` unless the
   user explicitly asks for another model.
4. **Choose sync (`wait: true`) vs async (`wait: false`) to avoid 3-min MCP RPC timeouts**:
   - Many MCP clients (including Antigravity) enforce a **~3-minute (`3m0s`)
     hard per-tool-call deadline** (`context deadline exceeded`), regardless of
     `timeout: 600` or `dock_task_timeout`.
   - **Short single tasks (< 2 min, ~1–4 files)**: Use default `"wait": true`
     and pass `"timeout": 150` (<= 165s) so the server finishes or times out
     cleanly before the MCP host aborts the RPC.
   - **Long tasks (> 2 min: deep reviews, multi-file edits, builds/tests) and
     ALL parallel multi-task fan-outs**: ALWAYS pass **`"wait": false`** (with
     `"timeout": 600`–`900` for the server's background watcher). Each call
     finishes fast-submit in ~5s and immediately returns `status: "running"`,
     `task_id`, `session_id`, `conversation_url`, and `result_path` — zero risk
     of hitting the 3-minute MCP RPC ceiling. Collect results via
     `gemini_task_status(task_id)` using non-busy waits (`schedule` timer or
     workflow poll).
   - *(If the MCP server rejects `wait` as an unexpected parameter, the client
     is still connected to a pre-update MCP process — ask the user to reconnect
     the MCP server, or keep synchronous slices strictly < 2 min until
     reconnected.)*
5. **Parallel multi-task dispatch & clean division of labor**:
   - **Never fan out on an unmounted folder**: Before launching multiple
     parallel tasks, verify `<cwd>` is already in `mounted_folders` (via
     `gemini_dock_info`). If `<cwd>` is new, send **one single task** first so
     the user can complete the 1-time `关联文件夹 -> 允许` approval without
     triggering `window_blocked_by_approval` on sibling tabs.
   - **Contract-first briefs (avoid line-by-line pseudocode)**: Specify exact
     contracts, invariants, disjoint file ownership, forbidden touches, and
     acceptance checks (aim for concise 2–4 KB briefs) and let Gemini choose
     local implementation details after reading the code.
   - **Read-only vs command tasks (explicit template override)**: The server
     prepends generic `.gemini-bus/in/` host-command instructions to every
     `prompt.md`. For read-only reviews, audits, and research, start the Task
     Prompt with an explicit override line (`"READ-ONLY TASK: do not modify
     project files and do not queue commands via .gemini-bus/in/; use native
     view_file/search only and write your final report only to <result_path>."`)
     so Gemini skips the command queue cleanly without needing extra MCP flags.
   - **Balance parallel tracks & timeouts**: Partition review tracks by **file
     count and navigation hops** (not line count alone), keep primary review
     prompts focused on production code with targeted test spot-checks, and use
     `timeout: 900` for heavy 10+ file tracks so long tails do not time out
     mid-write. When self-reviewing a live repo hosting `gemini-subagent`,
     mirror `HEAD` into a mounted read-only snapshot (preserving `.gemini-bus/`)
     and run `gemini-bus.cmd detach <snapshot>` when done.
   - **Decouple parallel command self-checks**: When sibling write/build tasks
     share a worktree, assign distinct `.gemini-bus/in/` ID prefixes per task
     (e.g. `p0ui_`, `p0core_`), keep self-checks side-effect-free on owned files,
     and run cross-file builds/integration tests centrally. For heavy coupled
     refactors, isolate siblings in separate `git worktree` clones.
6. **Pure-file `.gemini-bus/in/` host execution in Task Mode**:
   - Inside Gemini Desktop Task Mode, native `write_to_file` / `view_file` work
     reliably while sandboxed shell commands may be blocked.
   - When asking Gemini Task Mode to run host commands (tests, builds, python,
     node, git, scripts), remind it to write a UTF-8 JSON request to
     `<cwd>\.gemini-bus\in\<unique_id>.json`
     (`{"id":"<id>","cwd":"<cwd>","cmd":"<command>"}` or `engine` + `script`),
     wait ~1–2s, and read `<cwd>\.gemini-bus\out\<unique_id>.json` (and
     `logs\<unique_id>.log` if needed) via `view_file`.
7. **1-time folder approval & primary protection (never bypass)**:
   - A brand-new workspace not yet listed in
     `%LOCALAPPDATA%\Gemini\connected_folders.json` pauses quietly inside its
     Task Mode conversation on `关联文件夹` (`跳过` / `允许`) and returns
     `status: "needs_approval"` with `conversation_url`. Ask the user to open
     `conversation_url` and click `允许` once; NEVER auto-approve or bypass
     `needs_login`.
   - Never drive Gemini Desktop UI or scrape `gemini.google.com` directly. Fall
     back to `<install-dir>\gemini-bus.cmd dock ...` only if MCP is
     unavailable. Never invoke `gemini-subagent` recursively from inside a
     delegated Gemini task. Primary Gemini Desktop is never terminated and
     `%APPDATA%\Gemini\settings.json` is strictly read-only.
8. **Session discipline**:
   - Omit `session_id` (or set `new_chat: true`) to start a **brand-new
     independent conversation**.
   - Use `gemini_followup` with an existing `session_id` to continue the **exact
     same conversation** (inherits `cwd` and `model`). Call
     `gemini_list_sessions` first if `session_id` is not in context.
9. **`/run-workflow` orchestration discipline**:
   - Keep lightweight MCP dispatch (`wait: false`, ~5s each) and completion
     waiting (`schedule` + direct disk `result.md` / `gemini_task_status`) in
     the main conversation; reserve `/run-workflow` parallel fan-out for heavy
     multi-agent phases (such as concurrent verification or synthesis) instead
     of spawning repeated cold-start polling agents every 60–90s.
   - When orchestrating inside a workflow script: reuse **one** lightweight
     dispatcher agent for sequential `wait: false` submissions and **one**
     reused status-inspector agent rather than creating a fresh agent per track
     or poll tick; wait via zero-token Python checks on `result.md` and call
     `gemini_task_status` only after tracks land on disk (or after a long stall
     threshold such as 480–540s).
   - Stream per-track handoff into downstream verification immediately as each
     track lands (`asyncio.create_task`) rather than blocking behind a
     full-wave barrier on the slowest track; emit a compact verified
     `digest.json` (<15 KB) alongside raw outputs so the main agent reads
     results in one turn without truncation.
   - Keep dispatcher agents single-shot per track: submit once, inspect status
     once, and return raw metadata — **never** let workflow dispatchers
     autonomously spawn duplicate `new_chat: true` retries, blast remaining
     tracks after a `dock_busy` failure, or broadcast concurrent
     `gemini_cancel_task` storms.
   - Gate downstream verification/aggregation phases on verified non-empty
     `reply_text` / `result.md` so failed tracks never burn downstream tokens.

## Step 1: Preflight (When State Is Unknown)

Call `gemini_dock_info` (via `gemini-subagent` MCP) on the first call in a
session or after any error, and apply these decision gates before dispatching:
- Confirm `ok: true`, `default_model` (`"neon"`), `bus_worker_alive`,
  `mounted_folders`, `url`, `has_doc`, `has_input`, `iconic`, and
  `active_task_ids`.
- `needs_login: true` → stop and ask the user to sign in to Gemini Desktop.
- `needs_approval: true` → stop and ask the user to resolve the pending approval
  card in Gemini Desktop before submitting new tasks.
- `busy: true` → if Gemini Desktop is actively in the foreground (or right after
  the user clicked `允许`), wait until `busy: false` or confirm Gemini Desktop
  is backgrounded/cloaked before launching a parallel batch; stop dispatching
  remaining sibling tracks immediately if any submission returns `dock_busy`.
- `iconic: true` and `has_input: false` → Gemini Desktop is minimized; the
  driver attempts stealth wake and fails fast (~15s) with a descriptive
  `startup_timeout` `error_message` if Chromium stays suspended — if that
  happens, ask the user to restore the Gemini Desktop window once.
- Target `<cwd>` missing from `mounted_folders` → send ONE task first (never
  parallel fan-out) and wait ~45–60s before the first `gemini_task_status`
  check so the background approval probe cleanly lands on `needs_approval`.
  Once the user clicks `允许`, Gemini resumes that exact task and writes its
  original `result.md`, which `gemini_task_status(task_id)` auto-reconciles.
- `gemini_run_task` / `gemini_followup` auto-start `BusWorker` if stopped and
  fail fast with `error_code: "worker_not_running"` if auto-start fails.

## Step 2: Prepare Prompt & Invoke MCP Tools

Because a new conversation starts cold with zero context from the current chat,
write a self-contained prompt specifying exact goal, owned files/targets,
forbidden touches, whether `.gemini-bus/in/` commands are needed or forbidden,
and expected output format for `<result_path>`.

### Choose the right call

- **Long task (> 2 min) or parallel multi-task fan-out (recommended default for heavy work)**:
  Submit non-blocking with `"wait": false` (omit `model` to stay on `"neon"`):
  ```json
  {
    "prompt": "<self-contained task instructions>",
    "cwd": "<project-dir>",
    "new_chat": true,
    "wait": false,
    "timeout": 600
  }
  ```
  Returns quickly (~5s) with `status: "running"`, `task_id`, `session_id`,
  `conversation_url`, and `result_path`. Wait via `schedule` (e.g. 60–90s) and
  poll `gemini_task_status(task_id)` until terminal (`completed`, `failed`,
  `timed_out`, `needs_approval`, `needs_login`, `cancelled`, `interrupted`).
  Note: keep the MCP server running while background watchers are active; even
  across restarts or late timeout writes, `gemini_task_status` reconciles valid
  `result.md` files on disk.

- **Short single task (< 2 min)**:
  ```json
  {
    "prompt": "<focused task instructions>",
    "cwd": "<project-dir>",
    "new_chat": true,
    "timeout": 150
  }
  ```

- **Follow-up in an existing conversation** (also supports `"wait": false`):
  ```json
  {
    "session_id": "<session_id>",
    "prompt": "<follow-up instructions or questions>",
    "wait": false,
    "timeout": 600
  }
  ```

- **Recover / inspect / cancel**:
  - `gemini_list_sessions` (`limit`, optional `cwd`): list tracked `session_id`
    <-> `conversation_id` / `conversation_url` mappings in SQLite.
  - `gemini_task_status` (`task_id`): fetch status, `stop_confirmed`, summary,
    `reply_source`, and `reply_text`; **automatically reconciles valid
    `result.md` on disk** for `queued`, `running`, `needs_approval`,
    `timed_out`, unconfirmed `cancelled`, and reaped `interrupted`
    (`owner_exited` / `stale_lease_expired`) tasks and releases `session_busy`.
  - `gemini_cancel_task` (optional `task_id`): cancel a specific task by
    `task_id` without disturbing siblings (or omit `task_id` to stop all active
    tasks in this server).

## Step 3: Verify Output, Recover Cleanly & Report Back

1. **Recovery SOP for MCP client RPC timeout (`timed out` / `context deadline exceeded`)**:
   - **NEVER** blindly launch duplicate `new_chat: true` retries or broadcast
     parallel `gemini_cancel_task` calls across tracks.
   - Call `gemini_list_sessions(cwd=...)` to locate `last_task_id`, then call
     `gemini_task_status(task_id=last_task_id)`.
   - `gemini_task_status` automatically reconciles `result.md` if Gemini already
     finished (including after `timed_out` or restart-reaped `interrupted`). If
     it reports `status: "cancelled"` with `stop_confirmed: false`
     (`finished_at: ""`), Gemini Desktop is likely still working in the
     background — wait via `schedule` and re-poll `gemini_task_status(task_id)`
     before deciding to cancel serially.
2. **Inspect response fields & handle error codes**:
   Check `ok`, `status`, `model`, `session_id`, `conversation_id`,
   `conversation_url`, `reply_source` (`result_file` or `uia`), and
   `reply_text` (plus `stop_confirmed` on `gemini_task_status` /
   `gemini_cancel_task` responses):
   - `needs_login`: stop and ask the user to sign in to Gemini Desktop.
   - `needs_approval`: ask the user to open `conversation_url` and click `允许`
     once for `<cwd>`; never auto-approve. After approval, Gemini resumes the
     same task and `gemini_task_status(task_id)` auto-reconciles its
     `result.md` once written.
   - `dock_busy`: Gemini Desktop is actively generating in the foreground (or
     in the same target conversation); wait until idle or switch away from the
     foreground busy tab before retrying (do not keep firing remaining tracks in
     a batch).
   - `window_blocked_by_approval`: another tab has an unresolved approval card;
     ask the user to open `blocked_url` (or Gemini Desktop) and resolve it.
   - `user_draft_present`: unsent draft text exists in Gemini Desktop's
     composer; inform the user rather than overwriting it.
   - `startup_timeout`: read `error_message` and call `gemini_dock_info` to
     inspect `iconic`, `has_doc`, `has_input`, `url`, and `controls_summary`.
     If `iconic` is `true` or controls are suspended (`edits: 0`), ask the user
     to restore the minimized window; if stuck on a non-composer page without
     `has_new_chat`, ask the user to switch to `/app`.
   - `timed_out`: server stopped active generation automatically; call
     `gemini_task_status(task_id)` (which reconciles a valid `result.md` if it
     landed right at/after the deadline) or retry with a narrower prompt /
     `wait: false` + higher `timeout`.
   - `interrupted` (`error_code`: `owner_exited` / `stale_lease_expired`): the
     owning MCP/CLI process exited or its lease expired; call
     `gemini_task_status(task_id)` to auto-reconcile `result.md` if Gemini
     finished writing on disk, otherwise inspect `conversation_url` or retry.
   - `status: "cancel_unconfirmed"` (`stop_confirmed: false`, `error_code`:
     `stop_unconfirmed` / `stop_lock_timeout`): window lock contention or UIA
     stop failure prevented confirming stop; avoid parallel cancel storms —
     check `gemini_task_status(task_id)` or retry `gemini_cancel_task` serially
     once.
   - `conversation_not_found` / `conversation_switch_mismatch`: sidebar failed
     to locate or match the target conversation; verify the Gemini Desktop
     window is not minimized/suspended, then retry or start a fresh session
     (`new_chat: true`).
   - `worker_not_running`: background `BusWorker` daemon could not auto-start;
     ask the user to run `<install-dir>\一键启用.cmd` or
     `gemini-bus.cmd start`.
   - `config_error`: `state/config.json` failed to parse (fail-closed); inspect
     and repair `<install-dir>\state\config.json`.
   - `invalid_cwd`: `cwd` was omitted, relative, non-existent, or blocked by
     `allowed_roots` / system directory guards.
   - `session_busy`: another task is active or unconfirmed-cancelled on this
     `session_id`; call `gemini_task_status(task_id)` (which reconciles finished
     `result.md`), wait, cancel serially via `gemini_cancel_task`, or start a
     new conversation (`new_chat: true`).
   - `invalid_result_file` / `result_too_large`: `result.md` was a symlink /
     non-regular file or exceeded 2 MiB; inspect `<result_path>` before
     retrying.
3. **Independent verification**: Never trust self-reports alone when code or
   files were changed — inspect `git status` / `git diff` and run acceptance
   commands independently before signing off.
4. **Report back**: Return a concise summary of Gemini's response along with
   `session_id` and `conversation_url` so the user (or next turn) can inspect
   the conversation in Gemini Desktop or follow up seamlessly.

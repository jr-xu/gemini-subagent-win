---
name: gemini-subagent
description: >-
  Offload token-heavy workspace tasks — deep code/architecture reviews, audits,
  adversarial verification, cross-track synthesis, research, planning, drafting,
  multi-turn analysis, or bounded coding/testing — to Primary Windows Gemini
  Desktop (`gemini.app`) via the `gemini-subagent` MCP server (`gemini_run_task`,
  `gemini_followup`, `gemini_list_sessions`, `gemini_task_status`,
  `gemini_dock_info`, `gemini_cancel_task`) in Task Mode Fast-Submit Concurrent Mode.
---

# Gemini Subagent

Offload token-heavy workspace work to Primary Windows Gemini Desktop (`<install-dir>`) via the `gemini-subagent` MCP server (or CLI fallback when MCP is unavailable). Each task briefly borrows the window (~5s) to submit in Task Mode, restores the view, and detects completion strictly once `<cwd>\.gemini-bus\dock\<task_id>\result.md` is stable and ends with a standalone `DONE` line (with idle auto-nudge up to 2 no-progress / 8 total when `result.md` is missing or lacks `DONE`).

**Token-offloading first**: Keep the host an ultra-thin control plane and final gate. Move heavy reading, adversarial verification, and synthesis to `gemini.app`. Never pre-read large files, ingest bulky intermediate reports, or spawn host LLM agents for polling, slice verification, synthesis, or automatic local fallback. Skip delegation only for trivial 1-step lookups, exact tiny edits, or local-only tools/credentials/pushes.

## Execution Rules

1. **Preflight, model & slices (`gemini_dock_info`)**:
   - Call `gemini_dock_info` on first use or after errors; check `ok`, `default_model`, `bus_worker_alive`, `mounted_folders`, `has_doc`, `has_input`, `iconic`, `busy`, and `active_task_ids`. Keep Gemini Desktop **unminimized in the background** during long/parallel runs.
   - **Cold-start probe**: If `<cwd>` is missing from `mounted_folders`, send **one** probe task first so the user finishes the 1-time `关联文件夹 -> 允许` approval without blocking siblings.
   - **Model & slice sizing**: Omit `model` unless the user explicitly specifies one (inheriting the server's `default_model`); never switch to `auto` or lighter models on your own, and never switch models mid-batch, on retry, or on follow-up. Plan cohesive slices (~1,500–2,500 core LOC; exclude bulky tests unless targeted; `timeout: 900`–`1500`) from file trees, LOC counts, or a Stage-0 discovery task on huge repos.

2. **Workspace `cwd`, permissions (`host_commands`) & isolation**:
   - `gemini_run_task` requires `prompt` and absolute local `cwd`.
   - **Read-only / file-only (`"host_commands": false`)**: Skips `BusWorker` startup, skips adding `<cwd>` to `attached_projects`, omits `.gemini-bus/in/` command instructions, and restricts Gemini to native file tools. If strict command isolation is needed on a repo already in `attached_projects`, run against a dedicated read-only snapshot directory.
   - **Host commands (`"host_commands": true`, default)**: Auto-starts `BusWorker` and syncs `<cwd>\.gemini-bus\`. Instruct Gemini to write UTF-8 JSON to `<cwd>\.gemini-bus\in\<unique_id>.json`, wait ~1–2s, and read `out\<unique_id>.json` / `logs\<unique_id>.log`.
   - For parallel write/command tasks in one worktree, use distinct `.gemini-bus/in/` ID prefixes and run cross-file builds/tests centrally (or separate `git worktree` clones). After finishing, remove/`gemini-bus.cmd detach <cwd>` **only** temporary snapshots/worktrees created by this run.

3. **Brief in English, distinct title & incremental `result.md` + `DONE`**:
   - New chats (`new_chat: true`) start cold. **Write briefs in English**, starting with a distinct short title (used as `Task: <title>` to name the Gemini conversation). State goal, exact core files (or upstream `result_path`s), editable files, exclusions, intentional behavior, invariants, acceptance checks, failure modes, and output format (concise, concrete brief; avoid pseudocode). **Never include secrets.**
   - Require Gemini to create `result.md` right after reading the first core file, append `file:line` / command evidence incrementally, put a top digest (< 8 KB) on long outputs, and append a **standalone `DONE` on the final line only when completely finished**.

4. **Dispatch, idempotency, zero-token wait & circuit-breaking**:
   - **Fast-return dispatch**: `gemini_run_task` and `gemini_followup` always return immediately once submitted (~5s) with `task_id` (`status: "running"`). Pass a unique `"request_id"` (1–128 chars) and realistic `"timeout"` (600–1500s). Keep the MCP server running while watchers are active.
   - **Zero-token wait (default with shell)**: Run a background shell call (0 host tokens, omits `reply_text`, auto-reconciles `result.md`):
     ```powershell
     <install-dir>\gemini-bus.cmd dock wait <task_id...> [--any] [--timeout 900] --json
     ```
     Use `--any` for streaming handoff as each track finishes. **Without shell access**, long-poll `gemini_task_status(task_id, wait_seconds=...)` (bounded up to **165s**, `include_reply: false` by default; cancelling a status call only stops waiting and never stops the running task).
   - **Idempotency & retries**: Reusing `request_id` with identical params replays the existing task (`idempotent_replay: true`); always use a **fresh `request_id`** when narrowing slices or raising timeout. Never spin up LLM polling loops or duplicate `new_chat: true` retries on RPC timeouts.
   - **Circuit-breaking**: Stop sibling dispatches on `dock_busy`. On task timeout/failure, check `result_path` (`result_bytes` / `result_has_done`) to salvage or follow up if complete except a missing `DONE`, else retry narrowed/longer slices on `gemini.app` first. After **2 consecutive identical infra/UIA failures**, stop dispatching, run `gemini_dock_info` plus `<install-dir>\gemini-bus.cmd dock smoke --json` / `doctor --strict --json`, and report blockers without auto-falling back to heavy local analysis.

5. **Multi-stage pipelines (checkpoint, zero-copy & tree-reduce)**:
   - Run Stage-2 adversarial cross-verification (checking `tests/` contracts and re-reading core source) and Stage-3 synthesis in fresh chats (`new_chat: true`, `"host_commands": false` for read-only stages).
   - **Checkpoint & resume**: Persist each track's `stage`, `request_id`, `task_id`, `session_id`, `cwd`, and `result_path` in a host manifest; after interruption or context compaction, reconcile via CLI/status and skip completed tracks.
   - **Zero-copy handoff & synthesis**: Verify Stage N `result.md` on disk (completed, non-empty, `<= 2 MiB`) and pass its `result_path` directly in Stage N+1's prompt (`view_file`) without ingesting bulky reports. Pass `<= 2–3` verified reports (`<= 35 KB` total) per synthesis pass, tree-reducing in rounds when larger, skipping repo re-reads, into one final `result.md` with a `< 8 KB` digest.

6. **Recover, validate & host final gate**:
   - **RPC timeout/disconnect recovery**: Call `gemini_list_sessions(cwd=...)` -> `gemini_task_status(task_id)` (omits `reply_text` by default and auto-reconciles `queued`, `running`, `needs_approval`, `timed_out`, unconfirmed `cancelled`, `ambiguous`/`missing_done_marker` `failed`, and reaped `interrupted` tasks) or CLI `dock wait --json` / `dock task-status <id> --json`. Pass `include_reply: true` only when shell/file access is unavailable and you need a short `result.md` inline.
   - **Untrusted output validation**: Even on `status: "completed"`, read only the top digest (< 8 KB) or targeted sections from `result_path` to confirm requested artifacts, trailing `DONE`, and absence of error/bridge-failure stubs (“device unreachable” / “设备不可达”).
   - **Final host gate**: Inspect `git status` / `git diff` and run host tests locally for edits; spot-check only P0/P1 and disputed `file:line` snippets for reviews. Report a concise summary with `session_id` and `conversation_url`.

7. **Follow up & cancel**:
   - **Follow up**: Call `gemini_followup` with the returned `session_id` (automatically inherits `cwd` and `model`), an English brief, and a fresh `request_id`.
   - **Cancel**: Call `gemini_cancel_task(task_id=...)` once and wait for terminal status — never spam parallel cancels. To cancel **all** active tasks in the current MCP server, explicitly pass `cancel_all: true` (omitting both fails safely).

8. **Safety & primary protection**:
   - Never auto-approve `关联文件夹`, bypass `needs_login`, overwrite user drafts, drive Gemini Desktop UI or scrape `gemini.google.com` directly, kill Primary Gemini Desktop, edit `%APPDATA%\Gemini\settings.json`, or invoke `gemini-subagent` recursively.

9. **CLI fallback (when MCP is unavailable)**:
   - Follow the exact same rules via `python.exe -I -B -X utf8 <install-dir>\gemini_bus\run.py dock ...` (or `<install-dir>\gemini-bus.cmd dock ...`; direct `python.exe` avoids `cmd.exe` metacharacter parsing) and always pass briefs via `--prompt-file <utf8-path>` with `--json`:
     - `gemini_dock_info` → `dock status --json`; `gemini_list_sessions` → `dock sessions --cwd <cwd> --json`
     - `gemini_run_task` → `dock run --detach --prompt-file <brief.md> --cwd <cwd> --new-chat --timeout 1200 --request-id <id> [--no-host-commands] --json` (~5s fast-return `task_id` via a per-task detached watcher; pass `--omit-reply` on synchronous runs without `--detach`)
     - `gemini_followup` → `dock followup --detach <session_id> --prompt-file <brief.md> --request-id <id> --json`
     - Wait / status / cancel → `dock wait <task_id...> [--any] --timeout 900 --json` (re-run with shorter `--timeout` if the host shell has short command limits), `dock task-status <task_id> --json`, `dock cancel <task_id> --json`.

## Error Recovery Reference

| Status / `error_code` | Action |
|---|---|
| `needs_login` | Ask user to sign in before submitting. |
| `needs_approval` | Terminal for `dock wait` (single/`--any` exits with `ok: false`). Pause submissions; ask user to open `conversation_url` and click `允许`. Task resumes; wait for `result.md`, then reconcile via `gemini_task_status(task_id)` (`dock wait` only harvests an already-written `result.md`). |
| `window_blocked_by_approval` / `user_draft_present` | Ask user to resolve pending approval at `blocked_url` or clear/send their unsent composer draft. |
| `dock_busy` | Foreground or target chat is busy; stop sibling dispatches and wait until idle. |
| `startup_timeout` | Check `gemini_dock_info` (`iconic`, `has_input`, `url`, `controls_summary`): ask user to restore minimized window, dismiss modal, or switch to `/app`. |
| `timed_out` / `interrupted` / `missing_done_marker` | Call `gemini_task_status(task_id)` to reconcile late `DONE` and check `result_bytes` / `result_has_done` / `event_log_path`; inspect `result_path` (salvage or follow up if only `DONE` is missing), else retry narrowed/longer slice with a fresh `request_id`. |
| `ambiguous: true` (`send_not_confirmed`, `uia_timeout`, `response_start_timeout`) | Prompt may already have been sent (`send_invoked_at` set). **Do not blindly resend**: inspect `conversation_url` / `event_log_path` and reconcile via `gemini_task_status(task_id)` first (ambiguous failures also auto-reconcile late `result.md`). |
| `recursion_blocked` | Disallowed recursive call (inside host command, `.gemini-bus/`, or `Gemini.exe` child). Stop delegating and report directly. |
| `cancel_unconfirmed` (`stop_confirmed: false`, `stop_unconfirmed`, `stop_lock_timeout`) | If `finished_at: ""`, Gemini may still be finishing — wait and re-check via `gemini_task_status(task_id)` or retry `gemini_cancel_task` serially once. |
| `session_busy` | Active/unconfirmed-cancelled task on `session_id`; reconcile via `gemini_task_status(task_id)`, wait, cancel serially, or start `new_chat: true`. |
| `request_id_conflict` | `request_id` was already used with different params (`existing_task_id`); inspect that task or use a fresh `request_id`. |
| `conversation_not_found` / `conversation_switch_mismatch` | Verify Gemini Desktop is unminimized/responsive (`gemini_dock_info`), then retry or start `new_chat: true`. |
| `worker_not_running` / `config_error` | Ask user to run `<install-dir>\一键启用.cmd` (`gemini-bus.cmd start`) or repair `<install-dir>\state\config.json` (or pass `host_commands: false` if commands are unneeded). |
| `invalid_cwd` / `invalid_result_file` / `result_too_large` | Fix non-absolute/disallowed `cwd`, or inspect `<result_path>` (regular non-symlink file `<= 2 MiB`). |

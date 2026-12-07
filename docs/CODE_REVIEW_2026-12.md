# Code review, 2026-12-07

Read-only review of `backend/` (198 files, 52k lines) and the frontend's dependencies. File:line refers to commit `2cd88c0`. Items marked *checked* were confirmed by reading the code a second time.

Tests: 1140 pass, 28 fail. The failures are tests that no longer match intentional changes: guardrail `allow_multiple_writes` renamed, CRM writes no longer gated, `user_id`/`message_ts` added to the conversation.

## Security

| # | Where | Defect | Fix |
|---|---|---|---|
| S1 | `api/routes/team.py:68,253,327,385` *checked* | Invite, change-role, deactivate and delete need only a signed-in user. Any member can make anyone admin or delete members; only granting owner is restricted. | `require_admin` on these routes |
| S2 | `api/routes/chat.py:308` *checked* | `POST /api/chat/documents` has no auth dependency and no org check. Any token can write into any instance's knowledge by slug. | Require user; instance org must match |
| S3 | `tools/registry.py:509-534` | `abra` tool is marked read-only but passes any verb: `store -f <file>`, `reindex`, `--scope golda`. | Allow read verbs only; reject `-f`, `--scope` |
| S4 | `tools/registry.py:204-258` | `execute_tool` runs any registered tool name the model emits, offered or not. Slack path passes no principal. | Refuse names outside the offered set |
| S5 | `services/max_answerer.py` (thread prompt) | Only the triggering message is scanned for injection. Guest or other-bot messages in the thread reach Claude, which can Edit/Write the projects repo and demos. Messages with any `bot_id` are labelled `amebo`. | Drop or label non-member and other-bot messages |
| S6 | `max_answerer.py` HTTP (`src/max_answerer.py:62-115`) | `/card`, `/think`, `/campaign`, `/rescore` have no auth on 127.0.0.1 of a shared VM. | Shared-secret header |
| S7 | `middleware/auth.py:143` | API key `permissions` stored, never enforced. A read-only key can rewrite `identity_prompt` and `allowed_tools`. | `require_permission("write")` on mutating routes |
| S8 | `auth_utils.py:32` | Access tokens last 30 days; role and `is_active` never rechecked. | Re-read user on use, or short TTL + refresh |
| S9 | `frontend` `next@16.0.10` | All 108 Dependabot alerts are npm; the 8 criticals are 4 Next.js RCE advisories. Python: `python-jose 3.3.0` and old starlette/aiohttp/requests pins. | `next>=16.4.1`; PyJWT instead of python-jose |
| S10 | `slack_commands.py:696-697` | First 20 chars of bot and app tokens logged; exception text, including Claude stderr, posted into channels. | Fixed error line in Slack; detail in log only |

## Bugs in production paths

| # | Where | Defect | Fix |
|---|---|---|---|
| B1 | `services/goal_scheduler.py:104` *checked* | Async `_run` calls sync `tick()`, which runs whole LLM dispatches on the event loop. Every API request, Slack event ack and SSE stream stalls meanwhile. Same pattern: `slack_commands.py:515,634`, `chat.py:134`, `qa.py:53`, `goals.py:585`, `pending_actions.py:186`. | `await asyncio.to_thread(...)`, as `discord_bot.py:310` does |
| B2 | `db/repositories/goal_repo.py:429` *checked* | `list_events` orders `step_index ASC LIMIT n`: callers get the oldest events. Credential-unblock check (`limit=20`) and carryover read stale data; one goal has 695 events. | `ORDER BY step_index DESC`, then reverse |
| B3 | `goal_dispatcher.py:344-347` | Any exception, including HTTP 429, fails a goal permanently. Three of four failed goals are cron goals killed by 429 or "unknown model". | Re-arm recurring goals on provider/network errors |
| B4 | `tools/gated_actuators.py:179` *checked* | Approved Taiga create runs `run_cli(argv)` with no env; update/comment/close pass `_taiga_env(payload)`. Org B's task is created with the legacy org's login. | Add `org_id` to payload; pass env |
| B5 | `mail_poller/runner.py:57-62` | IMAP `\Seen` set even when `process()` raised; mail is lost, not retried or dead-lettered. | Set `\Seen` only on success |
| B6 | `mail_poller/poller.py:383,412` | Taiga story and Slack post happen before `mark_seen`; a kill between them files twice. | Record "filed" per message-id first |
| B7 | `goal_scheduler.py:144`, `goal_engine.py:55` | A goal left `active` by a restart mid-dispatch is never picked up again; `resume()` gives the same state. | Resume to `pending`; lease timeout on `active` |
| B8 | `api/routes/work_list.py:866-905` | A Taiga comment to amebo creates a goal with no trigger; nothing ever dispatches it. | Dispatch in background as `goals.py:563` does |
| B9 | `api/routes/goals.py:210,623` | Logs `client["key_name"]`, which session users lack: goal create/delete from the browser succeeds then returns 500, and a retry duplicates. | `client.get("key_name") or client.get("email")` |
| B10 | `taiga_webhook.py:120` | `await thread_pool.submit(...)` awaits a non-awaitable Future; every Done event fails. Secret check skipped when header missing. | Await the coroutine; require the secret |
| B11 | `slack_commands.py:324,421` | `/ask` and `/askall` use the first install's `WORKSPACE_ID`, not the request's `team_id`: workspace B gets answers from workspace A's messages. | Pass `team_id` through |
| B12 | `slack_commands.py:648-663` | Thread replies skip `_guard_answer` and `_deliver`: "(silence)" is posted as text. | One shared path for mentions and replies |
| B13 | `max_answerer.py` claim flow | Claim reaction goes on before Claude runs: a restart mid-turn leaves the message claimed and unanswered. When amebo-max skips a message, the backend still waits 300 s before answering. | amebo-max answers the handoff with claimed/skipped |
| B14 | `qa_service.py:1022` | Emoji strip `:[\w_]+:` eats times: `14:30:00` becomes `1400`. | `:[a-z][a-z0-9_+-]*:` |
| B15 | `query_service.py:162-176` | `days_back` filters after taking top N across all history; "this week" searches often return nothing. | Date filter in the pgvector WHERE |
| B16 | `conversation_manager.py:297-324` | If the summary call fails, the first 8,000 chars are stored as the summary and the rest of those turns is lost. | On failure, skip compaction |
| B17 | `goal_dispatcher.py:583`, cron triggers, `followup_claw.py:278` | "Today" is UTC, cron is UTC, dedup SQL runs in the DB's `US/Arizona`. After 5pm Arizona the model is told it is tomorrow. | One org time zone in instance config |
| B18 | `followup_claw.py:180`, `pipeline_status_claw.py:196` | Global Taiga/Odoo credentials, posted to every instance with a `notify_channel`. A second org would get this team's deadlines. | Read sources from each instance's config |

## Architecture

- **One channel path.** `channels/dispatch.handle_envelope` exists but only Discord uses it. Slack mentions, thread replies, `/ask`, Socket Mode, amebo-max and Bluesky each carry their own silence handling, reply guard, error posting and DM check. The reply guard covers Slack only. A new channel means copying about 150 lines.
- **One tool policy for both engines.** amebo-max lets Claude run `amebo-taiga create|update` and `amebo-odoo note` directly, skipping the draft gate, required due date and project pin the backend enforces. `prompts/amebo-for-claude.md:208-215` hand-maps backend tool names to CLI commands. An MCP server built from `registry.py` would give Claude Code the same tools and gates.
- **One sweep-claw runner.** Three claw frameworks: LLM goals via the dispatcher; two systemd-timer scripts with identical `main`/`_draft_slack`/dedup code; and `pm_claw`, `opportunity_claw`, `contact_claw`, `reference_integrity`, `email_to_task_flow` (about 2,000 lines) with no production caller. `email_to_task_flow` duplicates the live `mail_poller/task_request.py`.
- **Org skills in chat.** `qa_service.py:44-94` caches core skills process-wide; org overlay skills never appear and a new skill needs a restart. `prompt_layers.catalog("skills", org_id)` already reads per request.
- **Who asked.** Tool context has no principal or instance: every chat-drafted action is stamped `amebo:<org_id>`, indistinguishable from a background claw.
- **DB pool.** `db/connection.py:40` uses `SimpleConnectionPool` from threads; at 20 connections it raises instead of waiting. `ThreadedConnectionPool` fits.

## Efficiency

- Prompt cache breakpoint fixed on the second-to-last history message (`conversation_manager.py:350-388`): tool results added during the loop are re-sent uncached every round. `run_cli` output has no size cap.
- Per answer: `garbage_collect()` DELETE on every `ConversationManager` init; `get_turns` 4 times; identity file read from disk each time.
- Per dispatch: `_load_instance` up to 4 times, `list_events` (500 rows) 3 times.
- amebo-max calls `auth_test`, `users_info` per participant, `conversations_info`, `chat_getPermalink` on every mention, uncached. `slack_tokens._tokens` never expires; a disconnected workspace is answered until restart.

## Cleanup

- `requirements.txt`: unused `sqlalchemy`, `passlib`, `pgvector`; `asyncio==3.4.3` shadows the standard library. `chromadb_client.py` used only by a backfill script.
- Magic org fallbacks `get("org_id", 8)` / `get("org_id", 1)` in `workspaces.py:145,253,563` and `team.py`.
- Mail poller runs as `tmp-amebo-mail-poller` from the live checkout; leftover `.git/worktrees/work-amebo-claw`.
- 28 stale tests listed above.

"""
Slack Slash Commands - Simple version using Socket Mode Client directly
No Bolt framework - just raw SDK
"""

import logging
import os
import re
import asyncio
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.socket_mode.aiohttp import SocketModeClient
from slack_sdk.socket_mode.request import SocketModeRequest
from slack_sdk.socket_mode.response import SocketModeResponse
from slack_sdk.errors import SlackApiError

from src.services.qa_service import QAService
from src.db.connection import DatabaseConnection
from src.services.slack_tokens import bot_token_for
from psycopg2 import extras

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# --- Saying nothing ---------------------------------------------------------
# An @-mention is not automatically a question. When a person is telling the
# bot something, talking past it, or thanking it, the right reply is no message
# at all. Two answers from the model mean "do not post":
#   the empty string, or SILENCE  -> nothing is sent
#   only emoji shortcodes         -> added as reactions to the message that
#                                    triggered us, never posted as text
SILENCE = "(silence)"
_EMOJI_ONLY = re.compile(r"^(?::[a-z0-9_+\-]+:[\s]*)+$", re.IGNORECASE)
_EMOJI_NAME = re.compile(r":([a-z0-9_+\-]+):", re.IGNORECASE)


def _delivery(answer):
    """How to deliver a model answer on Slack.

    Returns ("nothing", None), ("react", [emoji names]) or ("post", text).
    """
    text = (answer or "").strip()
    if not text or text.lower() == SILENCE:
        return "nothing", None
    if _EMOJI_ONLY.match(text):
        return "react", _EMOJI_NAME.findall(text)[:3]
    return "post", text


def _guard_answer(answer, thread="", evidence="", sender="", asked="", names=None):
    """The answer once it passes src/services/reply_guard.py, rewritten by the
    model when it does not. Too long is posted as it is after the last try; an
    order, a stray tag or an unsupported statement never is."""
    from src.services import reply_guard as rg
    if rg.says_nothing(answer):
        return answer
    from src.services.llm_client import get_llm_client, resolve_model, first_text
    client = get_llm_client()

    def ask(prompt, system=None):
        response = client.messages.create(
            model=resolve_model("claude-sonnet-4-6"), max_tokens=4096,
            messages=[{"role": "user", "content": prompt}],
            **({"system": system} if system else {}))
        return first_text(response).strip()

    answer = answer.strip()
    for attempt in range(rg.ROUNDS):
        if rg.says_nothing(answer):
            return answer
        over = rg.overstep(answer, sender, asked, names)
        try:
            if not over:
                v = rg.verdict(ask(rg.check_prompt(thread, evidence, answer), rg.check_system_prompt()))
                over = None if v["pass"] else (v["why"] or "it states something nothing shows")
        except Exception as e:
            logger.warning("reply guard: check failed: %s", e)
            return rg.UNCONFIRMED
        style = None if over else rg.problem(answer)
        last = attempt == rg.ROUNDS - 1
        if not over and (not style or last):
            return answer
        logger.info("reply guard: %s", over or style)
        if last:
            break
        instruction = (rg.OVERSTEP_INSTRUCTION if over else rg.REWRITE_INSTRUCTION).format(why=over or style)
        try:
            rewritten = ask(f"{instruction}\n\n{rg.check_prompt(thread, evidence, answer)}")
        except Exception as e:
            logger.warning("reply guard: rewrite failed: %s", e)
            rewritten = ""
        if not rewritten:
            return rg.UNCONFIRMED if over else answer
        answer = rewritten
    return rg.UNCONFIRMED


async def _checked_answer(web_client, result, channel, thread_root, ts, sender, asked):
    """_guard_answer with the thread as Slack has it."""
    from src.services.max_answerer import format_thread
    page = await web_client.conversations_replies(channel=channel, ts=thread_root, limit=200)
    messages = [m for m in page.get("messages", []) if float(m.get("ts", 0)) <= float(ts)]
    names = {}
    for uid in {m["user"] for m in messages if m.get("user")}:
        try:
            u = (await web_client.users_info(user=uid)).get("user", {})
            names[uid] = (u.get("profile") or {}).get("display_name") or u.get("real_name") or uid
        except SlackApiError:
            names[uid] = uid
    bot = (await web_client.auth_test())["user_id"]
    return await asyncio.to_thread(
        _guard_answer, result["answer"], format_thread(messages, names, bot),
        result.get("evidence", ""), sender, asked, names)


async def _deliver(web_client, answer, channel, thread_ts, trigger_ts):
    """Deliver an answer, or stay silent. True if anything was sent.

    A reaction goes on `trigger_ts`, the message that mentioned us, so it reads
    as a response to that person rather than as another message in the channel.
    A reaction that cannot be added (missing scope, already there) is dropped:
    silence is the better failure than an unwanted message.
    """
    from src.services.slack_no_dm import is_dm_channel_id
    if is_dm_channel_id(channel):
        logger.info("ignoring DM %s: amebo talks only in channels", channel)
        return
    kind, payload = _delivery(answer)
    if kind == "nothing":
        return False
    if kind == "react":
        for name in payload:
            try:
                await web_client.reactions_add(
                    channel=channel, timestamp=trigger_ts, name=name
                )
            except Exception as e:
                logger.info(f"reaction :{name}: not added: {e}")
        return False
    await web_client.chat_postMessage(
        channel=channel, thread_ts=thread_ts, text=payload
    )
    return True



async def _claimed_by_max(web_client, instance_slug, channel, ts, thread_root, team_id=None):
    """True if amebo-max (instance config `max_answerer`) answered this one.

    See src/services/max_answerer.py. Without that config, always False.
    """
    if not instance_slug:
        return False
    from src.db.repositories.instance_repo import InstanceRepo
    from src.services.max_answerer import claimed_by_max
    inst = InstanceRepo().get_by_slug(instance_slug) or {}
    cfg = (inst.get("config") or {}).get("max_answerer")
    return await claimed_by_max(web_client, cfg, channel, ts, thread_root, team_id)


def _resolve_org_and_instance(workspace_id: str):
    """Map a Slack workspace (team_id) to its (org_id, instance_slug).

    The conversation loop needs both: org_id so gated actions (e.g. creating a
    Taiga task) have a team identity to attribute the draft to, and the instance
    slug so the model is offered that instance's allowed_tools. Returns
    (None, None) if the workspace isn't connected to an org yet.
    """
    org_id = None
    conn = DatabaseConnection.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT org_id FROM org_workspaces WHERE workspace_id = %s LIMIT 1",
                (workspace_id,),
            )
            row = cur.fetchone()
            if row:
                org_id = row[0]
    finally:
        DatabaseConnection.return_connection(conn)

    instance_slug = None
    if org_id is not None:
        from src.db.repositories.instance_repo import InstanceRepo
        inst = InstanceRepo().get_by_org(org_id)
        if inst:
            instance_slug = inst["slug"]
    return org_id, instance_slug


def _log_slack_query_usage(workspace_id: str, question: str):
    """Log Slack query for usage tracking and analytics"""
    conn = DatabaseConnection.get_connection()
    try:
        with conn.cursor() as cur:
            # Look up org_id from workspace
            cur.execute(
                "SELECT org_id FROM org_workspaces WHERE workspace_id = %s LIMIT 1",
                (workspace_id,)
            )
            row = cur.fetchone()
            if not row:
                logger.warning(f"No org found for workspace {workspace_id}, skipping usage log")
                return
            org_id = row[0]

            # Update usage metrics
            cur.execute(
                """
                INSERT INTO usage_metrics (org_id, metric_type, count, period_start, period_end)
                VALUES (%s, 'queries', 1, CURRENT_DATE, CURRENT_DATE + INTERVAL '1 day')
                ON CONFLICT (org_id, metric_type, period_start)
                DO UPDATE SET count = usage_metrics.count + 1
                """,
                (org_id,)
            )

            # Log in audit logs
            cur.execute(
                """
                INSERT INTO audit_logs (org_id, action, resource_type, resource_id, details)
                VALUES (%s, 'qa_query', 'workspace', %s, %s)
                """,
                (org_id, workspace_id, extras.Json({
                    'question_length': len(question),
                    'source': 'slack'
                }))
            )

            conn.commit()
    except Exception as e:
        logger.warning(f"Failed to log Slack query usage: {e}")
        conn.rollback()
    finally:
        DatabaseConnection.return_connection(conn)

BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN")
APP_TOKEN = os.getenv("SLACK_APP_TOKEN")

# Get workspace ID dynamically from bot token
def get_workspace_id():
    """Get workspace ID from bot token"""
    try:
        if not BOT_TOKEN:
            return None
        from slack_sdk import WebClient
        client = WebClient(token=BOT_TOKEN)
        response = client.auth_test()
        return response['team_id']
    except Exception as e:
        logger.error(f"Failed to get workspace ID: {e}")
        return None

WORKSPACE_ID = get_workspace_id()


async def process_slash_command(client: SocketModeClient, req: SocketModeRequest):
    """Process slash command requests"""
    if req.type == "slash_commands":
        # Acknowledge the request immediately
        response = SocketModeResponse(envelope_id=req.envelope_id)
        await client.send_socket_mode_response(response)

        try:
            # Get command details
            command = req.payload["command"]
            text = req.payload.get("text", "").strip()
            user_id = req.payload["user_id"]
            channel_id = req.payload["channel_id"]
            team_id = req.payload.get("team_id")

            logger.info(f"Command: {command} from {user_id}: {text}")

            web_client = AsyncWebClient(token=bot_token_for(team_id))

            if command == "/ask":
                await handle_ask(web_client, user_id, channel_id, text, private=True)
            elif command == "/askall":
                await handle_ask(web_client, user_id, channel_id, text, private=False)
            elif command == "/task":
                await handle_task(web_client, user_id, channel_id, text, team_id)

        except Exception as e:
            logger.error(f"Error processing slash command: {e}", exc_info=True)
            try:
                web_client = AsyncWebClient(token=bot_token_for(req.payload.get("team_id")))
                await web_client.chat_postEphemeral(
                    channel=channel_id,
                    user=user_id,
                    text=f"Sorry, an error occurred: {str(e)}"
                )
            except:
                pass


# The /task parser is shared with Discord — it lives in the channel-neutral
# module. Re-exported here so existing callers and tests keep working.
from src.channels.task_command import _TASK_USAGE, parse_task_command  # noqa: E402,F401


async def handle_task(web_client, user_id, channel_id, text, team_id=None):
    """Handle /task — create a Taiga task immediately, as amebo.

    This is the deterministic front door: the human typed exactly what they
    want, so it is NOT routed through the AI loop or the approval gate (the
    person issuing the command is the approval). The natural-language path
    (@amebo) is the gated, AI-assisted one.
    """
    from src.services.slack_no_dm import is_dm_channel_id
    if is_dm_channel_id(channel_id):
        logger.info("ignoring DM %s: amebo talks only in channels", channel_id)
        return
    payload, err = parse_task_command(text)
    if err:
        await web_client.chat_postEphemeral(channel=channel_id, user=user_id, text=err)
        return
    try:
        from src.tools.gated_actuators import execute_taiga_create
        result = execute_taiga_create({"payload": payload})
        await web_client.chat_postEphemeral(
            channel=channel_id, user=user_id,
            text=f"✅ {result.strip()}  (due {payload['due_date']})",
        )
    except Exception as e:
        logger.error(f"/task failed: {e}", exc_info=True)
        await web_client.chat_postEphemeral(
            channel=channel_id, user=user_id,
            text=f"❌ Could not create the task: {str(e)}",
        )


async def handle_ask(web_client, user_id, channel_id, question, private=True):
    """Handle /ask command"""
    from src.services.slack_no_dm import is_dm_channel_id
    if is_dm_channel_id(channel_id):
        logger.info("ignoring DM %s: amebo talks only in channels", channel_id)
        return

    if not question:
        await web_client.chat_postEphemeral(
            channel=channel_id,
            user=user_id,
            text="❓ Please provide a question.\n\nUsage: `/ask What are people discussing?`"
        )
        return

    # Send thinking message
    if private:
        await web_client.chat_postEphemeral(
            channel=channel_id,
            user=user_id,
            text=f"🤔 Searching for: _{question}_\n\nThis may take a few seconds..."
        )
    else:
        thinking_msg = await web_client.chat_postMessage(
            channel=channel_id,
            text=f"<@{user_id}> asked: _{question}_\n🤔 Searching..."
        )

    try:
        # Check workspace ID
        workspace_id = WORKSPACE_ID
        if not workspace_id:
            workspace_id = get_workspace_id()
            if not workspace_id:
                raise Exception("Failed to get workspace ID")

        # Get answer from Q&A service
        qa_service = QAService(workspace_id=workspace_id)
        result = await asyncio.to_thread(
            qa_service.answer_question,
            question=question,
            n_context_messages=10
        )

        # Format answer
        if private:
            answer_text = f"*Question:* {question}\n\n"
        else:
            answer_text = f"<@{user_id}> asked: *{question}*\n\n"

        answer_text += result['answer']

        # Add compact source attribution for Slack context
        sources = result.get('sources', [])
        if sources:
            # Show up to 3 sources as a compact footer
            source_parts = []
            for s in sources[:3]:
                ch = s.get('channel', '')
                usr = s.get('user', '')
                if ch and usr:
                    source_parts.append(f"#{ch} ({usr})")
                elif ch:
                    source_parts.append(f"#{ch}")
            if source_parts:
                answer_text += f"\n\n_Sources: {' · '.join(source_parts)}_"

        # Add confidence
        confidence = result.get('confidence', 50)
        answer_text += f"\n_Confidence: {confidence}%_"

        # Send answer
        if private:
            await web_client.chat_postEphemeral(
                channel=channel_id,
                user=user_id,
                text=answer_text
            )
        else:
            await web_client.chat_update(
                channel=channel_id,
                ts=thinking_msg['ts'],
                text=answer_text
            )

        # Log usage for analytics
        _log_slack_query_usage(workspace_id, question)

        logger.info(f"Answered question from {user_id}")

    except Exception as e:
        logger.error(f"Error: {e}", exc_info=True)

        error_text = f"Sorry, I encountered an error:\n```{str(e)}```"

        if private:
            await web_client.chat_postEphemeral(
                channel=channel_id,
                user=user_id,
                text=error_text
            )
        else:
            await web_client.chat_update(
                channel=channel_id,
                ts=thinking_msg['ts'],
                text=error_text
            )


async def process_events(client: SocketModeClient, req: SocketModeRequest):
    """Process event requests (app mentions)"""
    if req.type == "events_api":
        # Acknowledge
        response = SocketModeResponse(envelope_id=req.envelope_id)
        await client.send_socket_mode_response(response)

        event = req.payload["event"]

        if event["type"] == "app_mention":
            user_id = event["user"]
            text = event["text"]
            channel_id = event["channel"]
            thread_ts = event.get("thread_ts", event["ts"])

            # Remove bot mention
            import re
            question = re.sub(r'<@[A-Z0-9]+>', '', text).strip()

            web_client = AsyncWebClient(token=BOT_TOKEN)

            if not question or question.lower() in ['hi', 'hello', 'hey']:
                await web_client.chat_postMessage(
                    channel=channel_id,
                    thread_ts=thread_ts,
                    text=f"Hi <@{user_id}>! 👋\n\nAsk me questions!\n\n*Examples:*\n• What hackathon projects are discussed?\n• Who is working on AI?\n• What are the main topics?"
                )
                return

            try:
                qa_service = QAService(workspace_id=WORKSPACE_ID)
                result = await asyncio.to_thread(
                    qa_service.answer_question,
                    question=question,
                    n_context_messages=10,
                    thread_ref=thread_ts,
                    source_type="slack",
                    author_info=f"slack:{user_id}",
                    conversation={
                        "channel_type": "slack",
                        "channel_id": channel_id,
                        "thread_ref": thread_ts,
                        # Who said this message, and which message: identity
                        # from Slack itself, so a tool can record what a named
                        # person said without trusting the model to name them.
                        "user_id": user_id,
                        "message_ts": event["ts"],
                    },
                )

                response_text = await _checked_answer(
                    web_client, result, channel_id, thread_ts, event["ts"], user_id, text)

                # Compact source footer, only on a message we are actually sending
                kind, _ = _delivery(response_text)
                if kind == "post":
                    sources = result.get('sources', [])
                    source_parts = [f"#{s.get('channel','')}" for s in sources[:3] if s.get('channel')]
                    if source_parts:
                        response_text += f"\n\n_Sources: {' · '.join(source_parts)}_"

                await _deliver(
                    web_client, response_text, channel_id, thread_ts, event["ts"]
                )

                # Log usage for analytics
                _log_slack_query_usage(WORKSPACE_ID, question)
            except Exception as e:
                logger.error(f"Error: {e}", exc_info=True)
                await web_client.chat_postMessage(
                    channel=channel_id,
                    thread_ts=thread_ts,
                    text=f"Sorry, error: {str(e)}"
                )


async def handle_app_mention(team_id, channel, text, user, ts, thread_ts=None):
    """
    Handle app mention from Event Subscriptions API
    This is called when the bot is mentioned via HTTP Events API (not Socket Mode)

    thread_ts is the root of the thread the mention sits in (None for a
    top-level mention, which starts its own thread at `ts`). Conversation
    memory is keyed on that root, so every mention in the same Slack thread
    continues one conversation instead of starting a blank one.
    """
    from src.services.slack_no_dm import is_dm_channel_id
    if is_dm_channel_id(channel):
        logger.info("ignoring DM %s: amebo talks only in channels", channel)
        return
    try:
        thread_root = thread_ts or ts
        # Remove bot mention from text
        import re
        question = re.sub(r'<@[A-Z0-9]+>', '', text).strip()

        web_client = AsyncWebClient(token=bot_token_for(team_id))

        # Handle greetings
        if not question or question.lower() in ['hi', 'hello', 'hey']:
            await web_client.chat_postMessage(
                channel=channel,
                thread_ts=thread_root,
                text=f"Hi <@{user}>!\n\nAsk me questions!\n\n*Examples:*\n• What projects are being worked on?\n• Who is working on AI?\n• What are the main topics?"
            )
            return

        # Resolve org + instance so the loop can use this team's tools and
        # attribute gated actions (e.g. creating a Taiga task) to the org.
        org_id, instance_slug = _resolve_org_and_instance(team_id)
        if await _claimed_by_max(web_client, instance_slug, channel, ts, thread_root, team_id):
            return

        # Get answer from Q&A service (with thread context for conversation memory).
        qa_service = QAService(workspace_id=team_id, org_id=org_id)
        result = await asyncio.to_thread(
            qa_service.answer_question,
            question=question,
            n_context_messages=10,
            thread_ref=thread_root,
            source_type="slack",
            author_info=f"slack:{user}",
            instance_slug=instance_slug,
            conversation={
                "channel_type": "slack",
                "channel_id": channel,
                "thread_ref": thread_root,
                "user_id": user,
                "message_ts": ts,
            },
        )

        response_text = await _checked_answer(
            web_client, result, channel, thread_root, ts, user, text)

        # Compact source footer, only on a message we are actually sending
        kind, _ = _delivery(response_text)
        if kind == "post":
            sources = result.get('sources', [])
            source_parts = [f"#{s.get('channel','')}" for s in sources[:3] if s.get('channel')]
            if source_parts:
                response_text += f"\n\n_Sources: {' · '.join(source_parts)}_"

        sent = await _deliver(web_client, response_text, channel, thread_root, ts)

        # Log usage for analytics
        _log_slack_query_usage(team_id, question)

        logger.info(
            f"App mention from {user} in {channel}: "
            f"{'answered' if sent else 'no message sent'}"
        )

    except Exception as e:
        logger.error(f"Error handling app mention: {e}", exc_info=True)
        try:
            web_client = AsyncWebClient(token=bot_token_for(team_id))
            await web_client.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts or ts,
                text=f"Sorry, I encountered an error: {str(e)}"
            )
        except:
            pass


async def is_thread_parent_our_bot(
    channel: str,
    thread_ts: str,
    bot_user_id: str,
    team_id: str = None,
) -> bool:
    """
    True iff the parent message of the given thread was posted by our
    bot. Used by the message-event handler to decide whether a thread
    reply is implicitly directed at amebo.

    One Slack API call per thread-reply event. Cheap; if we ever feel
    pressure, swap for an in-memory LRU populated by slack_post.
    """
    if not thread_ts or not channel:
        return False
    try:
        web_client = AsyncWebClient(token=bot_token_for(team_id))
        resp = await web_client.conversations_history(
            channel=channel,
            latest=thread_ts,
            limit=1,
            inclusive=True,
        )
        messages = resp.get("messages", [])
        if not messages:
            return False
        parent = messages[0]
        # Bots post with `bot_id`; the message may also include `user` set
        # to the bot's user id. Either match counts.
        if parent.get("user") == bot_user_id:
            return True
        return False
    except SlackApiError as exc:
        logger.warning(
            "Could not fetch thread parent for channel=%s thread_ts=%s: %s",
            channel, thread_ts, exc,
        )
        return False
    except Exception:
        logger.exception("Unexpected error checking thread parent")
        return False


async def handle_thread_reply(team_id, channel, text, user, ts, thread_ts):
    """
    Handle a user's reply in a thread that amebo started. Reuses the
    QAService thread-context path so amebo answers WITH conversation
    memory of the prior turns in that thread.

    Different from handle_app_mention in two small ways:
      1. There's no @-mention to strip — the text is used as-is.
      2. We reply in the same thread (thread_ts is the original message,
         not the reply).
    """
    from src.services.slack_no_dm import is_dm_channel_id
    if is_dm_channel_id(channel):
        logger.info("ignoring DM %s: amebo talks only in channels", channel)
        return
    try:
        question = (text or "").strip()
        if not question:
            return

        web_client = AsyncWebClient(token=bot_token_for(team_id))

        org_id, instance_slug = _resolve_org_and_instance(team_id)
        if await _claimed_by_max(web_client, instance_slug, channel, ts, thread_ts, team_id):
            return
        qa_service = QAService(workspace_id=team_id, org_id=org_id)
        result = await asyncio.to_thread(
            qa_service.answer_question,
            question=question,
            n_context_messages=10,
            thread_ref=thread_ts,
            source_type="slack",
            author_info=f"slack:{user}",
            instance_slug=instance_slug,
            conversation={
                "channel_type": "slack",
                "channel_id": channel,
                "thread_ref": thread_ts,
            },
        )

        response_text = result.get("answer", "(no response)")

        sources = result.get("sources", [])
        if sources:
            source_parts = [f"#{s.get('channel','')}" for s in sources[:3] if s.get('channel')]
            if source_parts:
                response_text += f"\n\n_Sources: {' · '.join(source_parts)}_"

        confidence = result.get('confidence', 50)
        response_text += f"\n_Confidence: {confidence}%_"

        await web_client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=response_text,
        )

        _log_slack_query_usage(team_id, question)
        logger.info(
            "Answered thread reply from %s in %s thread_ts=%s",
            user, channel, thread_ts,
        )

    except Exception as exc:
        logger.error(f"Error handling thread reply: {exc}", exc_info=True)
        try:
            web_client = AsyncWebClient(token=bot_token_for(team_id))
            await web_client.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts,
                text=f"Sorry, I encountered an error: {exc}",
            )
        except Exception:
            pass


async def main():
    """Main function to start Socket Mode client"""

    if not BOT_TOKEN:
        logger.error("SLACK_BOT_TOKEN not set!")
        return

    if not APP_TOKEN:
        logger.error("SLACK_APP_TOKEN not set!")
        return

    logger.info("Starting Slack command handler...")
    logger.info(f"Bot token: {BOT_TOKEN[:20]}...")
    logger.info(f"App token: {APP_TOKEN[:20]}...")
    logger.info(f"Workspace: {WORKSPACE_ID}")

    # Create Socket Mode client
    client = SocketModeClient(
        app_token=APP_TOKEN,
        web_client=AsyncWebClient(token=BOT_TOKEN)
    )

    # Register handlers
    client.socket_mode_request_listeners.append(process_slash_command)
    client.socket_mode_request_listeners.append(process_events)

    logger.info("Ready! You can now use /ask in Slack")

    # Start client
    await client.connect()
    await asyncio.Event().wait()  # Keep running


if __name__ == "__main__":
    asyncio.run(main())

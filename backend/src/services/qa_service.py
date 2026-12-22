"""
Q&A Service using RAG (Retrieval-Augmented Generation).
Answers questions using workspace knowledge: messages, documents, and bindings.
"""

import os
import re
import logging
from pathlib import Path
from typing import List, Dict, Optional, Tuple, Union
from anthropic import Anthropic

from src.services.query_service import QueryService
from src.services.llm_client import get_llm_client, resolve_model, first_text
from src.services.source_check import (
    Sources, CITE_NOTE, finish, next_tag_number, source_label,
)

logger = logging.getLogger(__name__)

# Load identity prompt and skills from files
_PROMPTS_DIR = Path(__file__).parent.parent.parent / "prompts"
_IDENTITY_PROMPT = None
_SKILLS = None


def _load_identity_prompt() -> str:
    """Load identity prompt from prompts/identity.md. Cached after first load."""
    global _IDENTITY_PROMPT
    if _IDENTITY_PROMPT is None:
        identity_path = _PROMPTS_DIR / "identity.md"
        if identity_path.exists():
            _IDENTITY_PROMPT = identity_path.read_text().strip()
            logger.info(f"Loaded identity prompt from {identity_path}")
        else:
            logger.warning(f"Identity prompt not found at {identity_path}, using default")
            _IDENTITY_PROMPT = (
                "You are Amebo, a knowledge assistant that helps teams "
                "understand their collective knowledge."
            )
    return _IDENTITY_PROMPT


def _load_skills() -> List[Dict]:
    """Load skill files from prompts/skills/*.md. Cached after first load."""
    global _SKILLS
    if _SKILLS is not None:
        return _SKILLS

    from src.services.skill_files import read_skills

    skills_dir = _PROMPTS_DIR / "skills"
    _SKILLS = read_skills([skills_dir])
    logger.info(f"Loaded {len(_SKILLS)} skills from {skills_dir}")
    return _SKILLS


def _match_skill(question: str) -> Optional[str]:
    """Match question against skill triggers. Returns skill body or None."""
    skills = _load_skills()
    question_lower = question.lower()

    for skill in skills:
        for trigger in skill.get('triggers', []):
            if trigger.lower() in question_lower:
                return skill['body']
            # Support regex triggers (e.g., "how is .* related")
            try:
                if re.search(trigger, question_lower):
                    return skill['body']
            except re.error:
                pass

    return None


def _skill_catalog() -> str:
    """Short catalog (name: description) of available skills for the model to
    choose from. Full instructions are loaded on demand via the load_skill tool
    — Claude-Code-style progressive disclosure (selection + chaining for free
    via the agentic loop), instead of a single first-keyword match."""
    skills = _load_skills()
    if not skills:
        return ""
    lines = [
        "**Available skills.** When one fits the request, call "
        "`load_skill(name)` to load its full instructions before answering. "
        "You may load more than one and combine them with other tools:"
    ]
    for s in skills:
        name = s.get("name", "")
        if name:
            lines.append(f"- {name}: {s.get('description', '')}")
    return "\n".join(lines)


def _chosen_skill_block(slug: str, org_id: Optional[int]) -> str:
    """The full instructions of a skill the PERSON picked, for this one message.

    A skill button on a surface writes a sample message into the box and sends
    the skill's slug alongside it. The person edits the words; the instructions
    ride with the message instead of being pasted into it, so the box stays the
    person's own sentence and the skill still applies. Org overlay shadows core,
    same as everywhere else. Unknown slug -> empty string, and the model falls
    back to the catalog like any typed question."""
    from src.services.skill_files import core_skills_dir, org_skills_dir, read_skills

    slug = (slug or "").strip()
    if not slug:
        return ""
    for s in read_skills([org_skills_dir(org_id), core_skills_dir()]):
        if slug in (s.get("slug"), s.get("name")):
            body = (s.get("body") or "").strip()
            if not body:
                return ""
            return (
                f"**The person chose the `{s.get('name')}` skill for this message"
                " and then wrote it in their own words. Follow these instructions"
                " for this answer. Do not announce or name the skill; they know"
                " they picked it. Just answer the way it says:**\n\n" + body
            )
    logger.warning("chosen skill not found: %s (org %s)", slug, org_id)
    return ""


def _serialize_blocks(content) -> List[Dict]:
    """SDK content blocks -> plain dicts for the next API call. Text and tool_use
    only: those are the block kinds an assistant turn may carry back into a
    request, and every tool_use here must be answered by a tool_result."""
    out = []
    for block in content:
        if block.type == "tool_use":
            out.append({
                "type": "tool_use",
                "id": block.id,
                "name": block.name,
                "input": block.input,
            })
        elif block.type == "text":
            out.append({"type": "text", "text": block.text})
    return out


class QAService:
    """
    Q&A service that answers questions using RAG:
    1. Retrieve relevant messages (semantic search)
    2. Build context from messages
    3. Generate answer with LLM (Claude)
    """

    def __init__(self, workspace_id: str, org_id: Optional[int] = None,
                 org_context=None, principal=None, full_tools: bool = False):
        """
        Initialize Q&A service.

        Args:
            workspace_id: Workspace ID (REQUIRED for security/isolation)
            org_id: Organization ID (for binding lookups)
            org_context: resolved OrgContext (arch §4.1) for this conversation,
                if the caller has run resolution. Threaded into every tool call.
                None = today's single-org behavior (compat).
            principal: the caller's Principal (arch §4.3) for the trust gate.
                None = ungated (legacy/compat path); a Principal turns the gate
                on for this conversation's tools.

        Raises:
            ValueError: If workspace_id is None or empty
        """
        if not workspace_id:
            raise ValueError(
                "workspace_id is REQUIRED for Q&A service. "
                "This ensures workspace data isolation for security."
            )

        self.workspace_id = workspace_id
        self.org_id = org_id
        # Resolved tenancy context + principal (both optional; None keeps the
        # pre-multi-org behavior so wiring routes one at a time can't regress).
        self.org_context = org_context
        self.principal = principal
        # Recognized owner/admin gets the full powerful tool suite in the chat.
        self.full_tools = full_tools
        self.query_service = QueryService(workspace_id)

        # Binding service for structured knowledge enrichment (reads from abra DB)
        self._binding_service = None
        try:
            from src.services.binding_service import BindingService
            self._binding_service = BindingService(org_id)
        except Exception as e:
            logger.warning(f"Could not initialize binding service: {e}")

        # Initialize LLM client (provider + key chosen by llm_client)
        self.client = get_llm_client()
        if self.client is None:
            logger.warning("No LLM API key configured - using mock responses")

    def answer_question(
        self,
        question: str,
        n_context_messages: int = 10,
        channel_filter: Optional[Union[str, List[str]]] = None,
        days_back: Optional[int] = None,
        thread_ref: Optional[str] = None,
        source_type: str = "slack",
        author_info: Optional[str] = None,
        instance_slug: Optional[str] = None,
        allow_tools: bool = True,
        conversation: Optional[Dict] = None,
        skill: Optional[str] = None,
    ) -> Dict:
        """
        Answer a question based on Slack history.

        skill: slug of a skill the PERSON picked (a skill button on a surface).
            Its instructions are loaded for this message only. The model can
            still load others itself; this just means the person already said
            which one they want.

        conversation: optional descriptor of WHERE this conversation is
            happening — e.g. {"channel_type": "slack", "channel_id": "C123",
            "thread_ref": "1753.42"}. Passed through to tools so a channel
            can offer tools that act on the live conversation (reading the
            surrounding Slack thread). Channels that don't set it simply
            get no such tool behaviour; nothing else depends on it.

        Args:
            question: User's question
            n_context_messages: Number of messages to use as context
            channel_filter: Optional channel name filter
            days_back: Optional time filter

        Returns:
            Dict with answer, sources, confidence
        """
        logger.info(f"Answering question: {question}")

        # --- Agentic path: thread-based conversations (Slack app mentions, web, CLI) ---
        # Claude Code pattern: give the model tools, let it decide what to search.
        # Full thread history is maintained by ConversationManager.
        if thread_ref and self.client:
            return self._generate_with_thread_context(
                question, thread_ref, source_type, author_info,
                instance_slug=instance_slug, allow_tools=allow_tools,
                conversation=conversation, skill=skill,
            )

        # --- Legacy RAG path: slash commands (/ask, /askall) without thread context ---
        # Pre-retrieves context, then generates. Kept for backward compat.
        if days_back is None:
            days_back = self._detect_time_filter(question)
        if channel_filter is None:
            channel_filter = self._detect_channel_filter(question)

        search_results = n_context_messages * 3
        relevant_messages = self.query_service.semantic_search(
            query=question, n_results=search_results,
            channel_filter=channel_filter, days_back=days_back
        )
        relevant_messages = self._filter_quality_messages(relevant_messages, n_context_messages)

        if not relevant_messages:
            return {
                'answer': "I couldn't find any relevant information to answer this question.",
                'sources': [], 'confidence': 0,
                'confidence_explanation': 'No relevant messages found',
                'project_links': [], 'context_used': 0
            }

        context = self._build_context(relevant_messages)
        kb_results = self._search_knowledge_base(question, limit=8)
        if kb_results:
            kb_context = self._format_knowledge_base(kb_results)
            context = (
                f"## Project & Reference Knowledge\n\n{kb_context}"
                f"\n\n---\n## Slack History\n\n{context}"
            )

        if self.client:
            return self._generate_answer_with_claude(question, context, relevant_messages)
        return self._generate_mock_answer(question, relevant_messages)

    def _detect_time_filter(self, question: str) -> Optional[int]:
        """
        Detect if question is time-based and return appropriate days_back filter.

        Args:
            question: User's question

        Returns:
            Number of days to look back, or None for no filter
        """
        question_lower = question.lower()

        # Time-based keywords
        time_patterns = {
            'today': 1,
            'yesterday': 2,
            'this week': 7,
            'past week': 7,
            'last week': 14,  # Look back 2 weeks to include last week
            'this month': 30,
            'past month': 30,
            'last month': 60,  # Look back 2 months to include last month
            'recent': 7,
            'recently': 7,
            'latest': 7,
        }

        for pattern, days in time_patterns.items():
            if pattern in question_lower:
                logger.info(f"Detected time filter '{pattern}' -> {days} days")
                return days

        # Default: no time filter (search all history)
        return None

    def _detect_channel_filter(self, question: str) -> Optional[str]:
        """
        Detect if question mentions a specific channel.

        Args:
            question: User's question

        Returns:
            Channel name (without #) or None
        """
        import re

        # First, check for Slack channel mention format: <#CHANNELID> or <#CHANNELID|name>
        channel_mention_pattern = r'<#([A-Z0-9]+)(?:\|([a-zA-Z0-9_-]+))?>'
        matches = re.findall(channel_mention_pattern, question)

        if matches:
            channel_id, channel_name = matches[0]

            # If channel name is provided in the mention, use it
            if channel_name:
                logger.info(f"Detected channel filter from mention: {channel_name} ({channel_id})")
                return channel_name

            # Otherwise, look up channel name from database using channel_id
            try:
                from src.db.connection import DatabaseConnection
                conn = DatabaseConnection.get_connection()
                try:
                    cur = conn.cursor()

                    cur.execute(
                        "SELECT channel_name FROM channels WHERE channel_id = %s",
                        (channel_id,)
                    )
                    row = cur.fetchone()
                    cur.close()
                finally:
                    DatabaseConnection.return_connection(conn)

                if row:
                    channel_name = row[0]
                    logger.info(f"Detected channel filter from ID lookup: {channel_name} ({channel_id})")
                    return channel_name
                else:
                    # If not in database, just use the channel_id as filter
                    logger.info(f"Detected channel ID filter: {channel_id}")
                    return channel_id

            except Exception as e:
                logger.warning(f"Error looking up channel name for {channel_id}: {e}")
                # Fall back to using channel_id
                return channel_id

        # Fall back to checking for common channel names
        question_lower = question.lower()

        channel_keywords = [
            'general', 'standup', 'hackathons', 'random', 'engineering',
            'design', 'product', 'marketing', 'sales', 'support',
            'dev', 'testing', 'qa', 'operations', 'announcements'
        ]

        for channel in channel_keywords:
            # Match patterns like "in #general", "in general channel", "general channel"
            if f'#{channel}' in question_lower or f'{channel} channel' in question_lower or f'in {channel}' in question_lower:
                logger.info(f"Detected channel filter: {channel}")
                return channel

        return None

    def _filter_quality_messages(self, messages: List[Dict], limit: int) -> List[Dict]:
        """
        Filter out low-quality messages (bot notifications, joins, etc.).

        Args:
            messages: List of messages from search
            limit: Maximum number of messages to return

        Returns:
            Filtered list of quality messages
        """
        quality_messages = []

        for msg in messages:
            text = msg.get('text', '').lower()

            # Skip if message is too short
            if len(text.strip()) < 10:
                continue

            # Skip common bot notification patterns
            skip_patterns = [
                'has joined the channel',
                'has left the channel',
                'set the channel topic',
                'set the channel description',
                'uploaded a file',
                'renamed the channel',
                'archived the channel',
                'pinned a message',
            ]

            if any(pattern in text for pattern in skip_patterns):
                continue

            # Skip if message is mostly mentions (like "@user @user @user")
            mention_count = text.count('<@')
            word_count = len(text.split())
            if word_count > 0 and mention_count / word_count > 0.5:
                continue

            quality_messages.append(msg)

            # Stop once we have enough quality messages
            if len(quality_messages) >= limit:
                break

        logger.info(f"Filtered {len(messages)} messages down to {len(quality_messages)} quality messages")
        return quality_messages

    def _build_context(self, messages: List[Dict]) -> str:
        """
        Build context string from relevant messages with channel-based citations,
        enriched with binding context when available.

        Args:
            messages: List of relevant messages

        Returns:
            Formatted context string
        """
        context_parts = []

        for i, msg in enumerate(messages, 1):
            metadata = msg['metadata']
            channel_name = metadata.get('channel_name', 'unknown')
            user_name = metadata.get('user_name', 'unknown')

            # Parse user mentions in message text and replace with names
            message_text = self._parse_user_mentions(msg['text'])

            context_parts.append(
                f"[#{channel_name}] (from {user_name}):\n{message_text}"
            )

        context = "\n\n".join(context_parts)

        # Enrich with binding context if available
        binding_context = self._enrich_with_bindings(messages)
        if binding_context:
            context = f"{context}\n\n---\n{binding_context}"

        return context

    def _format_knowledge_base(self, results: List[Dict]) -> str:
        """Format abra content search results for inclusion in prompt."""
        parts = []
        seen_sources = set()
        for r in results:
            source = r.get('source_file', 'unknown')
            # Deduplicate by source_file (abra has some duplicate imports)
            if source in seen_sources:
                continue
            seen_sources.add(source)
            content = r.get('content', '')
            # Truncate long content
            if len(content) > 800:
                content = content[:800] + "..."
            sim = r.get('similarity', 0)
            if sim and sim > 0.2:  # Only include reasonably relevant content
                parts.append(f"[Source: {source}]\n{content}")
        return "\n\n".join(parts)

    def _get_search_query_from_thread(
        self,
        question: str,
        thread_ref: str,
        source_type: str = "slack"
    ) -> str:
        """
        For short follow-ups ("look again", "what about X", "try harder"),
        retrieve the most recent substantive user question from the thread
        and use it as the search query.

        This mirrors how Claude Code handles context: the model sees the full
        conversation, but retrieval/search needs a meaningful query. Claude Code
        doesn't re-search on "try again" — it already has the full context.
        For amebo, we need to re-search because our retrieval is per-turn.
        """
        try:
            from src.db.repositories.thread_repo import ThreadRepo
            repo = ThreadRepo()

            # Find the thread
            thread = repo.get_or_create_thread(
                source_type=source_type,
                source_ref=thread_ref,
                workspace_id=self.workspace_id
            )
            turns = repo.get_turns(thread['id'])

            # Walk backwards through user turns to find a substantive question
            for turn in reversed(turns):
                if turn['role'] != 'user':
                    continue
                content = turn['content']
                # Strip author prefix like "[slack:U123] "
                if content.startswith('[') and '] ' in content:
                    content = content.split('] ', 1)[1]
                # Skip short follow-ups
                if len(content.split()) <= 5:
                    continue
                # Found a real question — use it
                return content

        except Exception as e:
            logger.warning(f"Could not get thread context for search: {e}")

        return question

    def _search_knowledge_base(self, question: str, limit: int = 5) -> List[Dict]:
        """
        Search abra's content store (project docs, meeting notes, reference docs)
        for content relevant to the question. Returns list of content dicts.
        """
        if not self._binding_service:
            return []
        try:
            return self._binding_service.repo.search_content(question, limit=limit)
        except Exception as e:
            logger.warning(f"Knowledge base search failed: {e}")
            return []

    def _enrich_with_bindings(self, messages: List[Dict]) -> str:
        """
        Extract names/terms from search results and look up bindings.
        Returns formatted binding context string, or empty string.
        """
        if not self._binding_service:
            return ""

        try:
            # Extract unique names from messages (user names, mentioned names)
            names = set()
            for msg in messages:
                metadata = msg.get('metadata', {})
                user_name = metadata.get('user_name', '')
                if user_name and user_name != 'unknown':
                    names.add(user_name)

                # Extract @mentions from message text
                text = msg.get('text', '')
                import re
                mention_pattern = r'@(\w+)'
                for match in re.finditer(mention_pattern, text):
                    names.add(match.group(1))

            if not names:
                return ""

            # Batch lookup bindings
            enrichment = self._binding_service.enrich_names(list(names))
            if not enrichment:
                return ""

            return self._binding_service.format_for_prompt(enrichment)

        except Exception as e:
            logger.warning(f"Binding enrichment failed: {e}")
            return ""

    def _parse_user_mentions(self, text: str) -> str:
        """
        Parse user mentions in Slack message format (<@USERID>) and replace with usernames.

        Args:
            text: Message text with user mentions

        Returns:
            Text with mentions replaced by names
        """
        import re
        from src.db.connection import DatabaseConnection

        # Find all user mentions in format <@USERID> or <@USERID|username>
        mention_pattern = r'<@([A-Z0-9]+)(?:\|([^>]+))?>'
        matches = re.findall(mention_pattern, text)

        if not matches:
            return text

        # Build a map of user IDs to names
        user_ids = [match[0] for match in matches]
        user_map = {}

        try:
            conn = DatabaseConnection.get_connection()
            try:
                cur = conn.cursor()

                # Look up usernames from users table
                cur.execute(
                    """
                    SELECT user_id, real_name, display_name
                    FROM users
                    WHERE workspace_id = %s AND user_id = ANY(%s)
                    """,
                    (self.workspace_id, user_ids)
                )

                for row in cur.fetchall():
                    user_id, real_name, display_name = row
                    # Prefer display_name, fall back to real_name
                    user_map[user_id] = display_name or real_name or user_id

                cur.close()
            finally:
                DatabaseConnection.return_connection(conn)

        except Exception as e:
            logger.warning(f"Error looking up user mentions: {e}")

        # Replace mentions in text
        def replace_mention(match):
            user_id = match.group(1)
            username_in_mention = match.group(2)  # From <@USERID|username> format

            # Use the username if provided in the mention, otherwise lookup
            if username_in_mention:
                return f"@{username_in_mention}"
            elif user_id in user_map:
                return f"@{user_map[user_id]}"
            else:
                # Fall back to showing the ID if we can't resolve it
                return f"@{user_id}"

        return re.sub(mention_pattern, replace_mention, text)

    def _generate_answer_with_claude(
        self,
        question: str,
        context: str,
        messages: List[Dict]
    ) -> Dict:
        """
        Generate answer using Claude API.

        Args:
            question: User's question
            context: Context from messages
            messages: Original messages for sources

        Returns:
            Answer dict
        """
        identity = _load_identity_prompt()

        # Check if a skill matches this question
        skill_instructions = _match_skill(question)

        system_prompt = f"""{identity}

**Rules for this answer:**
1. ONLY answer based on the provided context — NO external knowledge or assumptions
2. If context doesn't contain the answer, say "I don't have information on that in the workspace history"
3. Be thorough and include ALL relevant details from the context
4. Include key details: who said it, in what channel/document, when
5. Be concise but informative — no filler

**Formatting:**
- Use *single asterisks* for bold (Slack-compatible)
- Write in clear paragraphs
- NO emojis or emoji codes
- NO separate "Sources:" or "Confidence:" sections"""

        if skill_instructions:
            system_prompt += f"\n\n**Skill-specific instructions:**\n{skill_instructions}"

        user_prompt = f"""Question: {question}

Workspace Knowledge:
{context}

Answer the question based on this context. Be comprehensive and include all relevant details."""

        try:
            response = self.client.messages.create(
                model=resolve_model("claude-sonnet-4-6"),
                max_tokens=1000,
                system=system_prompt,
                messages=[
                    {"role": "user", "content": user_prompt}
                ]
            )

            answer_text = first_text(response)

            # Extract confidence percentage and explanation (and remove from answer)
            confidence, confidence_explanation = self._extract_confidence(answer_text)

            # Remove confidence line from answer text (handles emoji codes too)
            confidence_pattern = r':?\w*:?\s*\*?\*?Confidence:\s*\d+%\s*\*?\*?\s*[-–]\s*.+?(?:\n|$)'
            answer_text = re.sub(confidence_pattern, '', answer_text, flags=re.IGNORECASE | re.MULTILINE).strip()

            # Remove any standalone "Related Links:" or "Sources:" sections Claude might add
            # This handles variations like ":link: Related Links:" or "**Sources:**"
            answer_text = re.sub(r':?\w*:?\s*\*{0,2}Related Links?:?\*{0,2}\s*\n.*?(?=\n\n|\Z)', '', answer_text, flags=re.IGNORECASE | re.DOTALL)
            answer_text = re.sub(r':?\w*:?\s*\*{0,2}Sources?:?\*{0,2}\s*\n.*?(?=\n\n|\Z)', '', answer_text, flags=re.IGNORECASE | re.DOTALL)

            # Remove numbered source citations like "[1] #standup - user: text..."
            answer_text = re.sub(r'\[\d+\]\s+#[\w-]+\s+-\s+[^:]*:\s+_[^_]+_\n?', '', answer_text)

            # Remove emoji shortcodes from the entire answer
            answer_text = re.sub(r':[\w_]+:', '', answer_text)

            # Convert markdown bold (**text**) to Slack bold (*text*)
            # This ensures compatibility even if Claude doesn't follow instructions
            answer_text = re.sub(r'\*\*([^\*]+?)\*\*', r'*\1*', answer_text)

            # Clean up extra blank lines
            answer_text = re.sub(r'\n{3,}', '\n\n', answer_text).strip()

            # Extract project links from messages
            project_links = self._extract_project_links(messages)

            return {
                'answer': answer_text,
                'sources': self._format_sources(messages),
                'confidence': confidence,
                'confidence_explanation': confidence_explanation,
                'project_links': project_links,
                'context_used': len(messages),
                'model': 'claude-3-5-sonnet'
            }

        except Exception as e:
            logger.error(f"Failed to generate answer with Claude: {e}")
            return {
                'answer': f"I found relevant messages but encountered an error generating an answer: {str(e)}",
                'sources': self._format_sources(messages),
                'confidence': 0,
                'confidence_explanation': f'Error: {str(e)}',
                'project_links': [],
                'context_used': len(messages)
            }

    def _generate_with_thread_context(
        self,
        question: str,
        thread_ref: str,
        source_type: str = "slack",
        author_info: Optional[str] = None,
        instance_slug: Optional[str] = None,
        allow_tools: bool = True,
        conversation: Optional[Dict] = None,
        skill: Optional[str] = None,
    ) -> Dict:
        """
        Agentic answer generation — mirrors the Claude Code pattern.

        Instead of pre-retrieving context and stuffing it into the prompt,
        we give Claude tools and let it decide what to search. The model
        sees the full thread history and chooses when to search KB, Slack,
        contacts, or just answer from context it already has.

        Loop: call Claude with tools → if tool_use, execute and loop → stop on text.
        """
        from src.services.conversation_manager import ConversationManager, apply_cache_control
        from src.tools.registry import get_tools_for_instance, execute_tool

        try:
            mgr = ConversationManager(
                source_type=source_type,
                source_ref=thread_ref,
                workspace_id=self.workspace_id,
                instance_slug=instance_slug
            )

            # Build system prompt + thread history (no knowledge_context — tools replace it)
            system_prompt, conv_messages = mgr.build_messages(
                new_question=question,
                knowledge_context="",  # No pre-stuffed context; model uses tools
                author_info=author_info
            )

            # Model-driven skill selection: show the catalog; the model loads the
            # full skill(s) it wants via the load_skill tool during the loop.
            # Skipped on the read-only path (allow_tools=False): skills are org
            # data (arch §7) and must not leak to an unknown user, and without
            # the load_skill tool the catalog is useless anyway.
            if allow_tools:
                from src.services.prompt_layers import catalog as _catalog
                shapes = _catalog("shapes", self.org_id)
                if shapes:
                    system_prompt += f"\n\n{shapes}"
                catalog = _skill_catalog()
                if catalog:
                    system_prompt += f"\n\n{catalog}"

                # A skill the person picked themselves is loaded outright, so
                # they never see its instructions and never have to type them.
                if skill:
                    chosen = _chosen_skill_block(skill, self.org_id)
                    if chosen:
                        system_prompt += f"\n\n{chosen}"

            # Get tools for this instance. allow_tools=False (public/unknown-user
            # path) offers ZERO tools, so the model structurally cannot execute
            # anything — a read-only answer from assembled knowledge only. The
            # trust gate is a second, independent guard when a principal is set.
            if not allow_tools:
                tools = []
            else:
                # Admin elevation stays INSIDE the org: the instance's own
                # config.admin_tools on top of its allowed_tools. This used to
                # call get_all_tool_schemas() and hand every registered tool to
                # any org's admin, including the CLI passthroughs that run on
                # the legacy org's credentials.
                tools = get_tools_for_instance(
                    mgr._instance, admin=getattr(self, "full_tools", False)
                )
            logger.info(f"Available tools: {[t['name'] for t in tools]}")

            # Apply prompt caching
            system_prompt += CITE_NOTE
            system_blocks, cached_messages = apply_cache_control(system_prompt, conv_messages)

            # --- Agentic loop (Claude Code pattern) ---
            # Model is config, never a hardcoded id (a stale hardcoded model id
            # once 404'd the whole QA path). AMEBO_QA_MODEL names the model we
            # WANT; resolve_model maps it onto whatever the configured provider
            # actually serves, so under AMEBO_LLM_PROVIDER=minimax the request
            # resolves to MINIMAX_MODEL and AMEBO_QA_MODEL has no effect until
            # the provider is switched back. Process-global env, not per-instance.
            qa_model = resolve_model(os.getenv("AMEBO_QA_MODEL", "claude-sonnet-4-6"))
            # Tool-round budget. The last round is never spent on a tool: when the
            # budget runs out the loop makes one final tool-free call so the user
            # always gets an answer instead of the model's mid-work narration.
            MAX_TOOL_ROUNDS = int(os.getenv("AMEBO_QA_MAX_TOOL_ROUNDS", "16"))
            tool_round = 0
            logger.info(f"[qa] model={qa_model} tools={[t['name'] for t in tools]}")

            sources = Sources(start=next_tag_number(cached_messages),
                              known=" ".join(mgr.opened_sites()), said=question)

            def _fix(request: str) -> str:
                cached_messages.append({"role": "assistant", "content": last_answer[0] or "(no answer)"})
                cached_messages.append({"role": "user", "content": request})
                return _loop()

            create_kwargs = dict(
                model=qa_model,
                max_tokens=2000,
                system=system_blocks,
                messages=cached_messages,
            )
            if tools:  # omit the param entirely when read-only (no tools offered)
                create_kwargs["tools"] = tools
            last_answer = [""]

            def _loop():
                nonlocal tool_round
                response = self.client.messages.create(**create_kwargs)
                logger.info(f"[qa] round 0 stop_reason={response.stop_reason}")

                while response.stop_reason == "tool_use" and tool_round < MAX_TOOL_ROUNDS:
                    tool_round += 1

                    # Collect all tool_use blocks from this response
                    tool_results = []
                    for block in response.content:
                        if block.type == "tool_use":
                            logger.info(f"Tool call [{tool_round}]: {block.name}({block.input})")
                            result = execute_tool(
                                block.name, block.input,
                                workspace_id=self.workspace_id,
                                org_id=self.org_id,
                                org_context=self.org_context,
                                principal=self.principal,
                                # Owner (admin) directing live -> gated tools execute
                                # now instead of drafting. Non-admin stays gated.
                                auto_execute=self.full_tools,
                                conversation=conversation,
                            )
                            logger.info(f"Tool result [{tool_round}]: {len(result)} chars")
                            tool_results.append({
                                "type": "tool_result",
                                "tool_use_id": block.id,
                                "content": sources.add(source_label(block.name, block.input), result),
                            })

                    # Budget awareness: without this the model spends every round
                    # researching and trips the cap still mid-plan, and the user gets
                    # its "I'll go check..." narration as the answer (seen live
                    # 2026-07-21). Same fix the claw loop already carries.
                    remaining = MAX_TOOL_ROUNDS - tool_round
                    tool_results.append({
                        "type": "text",
                        "text": (
                            f"[budget] {remaining} tool round(s) left, then you must "
                            "answer. Prefer answering with what you already have over "
                            "one more lookup. Only what was found. Do not describe your process."
                        ),
                    })

                    # Append assistant response + tool results to messages
                    cached_messages.append({
                        "role": "assistant",
                        "content": _serialize_blocks(response.content)
                    })
                    cached_messages.append({
                        "role": "user",
                        "content": tool_results
                    })

                    # Call Claude again with full history including tool results
                    response = self.client.messages.create(
                        model=qa_model,
                        max_tokens=2000,
                        system=system_blocks,
                        messages=cached_messages,
                        tools=tools
                    )
                    logger.info(f"[qa] round {tool_round} stop_reason={response.stop_reason}")

                # Budget exhausted with the model still asking for tools. Do NOT run
                # them — spend the reserved step on an answer instead. Every tool_use
                # block must still be answered by a tool_result block for the request
                # to be valid, so the pending calls get an explicit "not executed"
                # result, and tool_choice=none makes another tool call structurally
                # impossible rather than merely discouraged.
                if response.stop_reason == "tool_use":
                    pending = [b for b in response.content if b.type == "tool_use"]
                    logger.warning(
                        "[qa] budget exhausted at round %s/%s with %s pending tool call(s): %s "
                        "— forcing a tool-free final answer",
                        tool_round, MAX_TOOL_ROUNDS, len(pending), [b.name for b in pending],
                    )
                    closing = [{
                        "type": "tool_result",
                        "tool_use_id": b.id,
                        "content": "Not executed: the tool-round budget for this turn is spent.",
                    } for b in pending]
                    closing.append({
                        "type": "text",
                        "text": (
                            "[budget] No tool rounds left. Answer now with what you already "
                            "have. Be explicit about what you could not check, so the person "
                            "can ask a narrower follow-up."
                        ),
                    })
                    cached_messages.append({
                        "role": "assistant",
                        "content": _serialize_blocks(response.content)
                    })
                    cached_messages.append({"role": "user", "content": closing})
                    response = self.client.messages.create(
                        model=qa_model,
                        max_tokens=2000,
                        system=system_blocks,
                        messages=cached_messages,
                        tools=tools,
                        tool_choice={"type": "none"},
                    )
                    logger.info(f"[qa] final tool-free call stop_reason={response.stop_reason}")

                # Extract final text response
                answer_text = ""
                for block in response.content:
                    if hasattr(block, 'text'):
                        answer_text += block.text

                if not answer_text:
                    # Log WHY we gave up so it's debuggable — not a silent canned reply.
                    block_types = [getattr(b, 'type', '?') for b in response.content]
                    logger.warning(
                        "[qa] empty answer: stop_reason=%s rounds=%s/%s blocks=%s",
                        response.stop_reason, tool_round, MAX_TOOL_ROUNDS, block_types,
                    )
                    # Reaching here means even the reserved tool-free call produced no
                    # text, so this is a model/provider failure, not a spent budget.
                    answer_text = "I wasn't able to generate an answer. Try rephrasing your question."

                last_answer[0] = answer_text
                return answer_text

            # Code checks the answer's citations and claims; a failing answer
            # goes back to the model (tools allowed) and is never sent as it was.
            answer_text = finish(_loop(), sources, _fix)

            # Clean up for Slack formatting
            answer_text = re.sub(r':?\w*:?\s*\*?\*?Confidence:\s*\d+%\s*\*?\*?\s*[-–]\s*.+?(?:\n|$)',
                                 '', answer_text, flags=re.IGNORECASE | re.MULTILINE).strip()
            answer_text = re.sub(r':[\w_]+:', '', answer_text)
            answer_text = re.sub(r'\*\*([^\*]+?)\*\*', r'*\1*', answer_text)
            answer_text = re.sub(r'\n{3,}', '\n\n', answer_text).strip()

            # Store the exchange
            mgr.add_exchange(question, answer_text, author_info=author_info,
                             metadata={"opened": sources.opened()})

            confidence, confidence_explanation = self._extract_confidence(answer_text)
            thread_info = mgr.get_thread_info()

            return {
                'answer': answer_text,
                'sources': [],
                'confidence': confidence,
                'confidence_explanation': confidence_explanation,
                'project_links': [],
                'context_used': tool_round,
                'thread': thread_info,
                # What the tools returned, for the check before a Slack reply.
                'evidence': "\n".join(f"{label}\n{content}" for _, label, content in sources.items),
                'model': 'claude-sonnet-4-agentic'
            }

        except Exception as e:
            logger.error(f"Agentic generation failed: {e}", exc_info=True)
            return {
                'answer': f"Sorry, I encountered an error: {str(e)}",
                'sources': [], 'confidence': 0,
                'confidence_explanation': f'Error: {str(e)}',
                'project_links': [], 'context_used': 0
            }

    def _generate_mock_answer(
        self,
        question: str,
        messages: List[Dict]
    ) -> Dict:
        """
        Generate mock answer (when API key not available).

        Args:
            question: User's question
            messages: Relevant messages

        Returns:
            Mock answer dict
        """
        if messages:
            top_message = messages[0]
            user = top_message['metadata'].get('user_name', 'someone')
            channel = top_message['metadata'].get('channel_name', 'unknown')

            answer = (
                f"Hey! Based on what I saw, {user} mentioned this in #{channel}. "
                f"{top_message['text'][:200]}"
            )
        else:
            answer = "I couldn't find relevant information to answer this question."

        return {
            'answer': answer,
            'sources': self._format_sources(messages),
            'confidence': 50,
            'confidence_explanation': 'Mock mode - medium confidence estimate',
            'project_links': self._extract_project_links(messages),
            'context_used': len(messages),
            'model': 'mock'
        }

    def _extract_confidence(self, answer: str) -> Tuple[int, str]:
        """
        Extract confidence percentage from Claude's answer.

        Args:
            answer: Generated answer with confidence line

        Returns:
            Tuple of (confidence percentage 0-100, explanation string)
        """
        # Look for "Confidence: X% - explanation" pattern (with emoji codes, ** or without)
        confidence_pattern = r':?\w*:?\s*\*?\*?Confidence:\s*(\d+)%\s*\*?\*?\s*[-–]\s*(.+?)(?:\n|$)'
        match = re.search(confidence_pattern, answer, re.IGNORECASE | re.MULTILINE)

        if match:
            confidence = int(match.group(1))
            explanation = match.group(2).strip()
            # Remove emoji codes from explanation
            explanation = re.sub(r':[\w_]+:', '', explanation).strip()
            return confidence, explanation

        # Fallback: assess based on content
        answer_lower = answer.lower()

        if any(phrase in answer_lower for phrase in [
            "couldn't find", "don't have", "no information"
        ]):
            return 10, "No relevant information found"

        if any(phrase in answer_lower for phrase in [
            "not sure", "unclear", "uncertain"
        ]):
            return 30, "Limited or unclear information"

        if any(phrase in answer_lower for phrase in [
            "might", "possibly", "seems"
        ]):
            return 55, "Some relevant information but not definitive"

        # Default medium confidence
        return 65, "Relevant information found"

    def _extract_project_links(self, messages: List[Dict]) -> List[Dict]:
        """
        Extract GitHub repos and documentation links from messages.

        Args:
            messages: List of messages

        Returns:
            List of found links with metadata
        """
        links = []
        seen_urls = set()

        # Regex patterns for project-related URLs
        github_pattern = r'https?://(?:www\.)?github\.com/[\w\-]+/[\w\-.]+'
        docs_patterns = [
            r'https?://[\w\-]+\.(?:readthedocs\.io|github\.io)/[\w\-./]*',
            r'https?://docs?\.[\w\-]+\.[a-z]{2,}/[\w\-./]*',
        ]

        for msg in messages:
            text = msg.get('text', '')
            metadata = msg.get('metadata', {})

            # Extract GitHub repos
            for match in re.finditer(github_pattern, text, re.IGNORECASE):
                url = match.group(0).rstrip('.,!?)')
                if url not in seen_urls:
                    seen_urls.add(url)
                    links.append({
                        'type': 'github',
                        'url': url,
                        'source_channel': metadata.get('channel_name', 'unknown')
                    })

            # Extract documentation links
            for pattern in docs_patterns:
                for match in re.finditer(pattern, text, re.IGNORECASE):
                    url = match.group(0).rstrip('.,!?)')
                    if url not in seen_urls:
                        seen_urls.add(url)
                        links.append({
                            'type': 'documentation',
                            'url': url,
                            'source_channel': metadata.get('channel_name', 'unknown')
                        })

        return links

    def _format_friendly_timestamp(self, timestamp: str) -> str:
        """
        Format timestamp in friendly format like 'Dec 15, 2pm'.

        Args:
            timestamp: ISO timestamp or Slack timestamp

        Returns:
            Friendly formatted timestamp
        """
        from datetime import datetime

        try:
            # Handle Slack timestamp (Unix timestamp with decimal)
            if '.' in timestamp and len(timestamp.split('.')[0]) == 10:
                dt = datetime.fromtimestamp(float(timestamp))
            else:
                # Handle ISO format
                dt = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))

            # Format as "Dec 15, 2pm"
            month = dt.strftime('%b')
            day = dt.day
            hour = dt.hour

            # Convert to 12-hour format
            if hour == 0:
                time_str = "12am"
            elif hour < 12:
                time_str = f"{hour}am"
            elif hour == 12:
                time_str = "12pm"
            else:
                time_str = f"{hour-12}pm"

            return f"{month} {day}, {time_str}"
        except Exception:
            return "recently"

    def _format_style_a_response(
        self,
        answer_text: str,
        messages: List[Dict],
        max_sources: int = 3
    ) -> str:
        """
        Format response in Style A with 'What I found:' section.

        Args:
            answer_text: Claude's generated answer
            messages: Source messages
            max_sources: Maximum sources to show (default 3)

        Returns:
            Formatted response with sources
        """
        # Build "What I found:" section
        if not messages:
            return answer_text

        sources_lines = ["\n\nWhat I found:"]

        for i, msg in enumerate(messages[:max_sources], 1):
            metadata = msg['metadata']
            channel = metadata.get('channel_name', 'unknown')
            user = metadata.get('user_name', 'unknown')
            timestamp_str = self._format_friendly_timestamp(metadata.get('timestamp', ''))

            # Get quote (truncate if too long)
            quote = msg['text'].strip()
            if len(quote) > 150:
                quote = quote[:147] + "..."

            # Format: • User's update in #channel (timestamp): "quote"
            sources_lines.append(
                f'• {user}\'s update in #{channel} ({timestamp_str}): "{quote}"'
            )

        # Add indicator if there are more sources
        if len(messages) > max_sources:
            sources_lines.append(f"\n...and {len(messages) - max_sources} more")

        return answer_text + "\n".join(sources_lines)

    def _format_sources(self, messages: List[Dict]) -> List[Dict]:
        """
        Format source messages for response with reference numbers.
        Looks up usernames from database if not in metadata.

        Args:
            messages: Relevant messages

        Returns:
            List of formatted source dicts
        """
        from src.db.connection import DatabaseConnection

        sources = []

        # Collect user IDs that need lookup
        user_ids_to_lookup = set()
        for msg in messages[:10]:
            metadata = msg['metadata']
            if not metadata.get('user_name'):
                user_id = metadata.get('user_id')
                if user_id:
                    user_ids_to_lookup.add(user_id)

        # Lookup usernames if needed
        user_map = {}
        if user_ids_to_lookup:
            conn = DatabaseConnection.get_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT user_id, COALESCE(display_name, real_name, user_name) as name
                        FROM users
                        WHERE workspace_id = %s AND user_id = ANY(%s)
                        """,
                        (self.workspace_id, list(user_ids_to_lookup))
                    )
                    user_map = {row[0]: row[1] for row in cur.fetchall()}
            finally:
                DatabaseConnection.return_connection(conn)

        # Format sources
        for i, msg in enumerate(messages[:10], 1):  # Top 10 sources
            metadata = msg['metadata']
            channel = metadata.get('channel_name', '') or 'unknown'

            # Get username from metadata or lookup
            user_id = metadata.get('user_id', '')
            user = metadata.get('user_name', '') or user_map.get(user_id, 'unknown')

            sources.append({
                'reference_number': i,
                'text': msg['text'][:200] + ('...' if len(msg['text']) > 200 else ''),
                'channel': channel,
                'user': user,
                'timestamp': metadata.get('timestamp', ''),
                'distance': msg.get('distance', 0)
            })

        return sources

    def answer_with_follow_up(
        self,
        question: str,
        conversation_history: Optional[List[Dict]] = None
    ) -> Dict:
        """
        Answer question with conversation context (for multi-turn Q&A).

        Args:
            question: User's question
            conversation_history: Previous Q&A turns

        Returns:
            Answer dict
        """
        # For now, just answer the question
        # In future, use conversation_history to maintain context
        return self.answer_question(question)

    def suggest_related_questions(
        self,
        original_question: str,
        n_suggestions: int = 3
    ) -> List[str]:
        """
        Suggest related follow-up questions.

        Args:
            original_question: Original question asked
            n_suggestions: Number of suggestions

        Returns:
            List of suggested questions
        """
        # Get context from original question
        relevant_messages = self.query_service.semantic_search(
            query=original_question,
            n_results=20
        )

        if not relevant_messages:
            return []

        # Extract topics/keywords from messages
        # In production, use LLM to generate better suggestions
        suggestions = [
            "Who is the expert on this topic?",
            "When was this last discussed?",
            "Are there any related GitHub PRs?"
        ]

        return suggestions[:n_suggestions]


if __name__ == "__main__":
    # Test the Q&A service
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )

    print("Testing Q&A Service...\n")

    qa = QAService(workspace_id='W_DEFAULT')

    # Test questions
    test_questions = [
        "What hackathon projects are people working on?",
        "How do I join the hackathon?",
        "What are people building in the standup channel?"
    ]

    for i, question in enumerate(test_questions, 1):
        print(f"\n{'='*60}")
        print(f"Question {i}: {question}")
        print('='*60)

        result = qa.answer_question(question, n_context_messages=5)

        print(f"\nAnswer ({result['confidence']} confidence):")
        print(result['answer'])

        print(f"\nSources ({result['context_used']} messages used):")
        for j, source in enumerate(result['sources'][:3], 1):
            print(f"  {j}. #{source['channel']} - {source['user']}")
            print(f"     {source['text'][:80]}...")

    print("\n" + "="*60)
    print("Q&A Service test complete!")

    from src.db.connection import DatabaseConnection
    DatabaseConnection.close_all_connections()

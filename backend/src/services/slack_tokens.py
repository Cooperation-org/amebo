"""Which Slack bot token to use for a workspace.

One Slack app, installed in several workspaces. Each install leaves its own bot
token in `installations` (keyed by team id). The env SLACK_BOT_TOKEN is the
first install's token and stays the answer when a workspace has no row.
"""
import logging
import os
from typing import Dict, Optional, Tuple

logger = logging.getLogger(__name__)

_tokens: Dict[str, str] = {}
_identities: Dict[str, Tuple[str, str]] = {}


def bot_token_for(team_id: Optional[str]) -> Optional[str]:
    """The bot token for this Slack workspace (team id)."""
    if team_id:
        if team_id in _tokens:
            return _tokens[team_id]
        from src.services.credential_service import CredentialService
        creds = CredentialService().get_credentials(team_id)
        if creds and creds.get("bot_token"):
            _tokens[team_id] = creds["bot_token"]
            return _tokens[team_id]
    return os.getenv("SLACK_BOT_TOKEN")


async def bot_identity_for(team_id: Optional[str]) -> Tuple[str, str]:
    """(bot user id, team id) of amebo in this workspace."""
    token = bot_token_for(team_id)
    if token not in _identities:
        from slack_sdk.web.async_client import AsyncWebClient
        auth = await AsyncWebClient(token=token).auth_test()
        _identities[token] = (auth["user_id"], auth["team_id"])
    return _identities[token]

"""
    Shared utilities for Discord webhook notification scripts.

    Provides common constants, text helpers, and the webhook sender used by `notify_discord.py`, `notify_github_events.py`
    and `notify_pr_review.py`.
"""
import os
from logging import INFO, Logger, basicConfig, getLogger
from pathlib import Path
from typing import Final, Optional

from discord_webhook import DiscordEmbed, DiscordWebhook

GITHUB_AVATAR_URL: Final[str] = 'https://avatars.githubusercontent.com/u/9919?s=200&v=4'
GITHUB_USERNAME: Final[str] = 'GitHub Event Notification'
LOG_FORMAT: Final[str] = '%(levelname)s\t%(message)s'
EMBED_FIELD_LIMIT: Final[int] = 1000
FOOTER_PREFIX: Final[str] = 'GitHub Actions'
FOOTER_SEPARATOR: Final[str] = ' • '

def get_logger(name: str) -> Logger:
    """
        Configures the root logger and returns a named logger.

        Calls `basicConfig` once to set the shared log format and level.
        Each script should call this with `__name__` to obtain its logger.

        Args:
            name (str): Logger name, typically `__name__` of the calling module.

        Returns:
            Logger: Configured logger instance.
    """
    basicConfig(level=INFO, format=LOG_FORMAT)

    return getLogger(name)

def truncate(text: str, limit: int = EMBED_FIELD_LIMIT) -> str:
    """
        Truncates text to the specified character limit.

        Args:
            text  (str): Input text.
            limit (int): Maximum character count.

        Returns:
            str: Truncated text with ellipsis if needed.
    """
    if len(text) < limit:
        return text

    return text[:limit] + '\n...'

def get_repository_name() -> Optional[str]:
    """
        Returns the repository name (without owner) of the running workflow.

        Reads `GITHUB_REPOSITORY` (owner/repo format), which GitHub Actions sets automatically.

        Returns:
            Optional[str]: Repository name such as 'project-template', or None if the variable is not set.
    """
    full_name = os.environ.get('GITHUB_REPOSITORY', '').strip()

    if not full_name:
        return None

    return full_name.rsplit('/', maxsplit=1)[-1]

def build_footer_text() -> str:
    """
        Builds the footer text shared by every notification.

        Returns:
            str: Text like 'GitHub Actions • project-template', or 'GitHub Actions' if the repository is unknown.
    """
    repo_name = get_repository_name()

    if repo_name is None:
        return FOOTER_PREFIX

    return f'{FOOTER_PREFIX}{FOOTER_SEPARATOR}{repo_name}'

def send_embed(
    webhook_url: str,
    embed: DiscordEmbed,
    attachment_path: Optional[Path] = None,
    attachment_name: Optional[str] = None
) -> None:
    """
        Sends a Discord embed via webhook with automatic rate-limit retry.

        The shared footer (see `build_footer_text`) is always set here, so callers do not need to set it themselves.

        Args:
            webhook_url                (str): Discord webhook URL.
            embed             (DiscordEmbed): Embed object to send.
            attachment_path (Optional[Path]): File to attach to the message. Skipped if None or missing.
            attachment_name  (Optional[str]): File name shown in Discord. Defaults to the attachment's own name.

        Raises:
            RuntimeError: If the webhook request fails.
    """
    webhook = DiscordWebhook(
        url=webhook_url,
        username=GITHUB_USERNAME,
        avatar_url=GITHUB_AVATAR_URL,
        rate_limit_retry=True
    )
    embed.set_footer(text=build_footer_text())
    webhook.add_embed(embed=embed)

    if attachment_path is not None and attachment_path.is_file():
        webhook.add_file(
            file=attachment_path.read_bytes(),
            filename=attachment_name or attachment_path.name
        )

    res = webhook.execute()

    if not res.ok:
        raise RuntimeError(f'Discord webhook failed: HTTP {res.status_code} {res.text}')

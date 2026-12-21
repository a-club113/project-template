"""
    Discord notification script for GitHub Actions CI/CD pipeline results.

    Sends formatted embed notifications to a Discord webhook with test results, coverage information, deployment status,
    dependency update results, and Terraform plan summaries.
"""
import json
import os
import sys
from argparse import ArgumentParser, Namespace
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Final, Literal, NotRequired, Optional, TypedDict, cast

from _discord_common import get_logger, send_embed, truncate
from discord_webhook import DiscordEmbed

logger = get_logger(__name__)

STATUS_CONFIG: Final[dict[str, dict[str, str]]] = {
    'success': {
        'color': '57f287',
        'emoji': '✅'
    },
    'failure': {
        'color': 'ed4245',
        'emoji': '❌'
    },
    'cancelled': {
        'color': 'faa61a',
        'emoji': '⚠️'
    },
    'skipped': {
        'color': '95a5a6',
        'emoji': '⏭️'
    }
}

type PlanAction = Literal['create', 'update', 'replace', 'delete', 'import']

PLAN_ACTION_LABELS: Final[dict[PlanAction, tuple[str, str]]] = {
    'create': ('➕', 'add'),
    'update': ('🔄', 'change'),
    'replace': ('♻️', 'replace'),
    'delete': ('➖', 'destroy'),
    'import': ('📥', 'import')
}
PLAN_COLOR_CHANGES: Final[str] = '5865f2'
PLAN_COLOR_NO_CHANGES: Final[str] = '57f287'
PLAN_COLOR_DESTRUCTIVE: Final[str] = 'faa61a'
PLAN_RESOURCE_LIST_LIMIT: Final[int] = 1000

class TerraformChange(TypedDict):
    """ The `change` object of a resource change in `terraform show -json` output. """
    actions: list[str]
    importing: NotRequired[dict[str, str]]

class TerraformResourceChange(TypedDict):
    """ An element of `resource_changes` in `terraform show -json` output. """
    address: str
    change: TerraformChange

class TerraformPlanJson(TypedDict):
    """ The subset of `terraform show -json` output used by this script. """
    resource_changes: NotRequired[list[TerraformResourceChange]]

@dataclass
class PlanSummary:
    """
        Aggregated summary of a Terraform plan.

        Attributes:
            resources (dict[PlanAction, list[str]]): Resource addresses grouped by planned action.
    """
    resources: dict[PlanAction, list[str]] = field(default_factory=lambda: {action: [] for action in PLAN_ACTION_LABELS})

    @property
    def has_changes(self) -> bool:
        """ Whether the plan contains any change. """
        return any(self.resources.values())

    @property
    def is_destructive(self) -> bool:
        """ Whether the plan destroys or replaces any resource. """
        return bool(self.resources['delete'] or self.resources['replace'])
def _parse_commit_timestamp(raw: Optional[str]) -> Optional[str]:
    """
        Validates and returns the commit timestamp string for Discord embeds.

        Args:
            raw (Optional[str]): Raw timestamp string from GitHub context.

        Returns:
            Optional[str]: The original ISO 8601 string if valid, or None if parsing fails.
    """
    if not raw:
        return None

    try:
        datetime.fromisoformat(raw)

        return raw
    except ValueError:
        return None

def _format_code_size(raw: Optional[str]) -> Optional[str]:
    """
        Formats a raw byte count string into a human-readable size string.

        Args:
            raw (Optional[str]): Raw byte count string from Lambda API.

        Returns:
            Optional[str]: Formatted string like '1.23 MB' or '456 KB', or None if invalid.
    """
    if not raw:
        return None

    try:
        size = int(raw)

        if size >= 1024 * 1024:
            return f'{size / (1024 * 1024):.2f} MB'
        elif size >= 1024:
            return f'{size / 1024:.1f} KB'
        else:
            return f'{size} B'
    except ValueError:
        return None

def _classify_actions(actions: list[str]) -> Optional[PlanAction]:
    """
        Converts the raw action list of a resource change into a single plan action.

        Args:
            actions (list[str]): Raw actions from `terraform show -json` (e.g. ['delete', 'create']).

        Returns:
            Optional[PlanAction]: The plan action, or None for no-op / read.
    """
    action_set = set(actions)

    if action_set == {'create', 'delete'}:
        return 'replace'
    elif action_set == {'create'}:
        return 'create'
    elif action_set == {'update'}:
        return 'update'
    elif action_set == {'delete'}:
        return 'delete'
    else:
        return None

def _load_plan_summary(plan_json_path: Path) -> Optional[PlanSummary]:
    """
        Loads `terraform show -json` output and aggregates resource changes by action.

        Args:
            plan_json_path (Path): Path to the JSON plan file.

        Returns:
            Optional[PlanSummary]: Aggregated summary, or None if the file is missing or malformed.
    """
    if not plan_json_path.is_file():
        logger.warning(f'Plan JSON not found: {plan_json_path}')

        return None

    try:
        plan = cast(TerraformPlanJson, json.loads(plan_json_path.read_text(encoding='utf-8')))
    except json.JSONDecodeError as e:
        logger.warning(f'Failed to parse plan JSON: {e}')

        return None

    summary = PlanSummary()

    for resource_change in plan.get('resource_changes', []):
        change = resource_change['change']
        address = resource_change['address']
        action = _classify_actions(actions=change['actions'])

        if action is not None:
            summary.resources[action].append(address)

        # インポートは他のアクション(no-op / update 等)と同時に発生するため別枠で数える
        if 'importing' in change:
            summary.resources['import'].append(address)

    return summary

def _format_plan_counts(summary: PlanSummary) -> str:
    """
        Formats the number of resources per action as a single line.

        Args:
            summary (PlanSummary): Aggregated plan summary.

        Returns:
            str: Text like '➕ 1 to add / 🔄 2 to change / ...', or 'No changes.' when nothing changes.
    """
    if not summary.has_changes:
        return 'No changes. ✨'

    return ' / '.join(
        f'{emoji} {len(summary.resources[action])} to {label}'
        for action, (emoji, label) in PLAN_ACTION_LABELS.items()
        if summary.resources[action]
    )

def _format_plan_resources(summary: PlanSummary) -> str:
    """
        Formats the changed resource addresses grouped by action.

        Args:
            summary (PlanSummary): Aggregated plan summary.

        Returns:
            str: Lines like '♻️ `aws_iam_role.bot_execution`', truncated to the embed field limit.
    """
    lines = [
        f'{emoji} `{address}`'
        for action, (emoji, _) in PLAN_ACTION_LABELS.items()
        for address in summary.resources[action]
    ]

    return truncate(text='\n'.join(lines), limit=PLAN_RESOURCE_LIST_LIMIT)
def _build_test_embed(
    status: Literal['success', 'failure', 'cancelled'],
    branch: str,
    commit_sha: str,
    commit_message: str,
    commit_timestamp: Optional[str],
    run_url: str,
    actor: str,
    passed: Optional[str],
    failed: Optional[str],
    coverage: Optional[str],
    duration: Optional[str]
) -> DiscordEmbed:
    """
        Builds a Discord embed for test results.

        Args:
            status (Literal['success', 'failure', 'cancelled']): Job status.
            branch                                        (str): Git branch name.
            commit_sha                                    (str): Commit SHA.
            commit_message                                (str): Commit message.
            commit_timestamp                              (str): Commit timestamp (ISO 8601).
            run_url                                       (str): GitHub Actions run URL.
            actor                                         (str): GitHub actor who triggered the run.
            passed                              (Optional[str]): Number of passed tests.
            failed                              (Optional[str]): Number of failed tests.
            coverage                            (Optional[str]): Coverage percentage string (e.g. '92%').
            duration                            (Optional[str]): Test duration in seconds.

        Returns:
            DiscordEmbed: Configured embed instance.
    """
    cfg = STATUS_CONFIG.get(status, STATUS_CONFIG['failure'])
    title = f'{cfg["emoji"]} Test {"Passed" if status == "success" else "Failed"}'
    short_sha = commit_sha[:7] if commit_sha else 'unknown'
    short_msg = (commit_message[:72] + '...') if len(commit_message) > 72 else commit_message
    utc_ts = _parse_commit_timestamp(commit_timestamp)

    embed = DiscordEmbed(title=title, url=run_url, color=cfg['color'])

    if utc_ts:
        embed.set_timestamp(utc_ts)

    embed.add_embed_field(name='🌿 Branch', value=f'`{branch}`', inline=True)
    embed.add_embed_field(name='👤 Actor', value=actor, inline=True)
    embed.add_embed_field(
        name='📝 Commit',
        value=f'[`{short_sha}`]({run_url})\n{short_msg}',
        inline=False
    )

    test_parts = []
    if passed:
        test_parts.append(f'✅ {passed} passed')
    if failed:
        test_parts.append(f'❌ {failed} failed')
    if test_parts:
        embed.add_embed_field(name='🧪 Test Results', value=' / '.join(test_parts), inline=True)

    if coverage:
        try:
            cov_num = round(float(coverage), 1)
            cov_emoji = '🟢' if cov_num >= 85 else ('🟡' if cov_num >= 70 else '🔴')
            embed.add_embed_field(name=f'{cov_emoji} Coverage', value=f'{cov_num} %', inline=True)
        except ValueError:
            pass

    if duration:
        embed.add_embed_field(name='⏱️ Duration', value=f'{duration} s', inline=True)

    embed.set_footer(text='GitHub Actions • twitter-discord-bot-lambda')

    return embed

def _build_deploy_embed(
    status: Literal['success', 'failure', 'cancelled'],
    branch: str,
    commit_sha: str,
    commit_message: str,
    commit_timestamp: Optional[str],
    run_url: str,
    actor: str,
    function_name: str,
    deploy_skipped: bool,
    code_size_before: Optional[str] = None,
    code_size_after: Optional[str] = None
) -> DiscordEmbed:
    """
        Builds a Discord embed for deployment results.

        Args:
            status (Literal['success', 'failure', 'cancelled']): Job status.
            branch                                        (str): Git branch name.
            commit_sha                                    (str): Commit SHA.
            commit_message                                (str): Commit message.
            commit_timestamp                              (str): Commit timestamp (ISO 8601).
            run_url                                       (str): GitHub Actions run URL.
            actor                                         (str): GitHub actor.
            function_name                                 (str): AWS Lambda function name.
            deploy_skipped                               (bool): Whether deploy was skipped (no deployable changes).
            code_size_before                    (Optional[str]): Lambda code size in bytes before deploy.
            code_size_after                     (Optional[str]): Lambda code size in bytes after deploy.

        Returns:
            DiscordEmbed: Configured embed instance.
    """
    if deploy_skipped:
        cfg = STATUS_CONFIG['skipped']
        title = '⏭️ Deploy Skipped'
    else:
        cfg = STATUS_CONFIG.get(status, STATUS_CONFIG['failure'])
        title = f'{cfg["emoji"]} Deploy {"Succeeded" if status == "success" else "Failed"}'

    short_sha = commit_sha[:7] if commit_sha else 'unknown'
    short_msg = (commit_message[:72] + '...') if len(commit_message) > 72 else commit_message
    utc_ts = _parse_commit_timestamp(commit_timestamp)

    embed = DiscordEmbed(title=title, url=run_url, color=cfg['color'])

    if utc_ts:
        embed.set_timestamp(utc_ts)

    embed.add_embed_field(name='🌿 Branch', value=f'`{branch}`', inline=True)
    embed.add_embed_field(name='👤 Actor', value=actor, inline=True)
    embed.add_embed_field(
        name='📝 Commit',
        value=f'[`{short_sha}`]({run_url})\n{short_msg}',
        inline=False,
    )

    if deploy_skipped:
        embed.add_embed_field(
            name='ℹ️ Skip Reason',
            value='No changes in `src/`、`pyproject.toml`、`uv.lock`',
            inline=False
        )
    else:
        embed.add_embed_field(name='🚀 Lambda Function', value=f'`{function_name}`', inline=True)
        embed.add_embed_field(name='📦 Deploy Target', value='AWS Lambda (ap-northeast-1)', inline=True)

        size_before = _format_code_size(code_size_before)
        size_after = _format_code_size(code_size_after)

        if size_before and size_after:
            try:
                diff_bytes = int(code_size_after) - int(code_size_before)  # type: ignore[arg-type]
                sign = '+' if diff_bytes >= 0 else ''
                diff_kb = diff_bytes / 1024
                diff_str = f'{sign}{diff_kb:.1f} KB'
                size_value = f'{size_before} → {size_after} (`{diff_str}`)'
            except (ValueError, TypeError):
                size_value = f'{size_before} → {size_after}'

            embed.add_embed_field(name='📊 Code Size', value=size_value, inline=False)
        elif size_after:
            embed.add_embed_field(name='📊 Code Size', value=size_after, inline=True)

    embed.set_footer(text='GitHub Actions • twitter-discord-bot-lambda')

    return embed

def _build_dependencies_embed(
    status: Literal['success', 'failure', 'cancelled'],
    branch: str,
    commit_sha: str,
    commit_message: str,
    commit_timestamp: Optional[str],
    run_url: str,
    actor: str,
    updated_files: str,
    no_changes: bool,
    rolled_back: bool
) -> DiscordEmbed:
    """
        Builds a Discord embed for dependency update results.

        Args:
            status (Literal['success', 'failure', 'cancelled']): Job status.
            branch                                        (str): Git branch name.
            commit_sha                                    (str): Commit SHA.
            commit_message                                (str): Commit message.
            commit_timestamp                              (str): Commit timestamp (ISO 8601).
            run_url                                       (str): GitHub Actions run URL.
            actor                                         (str): GitHub actor.
            updated_files                                 (str): Files the update job may change.
            no_changes                                   (bool): Whether the dependencies were already up to date.
            rolled_back                                  (bool): Whether the update was reverted because tests failed.

        Returns:
            DiscordEmbed: Configured embed instance.
    """
    if status == 'success' and no_changes:
        cfg = STATUS_CONFIG['skipped']
        title = '⏭️ Dependencies Up to Date'
    elif status == 'success' and rolled_back:
        cfg = STATUS_CONFIG['cancelled']
        title = '↩️ Dependency Update Rolled Back'
    elif status == 'success':
        cfg = STATUS_CONFIG['success']
        title = '📦 Dependencies Updated'
    elif status == 'cancelled':
        cfg = STATUS_CONFIG['cancelled']
        title = f'{cfg["emoji"]} Dependency Update Cancelled'
    else:
        cfg = STATUS_CONFIG['failure']
        title = f'{cfg["emoji"]} Dependency Update Failed'

    short_sha = commit_sha[:7] if commit_sha else 'unknown'
    short_msg = (commit_message[:72] + '...') if len(commit_message) > 72 else commit_message
    utc_ts = _parse_commit_timestamp(commit_timestamp)

    embed = DiscordEmbed(title=title, url=run_url, color=cfg['color'])

    if utc_ts:
        embed.set_timestamp(utc_ts)

    embed.add_embed_field(name='🌿 Branch', value=f'`{branch}`', inline=True)
    embed.add_embed_field(name='👤 Actor', value=actor, inline=True)

    if status == 'success' and no_changes:
        embed.add_embed_field(
            name='ℹ️ Result',
            value=f'No updates found for {updated_files}',
            inline=False
        )
    elif status == 'success' and rolled_back:
        embed.add_embed_field(
            name='🧪 Test Results',
            value=f'❌ Tests failed with the updated packages, so {updated_files} was restored',
            inline=False
        )
    else:
        embed.add_embed_field(
            name='📝 Commit',
            value=f'[`{short_sha}`]({run_url})\n{short_msg}',
            inline=False
        )
        embed.add_embed_field(name='📦 Updated Files', value=updated_files, inline=False)

    embed.set_footer(text='GitHub Actions • twitter-discord-bot-lambda')

    return embed

def _build_plan_embed(
    status: Literal['success', 'failure', 'cancelled'],
    branch: str,
    commit_sha: str,
    commit_message: str,
    commit_timestamp: Optional[str],
    run_url: str,
    actor: str,
    pr_number: str,
    pr_url: str,
    summary: Optional[PlanSummary]
) -> DiscordEmbed:
    """
        Builds a Discord embed for a Terraform plan created on a pull request.

        Args:
            status (Literal['success', 'failure', 'cancelled']): Job status.
            branch                                        (str): PR head branch name.
            commit_sha                                    (str): PR head commit SHA.
            commit_message                                (str): PR title.
            commit_timestamp                    (Optional[str]): PR updated timestamp (ISO 8601).
            run_url                                       (str): GitHub Actions run URL.
            actor                                         (str): GitHub actor.
            pr_number                                     (str): Pull request number.
            pr_url                                        (str): Pull request URL.
            summary                     (Optional[PlanSummary]): Aggregated plan summary, or None if unavailable.

        Returns:
            DiscordEmbed: Configured embed instance.
    """
    if status != 'success' or summary is None:
        cfg = STATUS_CONFIG.get(status, STATUS_CONFIG['failure'])
        title = f'{cfg["emoji"]} Terraform Plan Failed'
        color = cfg['color']
    elif not summary.has_changes:
        title = '📋 Terraform Plan (No Changes)'
        color = PLAN_COLOR_NO_CHANGES
    elif summary.is_destructive:
        title = '⚠️ Terraform Plan (Destroy / Replace Included)'
        color = PLAN_COLOR_DESTRUCTIVE
    else:
        title = '📋 Terraform Plan'
        color = PLAN_COLOR_CHANGES

    short_sha = commit_sha[:7] if commit_sha else 'unknown'
    short_msg = (commit_message[:72] + '...') if len(commit_message) > 72 else commit_message
    utc_ts = _parse_commit_timestamp(commit_timestamp)

    embed = DiscordEmbed(title=title, url=run_url, color=color)

    if utc_ts:
        embed.set_timestamp(utc_ts)

    embed.add_embed_field(name='🔀 Pull Request', value=f'[#{pr_number}]({pr_url}) {short_msg}', inline=False)
    embed.add_embed_field(name='🌿 Branch', value=f'`{branch}`', inline=True)
    embed.add_embed_field(name='👤 Actor', value=actor, inline=True)
    embed.add_embed_field(name='📝 Commit', value=f'`{short_sha}`', inline=True)

    if summary is not None:
        embed.add_embed_field(name='📊 Summary', value=_format_plan_counts(summary=summary), inline=False)

        if summary.has_changes:
            embed.add_embed_field(name='🧱 Resources', value=_format_plan_resources(summary=summary), inline=False)

    embed.set_footer(text='GitHub Actions • traffic-bot-lambda')

    return embed
def notify_test(args: Namespace) -> None:
    """
        Sends a test result notification to Discord.

        Args:
            args (Namespace): Parsed CLI arguments.
    """
    webhook_url = args.webhook_url or os.environ.get('DISCORD_WEBHOOK_URL', '')

    if not webhook_url:
        print('ERROR: DISCORD_WEBHOOK_URL is not set.', file=sys.stderr)
        sys.exit(1)

    embed = _build_test_embed(
        status=args.status,
        branch=args.branch,
        commit_sha=args.commit_sha,
        commit_message=args.commit_message,
        commit_timestamp=args.commit_timestamp,
        run_url=args.run_url,
        actor=args.actor,
        passed=args.passed or None,
        failed=args.failed or None,
        coverage=args.coverage or None,
        duration=args.duration or None
    )

    send_embed(webhook_url=webhook_url, embed=embed)

    logger.info(f'Test notification sent successfully (status={args.status})')

def notify_deploy(args: Namespace) -> None:
    """
        Sends a deployment result notification to Discord.

        Args:
            args (Namespace): Parsed CLI arguments.
    """
    webhook_url = args.webhook_url or os.environ.get('DISCORD_WEBHOOK_URL', '')

    if not webhook_url:
        logger.error('DISCORD_WEBHOOK_URL is not set.')

        sys.exit(1)

    embed = _build_deploy_embed(
        status=args.status,
        branch=args.branch,
        commit_sha=args.commit_sha,
        commit_message=args.commit_message,
        commit_timestamp=args.commit_timestamp,
        run_url=args.run_url,
        actor=args.actor,
        function_name=args.function_name,
        deploy_skipped=args.deploy_skipped,
        code_size_before=args.code_size_before or None,
        code_size_after=args.code_size_after or None
    )

    send_embed(webhook_url=webhook_url, embed=embed)

    logger.info(f'Deploy notification sent successfully (status={args.status}, skipped={args.deploy_skipped})')

def notify_dependencies(args: Namespace) -> None:
    """
        Sends a dependency update result notification to Discord.

        Args:
            args (Namespace): Parsed CLI arguments.
    """
    webhook_url = args.webhook_url or os.environ.get('DISCORD_WEBHOOK_URL', '')

    if not webhook_url:
        logger.error('DISCORD_WEBHOOK_URL is not set.')

        sys.exit(1)

    embed = _build_dependencies_embed(
        status=args.status,
        branch=args.branch,
        commit_sha=args.commit_sha,
        commit_message=args.commit_message,
        commit_timestamp=args.commit_timestamp,
        run_url=args.run_url,
        actor=args.actor,
        updated_files=args.updated_files,
        no_changes=args.no_changes,
        rolled_back=args.rolled_back
    )

    send_embed(webhook_url=webhook_url, embed=embed)

    logger.info(
        f'Dependencies notification sent successfully '
        f'(status={args.status}, no_changes={args.no_changes}, rolled_back={args.rolled_back})'
    )

def notify_plan(args: Namespace) -> None:
    """
        Sends a Terraform plan notification to Discord with the full plan text attached.

        Args:
            args (Namespace): Parsed CLI arguments.
    """
    webhook_url = args.webhook_url or os.environ.get('DISCORD_WEBHOOK_URL', '')

    if not webhook_url:
        logger.error('DISCORD_WEBHOOK_URL is not set.')

        sys.exit(1)

    summary = _load_plan_summary(plan_json_path=Path(args.plan_json)) if args.status == 'success' else None

    embed = _build_plan_embed(
        status=args.status,
        branch=args.branch,
        commit_sha=args.commit_sha,
        commit_message=args.commit_message,
        commit_timestamp=args.commit_timestamp,
        run_url=args.run_url,
        actor=args.actor,
        pr_number=args.pr_number,
        pr_url=args.pr_url,
        summary=summary
    )

    send_embed(
        webhook_url=webhook_url,
        embed=embed,
        attachment_path=Path(args.plan_text),
        attachment_name=f'terraform-plan-pr-{args.pr_number}.txt'
    )

    logger.info(f'Plan notification sent successfully (status={args.status}, pr={args.pr_number})')
def main() -> None:
    """ Entry point for the Discord notification script. """
    def add_common_args(p: ArgumentParser) -> None:
        """
            Adds common arguments shared between subcommands.

            Args:
                p (ArgumentParser): Subparser to add arguments to.
        """
        p.add_argument('--webhook-url', default='')
        p.add_argument('--status', required=True, choices=['success', 'failure', 'cancelled', 'skipped'])
        p.add_argument('--branch', required=True)
        p.add_argument('--commit-sha', required=True, dest='commit_sha')
        p.add_argument('--commit-message', required=True, dest='commit_message')
        p.add_argument('--commit-timestamp', required=True, dest='commit_timestamp')
        p.add_argument('--run-url', required=True, dest='run_url')
        p.add_argument('--actor', required=True)

    parser = ArgumentParser(description='Send CI/CD results to Discord')
    subparsers = parser.add_subparsers(dest='command', required=True)

    test_parser = subparsers.add_parser('test')
    add_common_args(test_parser)
    test_parser.add_argument('--passed', default='')
    test_parser.add_argument('--failed', default='')
    test_parser.add_argument('--coverage', default='')
    test_parser.add_argument('--duration', default='')
    test_parser.set_defaults(func=notify_test)

    deploy_parser = subparsers.add_parser('deploy')
    add_common_args(deploy_parser)
    deploy_parser.add_argument('--function-name', required=True, dest='function_name')
    deploy_parser.add_argument('--deploy-skipped', action='store_true', dest='deploy_skipped')
    deploy_parser.add_argument('--code-size-before', default='', dest='code_size_before')
    deploy_parser.add_argument('--code-size-after', default='', dest='code_size_after')
    deploy_parser.set_defaults(func=notify_deploy)

    dependencies_parser = subparsers.add_parser('dependencies')
    add_common_args(dependencies_parser)
    dependencies_parser.add_argument('--updated-files', default='`uv.lock` / `pyproject.toml`', dest='updated_files')
    dependencies_parser.add_argument('--no-changes', action='store_true', dest='no_changes')
    dependencies_parser.add_argument('--rolled-back', action='store_true', dest='rolled_back')
    dependencies_parser.set_defaults(func=notify_dependencies)

    plan_parser = subparsers.add_parser('plan')
    add_common_args(plan_parser)
    plan_parser.add_argument('--pr-number', required=True, dest='pr_number')
    plan_parser.add_argument('--pr-url', required=True, dest='pr_url')
    plan_parser.add_argument('--plan-json', required=True, dest='plan_json')
    plan_parser.add_argument('--plan-text', required=True, dest='plan_text')
    plan_parser.set_defaults(func=notify_plan)
    args = parser.parse_args()
    args.func(args)

if __name__ == '__main__':
    main()

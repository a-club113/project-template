"""
    Builds the prompt file for the automated PR review workflow.

    Splits a unified diff into per-file blocks and packs whole blocks into the prompt until the byte budget is reached,
    so the diff is never cut in the middle of a line or a multi-byte character.
    Lock files are skipped, and every file left out is listed in the prompt so the model knows the diff is partial.

    Environment variables:
        - DIFF_FILE     : Path to the unified diff (default: pr.diff).
        - PROMPT_FILE   : Path to write the prompt to (default: prompt.txt).
        - MAX_DIFF_BYTES: Byte budget for the diff part of the prompt (default: 100000).
"""
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Optional

DEFAULT_MAX_DIFF_BYTES: Final[int] = 100000

# Files whose diffs are machine generated and only waste the budget
SKIP_FILE_NAMES: Final[frozenset[str]] = frozenset({
    'uv.lock',
    'poetry.lock',
    'Pipfile.lock',
    'package-lock.json',
    'yarn.lock',
    'pnpm-lock.yaml',
})

DIFF_HEADER_PATTERN: Final[re.Pattern[str]] = re.compile(r'^diff --git a/(.+?) b/(.+)$')

TRUNCATED_MARKER: Final[str] = '... (truncated: the rest of this file diff was omitted)\n'


@dataclass(frozen=True)
class FileDiff:
    """
        A diff block for a single file.

        Attributes:
            path (str): Path of the file after the change.
            text (str): Diff text of the block, including the `diff --git` header.
    """
    path: str
    text: str

    @property
    def size(self) -> int:
        """
            Returns the size of the block in UTF-8 bytes.

            Returns:
                int: Byte size of the block.
        """
        return len(self.text.encode('utf-8'))


@dataclass(frozen=True)
class PackResult:
    """
        Result of packing file diffs into the byte budget.

        Attributes:
            included  (list[FileDiff]): Blocks put into the prompt (the last one may be truncated).
            omitted   (list[str])     : Paths left out because the budget ran out.
            skipped   (list[str])     : Paths left out because they are lock files.
            truncated (Optional[str]) : Path of the block that was cut at a line boundary, if any.
    """
    included: list[FileDiff]
    omitted: list[str]
    skipped: list[str]
    truncated: Optional[str]


def split_diff(diff_text: str) -> list[FileDiff]:
    """
        Splits a unified diff into per-file blocks.

        Args:
            diff_text (str): Whole unified diff.

        Returns:
            list[FileDiff]: Blocks in the original order.
    """
    blocks: list[FileDiff] = []
    current_path: Optional[str] = None
    current_lines: list[str] = []

    for line in diff_text.splitlines(keepends=True):
        match = DIFF_HEADER_PATTERN.match(line.rstrip('\n'))
        if match:
            if current_lines:
                blocks.append(FileDiff(path=current_path or '(unknown)', text=''.join(current_lines)))
            current_path = match.group(2)
            current_lines = [line]
        else:
            current_lines.append(line)

    if current_lines:
        blocks.append(FileDiff(path=current_path or '(unknown)', text=''.join(current_lines)))

    return blocks


def truncate_at_line(text: str, max_bytes: int) -> str:
    """
        Cuts text to at most `max_bytes` UTF-8 bytes, only at line boundaries.

        Args:
            text      (str): Text to cut.
            max_bytes (int): Byte budget.

        Returns:
            str: Leading whole lines that fit in the budget (may be empty).
    """
    kept: list[str] = []
    used = 0
    for line in text.splitlines(keepends=True):
        line_size = len(line.encode('utf-8'))
        if used + line_size > max_bytes:
            break
        kept.append(line)
        used += line_size
    return ''.join(kept)


def pack_diffs(blocks: list[FileDiff], max_bytes: int) -> PackResult:
    """
        Packs whole file blocks into the byte budget, in order.

        When the first block that does not fit is reached and nothing has been included yet,
        that block is cut at a line boundary so that at least part of the diff is reviewed.

        Args:
            blocks    (list[FileDiff]): Blocks from `split_diff`.
            max_bytes (int)           : Byte budget for the diff.

        Returns:
            PackResult: Included, omitted and skipped files.
    """
    included: list[FileDiff] = []
    omitted: list[str] = []
    skipped: list[str] = []
    truncated: Optional[str] = None
    used = 0

    for block in blocks:
        if Path(block.path).name in SKIP_FILE_NAMES:
            skipped.append(block.path)
            continue

        if used + block.size > max_bytes:
            remaining = max_bytes - used - len(TRUNCATED_MARKER.encode('utf-8'))
            if not included and not omitted and remaining > 0:
                head = truncate_at_line(block.text, remaining)
                if head:
                    included.append(FileDiff(path=block.path, text=head + TRUNCATED_MARKER))
                    truncated = block.path
                    used = max_bytes
                    continue
            omitted.append(block.path)
            continue

        included.append(block)
        used += block.size

    return PackResult(included=included, omitted=omitted, skipped=skipped, truncated=truncated)


def build_prompt(result: PackResult) -> str:
    """
        Builds the prompt text from the packed diff.

        Args:
            result (PackResult): Result of `pack_diffs`.

        Returns:
            str: Prompt text.
    """
    lines: list[str] = [
        'Review the unified diff below in a single response.',
        '- Do not use tools or try to read other files.',
        '- List ALL findings at once, grouped by file, with line references where possible.',
        '- Never stop after one item, never ask questions, and never offer to continue later.',
        '- End with a short overall summary.',
    ]

    is_partial = bool(result.omitted or result.truncated)
    if is_partial:
        lines.append(
            '- The diff was too large and only part of it is included. '
            'Do not report missing or cut-off content caused by this as an issue in the code.'
        )
        lines.append('- At the end, mention briefly that the files listed below were not reviewed.')
    else:
        lines.append('- The full diff of the reviewed files is included here.')

    if result.truncated:
        lines.append(f'- The diff of `{result.truncated}` was cut at a line boundary; only its beginning is included.')
    if result.omitted:
        lines.append('')
        lines.append('Files not included (over the size limit):')
        lines.extend(f'- {path}' for path in result.omitted)
    if result.skipped:
        lines.append('')
        lines.append('Lock files skipped on purpose (do not review):')
        lines.extend(f'- {path}' for path in result.skipped)

    lines.append('')
    lines.append('```diff')
    body = ''.join(block.text for block in result.included)
    return '\n'.join(lines) + '\n' + body.rstrip('\n') + '\n```\n'


def main() -> None:
    """
        Reads the diff, packs it into the budget and writes the prompt file.
    """
    diff_path = Path(os.environ.get('DIFF_FILE', 'pr.diff'))
    prompt_path = Path(os.environ.get('PROMPT_FILE', 'prompt.txt'))
    max_bytes = int(os.environ.get('MAX_DIFF_BYTES', str(DEFAULT_MAX_DIFF_BYTES)))

    diff_text = diff_path.read_text(encoding='utf-8', errors='replace')
    result = pack_diffs(split_diff(diff_text), max_bytes)
    prompt_path.write_text(build_prompt(result), encoding='utf-8')

    print(f'included={len(result.included)} omitted={len(result.omitted)} skipped={len(result.skipped)} truncated={result.truncated}')


if __name__ == '__main__':
    main()

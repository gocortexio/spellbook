# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: GoCortexIO
"""
demisto-sdk console output, passed through with its known chatter dropped.

demisto-sdk logs everything to stdout through one handler at INFO, and its
upload result tables - SUCCESSFUL UPLOADS, FAILED UPLOADS, SKIPPED UPLOADING
DUE TO MARKETPLACE MISMATCH, NOT UPLOADED DUE TO VERSION MISMATCH - are logged
at INFO too (uploader.py print_summary), as is "Could not connect to the
server". Its --console-log-threshold therefore cannot quieten an upload without
hiding whether it worked: at WARNING a failed upload printed nothing but
spellbook's own "[FAIL] Upload failed". Some of the chatter is not even subject
to it, being logged while the SDK imports, before the threshold is applied.

So the SDK runs at its default threshold and its output is streamed through
here, line by line, and only lines matching SDK_NOISE_PATTERNS are dropped.
Anything else passes untouched and at once, colour included, except a
traceback, which is held until the SDK exits or asks a question
(SDK_PROMPT_PATTERN) and then shown, unless it is a crash the caller explains
in a finding of its own (SDK_EXPLAINED_CRASHES).
Every line, dropped or not, is written to a log file, which the caller names
when the SDK fails; when there is no log, nothing is dropped or held.

validate captures the SDK's output whole instead, parses all of it, and drops
from what it shows the same SDK_NOISE_PATTERNS, and the pull-request summary
of a run that passed (SDK_VALIDATE_PASS_PATTERNS). That covers validate,
validate-all and build; --verbose or SPELLBOOK_VERBOSE shows both.
"""

import contextlib
import re
import subprocess
from pathlib import Path

import click


# The same escapes pack_builder strips before parsing; the SDK forces colour
# on even into a pipe.
ANSI_ESCAPE_PATTERN = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

# Lines that carry nothing an author can act on, as whole-line patterns
# matched with colour escapes removed. An entry is a pair: the line itself,
# and a pattern for the one line straight after it that belongs to the same
# message (None when it is a single line). Nothing here may ever match a
# result table, a finding, a failure or a prompt.
SDK_NOISE_PATTERNS = (
    # uploader.py upload(): the resolved pack path and API host. Spellbook's
    # own "Uploading <pack> to <url>..." has said it already.
    (re.compile(r"Uploading .+ to https?://\S+\.\.\."), None),
    # pack.py dump(): the pack was written to a temporary directory to be
    # zipped. Progress, not a result.
    (re.compile(r"Dumped pack .+\."), None),
    # pack_metadata.py: a prompt-backed script (isllm) is left out of the
    # pack's metadata listing, not of the upload, whose zip holds it. Logged
    # at INFO during the --platform upload such a script needs, it read as
    # the prompt being skipped.
    (re.compile(r"Skipping .+ in metadata creation: item is under Agentix Script and is_llm=True\."), None),
    # The entries below are other lines' fallbacks, for as long as their
    # causes are not fixed at the source. Each is retired with its fix.
    # git_content_config.py: the content repository has no `origin` remote
    # it can parse. Spellbook's temporary repository is given one
    # (TEMP_REPO_ORIGIN_URL); an author's own local-only repository may not
    # be. Logged during import.
    (re.compile(r"Could not get repository properties: .*, using provided configs, or default\."), None),
    # pack_metadata.py: a demisto/content file a pack repository never has.
    # The exception's text, the bare path, is the message's second line.
    (
        re.compile(r"Couldn't find the landing_page file in path .+\. Skipping collecting tags by landing page sections\."),
        re.compile(r"\S*landingPage_sections\.json"),
    ),
)


# The first line of a Python traceback. From it to the end of the SDK's output,
# or to a question it asks, lines are held back, so that a crash spellbook
# explains can be left out of the console; any other is shown once the SDK has
# exited.
SDK_TRACEBACK_START = "Traceback (most recent call last):"

# demisto-sdk upload's only question, uploader.py's "Are you sure you want to
# continue? y/[N]", logged as a line of its own before input() waits. A
# traceback the SDK logs and carries on from looks no different from a crash
# until it exits, so the question arriving while lines are held shows them and
# itself at once, rather than sitting unseen while the SDK waits. 1.39.15 asks
# it only of a .zip, which upload never passes; this keeps the question
# answerable, as run_sdk_streamed promises, if a later version asks it of a
# pack directory. Matched with colour removed and trailing space stripped.
SDK_PROMPT_PATTERN = re.compile(r".+ y/\[N\]")

# upload/tools.py parse_error_response json-decodes the body of every Bad
# Request or Forbidden answer to an upload, and dies on one that is not JSON,
# such as a firewall's or proxy's HTML page: three chained tracebacks, about 95
# lines, with the page's own words buried in an exception's repr. Matched on
# the SDK's output with colour removed and trailing space stripped, so only a
# run that ended in that crash matches. tenant.describe_page_refusal names it.
SDK_PAGE_REFUSAL_CRASH = re.compile(
    r"in parse_error_response\n(?:[^\n]*\n)*[^\n]*JSONDecodeError: input: [^\n]*\Z"
)

# Crashes the caller explains in a finding of its own, so their traceback is
# kept out of the console and left in the log. Each must be one the caller
# always names when it matches.
SDK_EXPLAINED_CRASHES = (SDK_PAGE_REFUSAL_CRASH,)


def explained_crash(output: str) -> bool:
    """Return True when output ends in a crash SDK_EXPLAINED_CRASHES names."""
    plain = ANSI_ESCAPE_PATTERN.sub("", output).rstrip()
    return any(pattern.search(plain) for pattern in SDK_EXPLAINED_CRASHES)


# demisto-sdk validate's closing summary, written for a demisto/content pull
# request (validation_results.py summarize_validation_results), as it prints
# it when every validation passed: no codes, an AG100 note about a GitHub
# Action and a "can be force merged" banner, none of which a pack repository
# has. validate leaves these out of what it shows when the SDK passed, and
# only then. On a failure the summary names the failing codes and is shown
# whole; its "must be handled" banner is never matched, its hash rules being
# at least 102 long against these two's 77 and 76. "The following errors were
# reported as warnings: ..." names codes, so it is not here either.
SDK_VALIDATE_PASS_PATTERNS = (
    (re.compile(r"Validate summary"), None),
    (re.compile(r"The following errors were thrown as a part of this pr: \."), None),
    (
        re.compile(
            r"If the AG100 validation in the pre-commit GitHub Action fails, "
            r"the pull request cannot be force-merged\."
        ),
        # The message ends in a newline of its own, so a blank line follows.
        re.compile(r""),
    ),
    (re.compile(r"#{77}"), None),
    (re.compile(r"Please note that the PR can be force merged from the validation perspective\."), None),
    (re.compile(r"#{76}"), re.compile(r"")),
)


# The two lines demisto-sdk's BA102 message carries after its finding line:
# the content types validate supports, and advice to run `demisto-sdk
# format`, which is not a spellbook command and cannot repair a file that
# does not parse. validate names the item and its parse error itself
# (pack_builder.describe_unparsed_items); --verbose shows them.
SDK_VALIDATE_HINT_PATTERNS = (
    (re.compile(r"The validate command supports: .*"), None),
    (re.compile(r"To fix this issue, please try to run `demisto-sdk format` on the file\."), None),
)


class SdkNoiseFilter:
    """Decide, one line at a time, whether a line of SDK output is shown."""

    def __init__(self, patterns=SDK_NOISE_PATTERNS):
        self._patterns = patterns
        self._continuation = None

    def keep(self, line: str) -> bool:
        """Return False for a line matching SDK_NOISE_PATTERNS, else True."""
        plain = ANSI_ESCAPE_PATTERN.sub("", line).rstrip("\r\n")
        continuation, self._continuation = self._continuation, None
        if continuation is not None and continuation.fullmatch(plain):
            return False
        for pattern, follower in self._patterns:
            if pattern.fullmatch(plain):
                self._continuation = follower
                return False
        return True


def drop_noise(output: str, patterns) -> str:
    """Return captured SDK output without the lines patterns match.

    For output already captured whole, as validate captures it; what is
    parsed for findings is the unfiltered output, never this.
    """
    line_filter = SdkNoiseFilter(patterns)
    # Split on newlines only, as the stream is read: str.splitlines also
    # breaks on form feeds and Unicode separators a line can carry.
    lines = re.findall(r"[^\n]*\n|[^\n]+$", output)
    return "".join(line for line in lines if line_filter.keep(line))


def run_sdk_streamed(cmd, env, cwd, log_path: Path | None, verbose: bool = False) -> int:
    """Run demisto-sdk, showing its output as it arrives with noise dropped.

    stderr is merged into stdout so the two keep their order, as they had on a
    terminal. stdin is inherited, so a prompt the SDK asks is still answerable:
    it ends its prompt line with a newline, so the line reaches the screen
    before the SDK waits, and a held traceback is shown with it.

    Args:
        cmd: The demisto-sdk command line.
        env: The environment to run it in.
        cwd: The directory to run it from.
        log_path: Where to write every line, dropped or not, replacing what
            was there. None when no log can be written, and then nothing is
            dropped or held either: a hidden line must stay somewhere. The
            same holds when the file cannot be opened.
        verbose: Show every line, dropping and holding nothing.

    Returns:
        The SDK's exit code.

    Raises:
        FileNotFoundError: demisto-sdk is not on PATH.
    """
    env = dict(env, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    line_filter = SdkNoiseFilter()
    with contextlib.ExitStack() as stack:
        log = None
        if log_path is not None:
            # Opened before the SDK starts, and an OSError here kept apart
            # from the FileNotFoundError that means demisto-sdk is missing.
            try:
                log = stack.enter_context(open(log_path, "w", encoding="utf-8"))
            except OSError:
                log = None
        show_all = verbose or log is None
        held = []
        process = stack.enter_context(subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            cwd=cwd,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        ))
        for line in process.stdout:
            if log is not None:
                log.write(line)
                log.flush()
            plain = ANSI_ESCAPE_PATTERN.sub("", line).rstrip("\r\n")
            if not show_all and (held or plain == SDK_TRACEBACK_START):
                held.append(line)
                if SDK_PROMPT_PATTERN.fullmatch(plain.rstrip()):
                    for held_line in held:
                        if line_filter.keep(held_line):
                            click.echo(held_line, nl=False, color=True)
                    held = []
            elif show_all or line_filter.keep(line):
                # color=True: click strips escapes into a pipe, and `docker run`
                # without -t is a pipe. The SDK's colour reached it before.
                click.echo(line, nl=False, color=True)
        returncode = process.wait()
        if held and not explained_crash("".join(held)):
            for line in held:
                if line_filter.keep(line):
                    click.echo(line, nl=False, color=True)
        return returncode


def display_path(path: Path) -> str:
    """Return path relative to the working directory when it is inside it."""
    try:
        return str(path.resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        return str(path)

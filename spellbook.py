#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: GoCortexIO
"""
GoCortex Spellbook CLI

Command-line interface for building, validating, and packaging
Cortex Platform content packs.
"""

import hashlib
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import click

from spellbook import HOUSE_FROM_VERSION, PROMPT_FROM_VERSION, __version__, build_version
from spellbook.pack_builder import (
    EXCLUDED_PACKS,
    PackBuilder,
    TEMP_REPO_ORIGIN_URL,
    UnreadablePackMetadata,
    gitdir_unreachable_issue,
    remove_temporary_git_dir,
    sdk_environment,
)
from spellbook.pack_template import PackAlreadyExists, PackTemplate
from spellbook.version_manager import VersionManager
from spellbook.instance import InstanceManager
from spellbook.xsiam_validator import (
    XSIAMValidator,
    check_modeling_rule_activation,
    check_modeling_schemas,
    render_issue,
)
from spellbook.tenant import (
    INSTALLED_READ_KINDS,
    NETWORK_PATH_RULES,
    check_credentials,
    classify_upload_failure,
    describe_upload_failure,
    failed_upload_errors,
    installed_pack_version,
    probe_tenant,
)
from spellbook.upload_checks import (
    _pack_marketplaces,
    check_marketplace_drops,
    check_pack_files,
)
from spellbook.content_importer import CorrelationImporter
from spellbook.modeling_importer import DEFAULT_FROM_VERSION, ModelingRuleImporter
from spellbook.parsing_importer import ParsingRuleImporter
from spellbook.prompt_importer import (
    DEFAULT_INPUT_DESCRIPTION,
    DEFAULT_INPUT_NAME,
    DEFAULT_INPUT_REQUIRED,
    DEFAULT_OUTPUT_DESCRIPTION,
    DEFAULT_OUTPUT_LEAF,
    MODEL_TIERS,
    PromptScriptImporter,
)
from spellbook.python_lint import run_ruff_format
from spellbook.sdk_console import display_path, run_sdk_streamed
from spellbook.template_renderer import (
    TemplateRenderer,
    list_templates,
)


TASK_UUID_PATTERN = re.compile(r"^TASK_UUID_\d+$")


PINNED_SDK_VERSION = "1.39.15"

# demisto-sdk declares this upload flag with an underscore, not a hyphen
# (see demisto_sdk/commands/upload/upload_setup.py). Passing the hyphenated
# form is rejected as an unknown option.
SDK_UPLOAD_SKIP_VALIDATION_FLAG = "--skip_validation"


def get_version_info():
    """Get version information for spellbook, demisto-sdk, and Python."""
    try:
        from importlib.metadata import version
        sdk_version = version("demisto-sdk")
    except Exception:
        sdk_version = "unknown"

    python_version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"

    if sdk_version == PINNED_SDK_VERSION:
        sdk_note = "(PINNED)"
    else:
        sdk_note = f"(expected {PINNED_SDK_VERSION})"

    return {
        "spellbook": __version__,
        "demisto_sdk": sdk_version,
        "demisto_sdk_note": sdk_note,
        "python": python_version
    }


def check_environment(config_path: str, require_packs: bool = True) -> bool:
    """Check that required files and directories exist.
    
    Returns True if all checks pass, otherwise prints error and exits.
    """
    config_file = Path(config_path)
    
    if not config_file.exists():
        click.echo("")
        click.echo(f"[ERROR] Configuration file not found: {config_path}")
        click.echo("")
        click.echo("  This file is required to run Spellbook commands.")
        click.echo("")
        if config_path == "spellbook.yaml":
            click.echo("  When using Docker, ensure you mount the content directory:")
            click.echo("")
            click.echo("    docker run --rm -v $(pwd):/content \\")
            click.echo("      ghcr.io/gocortexio/spellbook <command>")
            click.echo("")
            click.echo("  Run this command from your content instance directory")
            click.echo("  (the folder containing spellbook.yaml and Packs/).")
        else:
            click.echo(f"  Check that the path '{config_path}' is correct.")
        click.echo("")
        sys.exit(1)
    
    if require_packs:
        builder = PackBuilder(config_path)
        if not builder.check_packs_dir_exists():
            click.echo("")
            click.echo(f"[ERROR] Packs directory not found: {builder.packs_dir}")
            click.echo("")
            click.echo("  The Packs/ directory is required for this command.")
            click.echo("")
            click.echo("  When using Docker, ensure you mount the content directory:")
            click.echo("")
            click.echo("    docker run --rm -v $(pwd):/content \\")
            click.echo("      ghcr.io/gocortexio/spellbook <command>")
            click.echo("")
            click.echo("  Run this command from your content instance directory.")
            click.echo("")
            sys.exit(1)
    
    return True


def discover_sample_packs(builder: PackBuilder) -> list[str]:
    """Return built-in sample packs present in the instance.

    Sample packs (currently SamplePack) are excluded from discovery, so
    bulk operations skip them. They can still be built directly by name.
    """
    return [
        p for p in EXCLUDED_PACKS
        if (builder.packs_dir / p / "pack_metadata.json").exists()
    ]


def fail_no_packs(builder: PackBuilder) -> None:
    """Report an instance with no discoverable packs and exit non-zero.

    Bulk commands must not succeed silently when nothing was found: in
    CI a missing volume mount would otherwise produce a green pipeline
    and an empty release.
    """
    click.echo("")
    click.echo(f"[ERROR] No packs found in {builder.packs_dir}")
    click.echo("")
    sample_packs = discover_sample_packs(builder)
    if sample_packs:
        click.echo(f"  Sample pack(s) present but excluded from bulk operations: {', '.join(sample_packs)}")
        click.echo("  Sample packs can be built directly by name. To create your own pack:")
        click.echo("")
        click.echo("    docker run --rm -v $(pwd):/content \\")
        click.echo("      ghcr.io/gocortexio/spellbook create MyPack")
    else:
        click.echo("  When using Docker, ensure you mount the content directory:")
        click.echo("")
        click.echo("    docker run --rm -v $(pwd):/content \\")
        click.echo("      ghcr.io/gocortexio/spellbook <command>")
        click.echo("")
        click.echo("  Run this command from your content instance directory.")
    click.echo("")
    sys.exit(1)


def report_tenant_readiness(
    insecure: bool, label: str = "ERROR", unreachable_label: str | None = None
) -> str:
    """Check the upload credentials' shape, then reach the tenant as the SDK will.

    demisto-sdk's upload reports every connection failure - a rejected or
    swapped key included - as "Could not connect to the server", having logged
    the real cause only at DEBUG. This makes the same first call itself and
    prints the actual cause as a finding. The shape check runs first, and a
    failure there skips the call, since the tenant would only reject it.

    Args:
        insecure: Skip certificate verification, as upload --insecure does.
        label: The tag findings are printed under.
        unreachable_label: The tag for a finding about the route to the
            tenant rather than its settings; label when None.

    Returns:
        "ok", "failed" for wrong settings, or "unreachable" for no route.
    """
    credential_issues = check_credentials()
    for issue in credential_issues:
        for line in render_issue(issue, label):
            click.echo(line)
    if credential_issues:
        return "failed"

    version, issue = probe_tenant(insecure)
    if issue is not None:
        unreachable = issue.rule_name in NETWORK_PATH_RULES
        tag = unreachable_label if unreachable and unreachable_label else label
        for line in render_issue(issue, tag):
            click.echo(line)
        return "unreachable" if unreachable else "failed"
    if version is not None:
        click.echo(f"[OK] Tenant: reachable, credentials accepted (server {version})")
    return "ok"


def validate_command(pack_name: str, config: str = "spellbook.yaml") -> str:
    """Name the validate command for a pack, as a hint a user can follow.

    `spellbook validate <pack>` reads right both ways: in Docker it is the
    image, ghcr.io/gocortexio/spellbook, followed by `validate <pack>`, and
    from source it is `python spellbook.py validate <pack>`. Naming the
    source form told a Docker user to run a file they do not have. A
    configuration other than the default is named, since a source checkout
    run from outside the content directory needs it.
    """
    command = f"spellbook validate {pack_name}"
    if config != "spellbook.yaml":
        command += f" -c {config}"
    return command


def run_xsiam_validation(
    packs_dir: Path, pack_name: str, summarise_warnings: bool = False,
    config: str = "spellbook.yaml",
) -> None:
    """Run non-blocking XSIAM validation on a pack and display results.

    Output uses grepable format. Does not block the calling operation.

    With summarise_warnings, errors still print in full but the warnings
    collapse to one [WARN] line that counts them, names their rules and says
    which command prints them in full. upload uses it: validate and build
    have printed the same warnings before a pack is uploaded, and repeating
    the block there buried the upload's own result. The line says that
    detail was left out and where to find it, so nothing is dropped silently.

    Args:
        packs_dir: The Packs directory.
        pack_name: The pack to validate.
        summarise_warnings: Print warnings as one counted line, not in full.
        config: The configuration the command was given, for that line.
    """
    xsiam_validator = XSIAMValidator(packs_dir)
    issues = xsiam_validator.validate_pack(pack_name)
    warnings = [i for i in issues if i.severity == "warning"]
    shown = [i for i in issues if i.severity != "warning"] if summarise_warnings else issues
    if shown:
        click.echo("")
        click.echo(xsiam_validator.format_issues(shown))
        click.echo("")
    if summarise_warnings and warnings:
        rules = ", ".join(sorted({i.rule_name for i in warnings}))
        noun = "warning" if len(warnings) == 1 else "warnings"
        click.echo(
            f"[WARN] {pack_name}: {len(warnings)} validation {noun} ({rules}); "
            f"run: {validate_command(pack_name, config)} for details"
        )


def pack_current_version(pack_path: Path) -> str | None:
    """Return the pack's currentVersion, or None when it cannot be read."""
    try:
        metadata = json.loads(
            (pack_path / "pack_metadata.json").read_text(encoding="utf-8-sig") or "{}"
        )
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    version = metadata.get("currentVersion") if isinstance(metadata, dict) else None
    return str(version) if version else None


def explain_upload_failure(
    pack_path: Path, console_log: Path | None, insecure: bool
) -> None:
    """Name the cause of a failed upload when it is one that invites a retry.

    A gateway answering for the tenant, or a dropped connection, can end an
    upload while the tenant is still installing it, and a second upload then
    meets the tenant's cluster lock. Both read as plain failure, which invites
    the immediate re-upload that helps neither. The tenant can also refuse an
    upload when its dry run of the install fails, with a bare error code, and
    the same content has been seen to install on a later attempt. The pack's
    row of the SDK's FAILED UPLOADS table, read back from the console log,
    says which it was.

    Prints a finding that says what to do. After an interruption or the lock
    it also reads once, for information, which version the tenant lists: the
    outcome of an interrupted upload is unknown, and the lock was held by an
    earlier one that may have installed this version. After a failed dry run
    it does not: the tenant answered, and installed nothing from this upload,
    so a listed version would be an earlier install's, and the read cannot
    show the one thing the advice asks to confirm, that no install is in
    progress. Prints nothing for any other failure, or when there is no log
    to read. It never changes the outcome: the caller still reports the
    failure and exits with the SDK's code.

    Args:
        pack_path: The pack directory; its name is the table row's NAME.
        console_log: The upload's console log, or None when none was kept.
        insecure: Skip certificate verification, as upload --insecure does.
    """
    if console_log is None:
        return
    try:
        output = console_log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    pack_name = pack_path.name
    error = failed_upload_errors(output).get(pack_name)
    kind = classify_upload_failure(error) if error is not None else None
    if kind is None:
        return

    version = pack_current_version(pack_path)
    click.echo("")
    for line in render_issue(describe_upload_failure(kind, error, pack_name, version), "ERROR"):
        click.echo(line)
    if kind not in INSTALLED_READ_KINDS:
        return
    installed, problem = installed_pack_version(pack_name, insecure)
    if installed:
        click.echo(
            f"[INFO] {pack_name}: the tenant lists version {installed} as installed"
            f"{f' (this pack is {version})' if version else ''}; that cannot show "
            f"whether an install is still running"
        )
    elif problem:
        click.echo(f"[INFO] {pack_name}: could not read the tenant's installed packs: {problem}")
    else:
        click.echo(f"[INFO] {pack_name}: the tenant does not list the pack as installed")


def validate_version_format(version: str) -> bool:
    """Check if version matches X.Y.Z format."""
    import re
    pattern = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
    return pattern.match(version) is not None


def normalise_version(version: str) -> str:
    """Strip 'v' prefix if present and return clean version string."""
    if version.startswith("v") or version.startswith("V"):
        return version[1:]
    return version


# Windows consoles do not send EOF on Ctrl+D; cmd and PowerShell use Ctrl+Z
# followed by Enter. Naming only Ctrl+D left Windows and WSL users with no way
# to end an interactive paste.
STDIN_EOF_HINT = "Ctrl+D, or Ctrl+Z then Enter on Windows"

# A terminal in canonical mode - which `docker run -it` gives the container,
# whatever the host - keeps one line in a 4096-byte buffer: it passes the first
# 4095 bytes of a longer pasted line, then the line break, and drops the rest
# without a sign. A native run on macOS cuts at 1023 bytes instead, which a
# container cannot see, so the warning is set at the Linux limit only.
TERMINAL_LINE_LIMIT = 4095


def read_stdin_or_exit(kind: str, example: str, paste: bool = True,
                       strict_utf8: bool = False) -> str:
    """Read piped or pasted content from stdin, or exit explaining why not.

    An empty read has two very different causes and they need different advice.
    A container started without `-i` gets /dev/null on stdin, so the read
    returns immediately and the command appears to complete before the user can
    paste anything - reported from WSL and Windows, where the symptom reads as
    the prompt being skipped. The old message assumed the other cause and
    suggested a pipe, which does not help someone running interactively.

    stdin not being a TTY is what separates them: an interactive terminal is
    one, and a `-i`-less container's /dev/null is not. A genuine pipe is not a
    TTY either, so an empty pipe lands in the same branch - which is why that
    message names both causes rather than asserting the -i one. Claiming a
    missing flag to someone who passed it is the same class of confidently
    wrong message this replaced.

    A paste has a limit a pipe does not: the terminal passes at most
    TERMINAL_LINE_LIMIT bytes of one line. A pasted line that long may have
    been cut before it was read, so it is named with a [WARN] and the pipe.

    Args:
        kind: What the caller expects, e.g. "XIF" or "JSON".
        example: A complete piped invocation to show.
        paste: Whether the command takes a paste at a terminal. summon prompt
            does not, so its messages name no paste route.
        strict_utf8: Decode the bytes as UTF-8 and refuse anything else, as a
            file is read. Without it the image's locale decodes stdin with
            surrogateescape, and a byte that is not UTF-8 arrives as a lone
            surrogate, to be misreported later as a control character.

    Returns:
        The content read from stdin.
    """
    if paste:
        click.echo(f"Reading from stdin (paste {kind}, then {STDIN_EOF_HINT} to finish)")
    else:
        click.echo(f"Reading the {kind} from stdin")
    click.echo("")

    try:
        content = _read_stdin(strict_utf8)
    except KeyboardInterrupt:
        click.echo("")
        click.echo("[INFO] Cancelled")
        sys.exit(0)
    except UnicodeDecodeError as e:
        click.echo(f"[ERROR] stdin is not UTF-8 text ({e.reason} at byte {e.start})")
        click.echo("")
        click.echo(f"  Save the {kind} as UTF-8 and pipe it in again:")
        click.echo(f"    {example}")
        click.echo("")
        sys.exit(1)

    if content.strip():
        if sys.stdin.isatty():
            _warn_about_cut_lines(content, kind, example)
        return content

    click.echo("[ERROR] No input received")
    click.echo("")
    if not sys.stdin.isatty():
        click.echo("  stdin is not a terminal and delivered nothing. Either the")
        click.echo("  container was started without -i, so it read end-of-file")
        click.echo("  immediately, or the input that was piped in is empty.")
        click.echo("")
        click.echo("  To pipe a file in, add -i:")
        click.echo(f"    {example}")
        if paste:
            click.echo("")
            click.echo("  To paste interactively, add -it and run without a pipe:")
            click.echo("    docker run -it --rm -v \"$PWD\":/content \\")
            click.echo("      ghcr.io/gocortexio/spellbook <command>")
    else:
        click.echo(f"  Paste the {kind} and press {STDIN_EOF_HINT}, or pipe it in:")
        click.echo(f"    {example}")
    click.echo("")
    sys.exit(1)


def _read_stdin(strict_utf8: bool) -> str:
    """Read all of stdin, as text or as strictly decoded UTF-8 bytes."""
    if not strict_utf8:
        return sys.stdin.read()
    buffer = getattr(sys.stdin, "buffer", None)
    if buffer is not None:
        return buffer.read().decode("utf-8")
    # A text-only stream: recover the bytes surrogateescape stood in for.
    return sys.stdin.read().encode("utf-8", "surrogateescape").decode("utf-8")


def _utf8_size(line: str) -> int:
    """The line's length in bytes as the terminal counted it."""
    try:
        return len(line.encode("utf-8", "surrogateescape"))
    except UnicodeEncodeError:
        return len(line.encode("utf-8", "surrogatepass"))


def _warn_about_cut_lines(content: str, kind: str, example: str) -> None:
    """Name the pasted lines long enough that the terminal may have cut them."""
    long_lines = [
        number for number, line in enumerate(content.split("\n"), start=1)
        if _utf8_size(line) >= TERMINAL_LINE_LIMIT
    ]
    if not long_lines:
        return
    which = (
        f"Line {long_lines[0]}" if len(long_lines) == 1
        else f"Lines {', '.join(str(n) for n in long_lines)}"
    )
    click.echo(
        f"[WARN] {which} of the pasted {kind} reached {TERMINAL_LINE_LIMIT} bytes, "
        "the most a terminal passes of one line: anything past that was dropped "
        "before spellbook read it"
    )
    click.echo("  A pipe has no such limit:")
    click.echo(f"    {example}")
    click.echo("")


def abort_on_unreadable_metadata(error: Exception) -> None:
    """Turn an unreadable pack_metadata.json into a refusal, not a traceback.

    Every command that reaches this was about to WRITE. Refusing is the whole
    point: the previous behaviour substituted a synthetic stub and overwrote the
    real file with it.
    """
    click.echo("")
    click.echo(f"[ERROR] {error}")
    click.echo("")
    click.echo("  Refusing to continue: a command that cannot read this file")
    click.echo("  cannot safely write it, and writing would replace the pack's")
    click.echo("  metadata with a near-empty stub.")
    click.echo("")
    click.echo("  Fix the JSON, then run the command again.")
    click.echo("")
    sys.exit(1)


def check_git_repository(command_name: str = "bump-version") -> bool:
    """
    Check if the current directory is within a Git repository.
    
    Args:
        command_name: Name of command for error messages.
    
    Returns:
        True if in a Git repository, exits with error otherwise.
    """
    try:
        git_check = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            capture_output=True,
            text=True
        )
        if git_check.returncode != 0:
            stderr = (git_check.stderr or "").strip()

            # git refuses a repository it does not own, and says so on stderr
            # while returning the same non-zero code as "there is no repository
            # here". Reporting both as "not initialised" sent a user with a
            # healthy repo the advice below, and running `git init` inside an
            # existing repository is destructive. Relay what git actually said.
            if "dubious ownership" in stderr or "safe.directory" in stderr:
                click.echo("")
                click.echo("[ERROR] Git refused to read the repository")
                click.echo("")
                for line in stderr.splitlines():
                    click.echo(f"  {line}")
                click.echo("")
                click.echo("  The repository exists; git will not act on it because it is")
                click.echo("  owned by a different user than the one running this command.")
                click.echo("  Do NOT run 'git init' - the repository is already initialised.")
                click.echo("")
                click.echo("  In a container, this usually means a mounted gitconfig replaced")
                click.echo("  the image's own. Add the setting back for this run:")
                click.echo("")
                click.echo("    -e GIT_CONFIG_COUNT=1 \\")
                click.echo("    -e GIT_CONFIG_KEY_0=safe.directory \\")
                click.echo("    -e GIT_CONFIG_VALUE_0=<the path you mounted at>")
                click.echo("")
                sys.exit(1)

            # A worktree or submodule whose git directory is not where its
            # .git file says - outside the container's mounts, typically.
            # The repository exists, so the advice below is wrong for it, and
            # `git init` fails on the .git file anyway. git stops at the first
            # .git it meets walking up, so that is the one to read.
            cwd = Path.cwd()
            holder = next(
                (d for d in (cwd, *cwd.parents) if (d / ".git").exists()), None
            )
            gitdir_issue = None if holder is None else gitdir_unreachable_issue(
                holder, display_path(holder / ".git"),
                consequence=(
                    "the --tag flag commits and tags, which git cannot do in a "
                    "repository it cannot read; no files were changed"
                ),
                writable=True,
            )
            if gitdir_issue is not None:
                click.echo("")
                for line in render_issue(gitdir_issue, "ERROR"):
                    click.echo(line)
                click.echo("")
                sys.exit(1)

            click.echo("")
            click.echo("[ERROR] Git repository not initialised")
            click.echo("")
            click.echo("  The --tag flag requires a Git repository to create commits and tags.")
            if stderr:
                click.echo("")
                click.echo(f"  git said: {stderr.splitlines()[0]}")
            click.echo("")
            click.echo("  To initialise Git in your content directory:")
            click.echo("")
            click.echo("    git init")
            click.echo("    git add .")
            click.echo("    git commit -m \"Initial commit\"")
            click.echo("")
            sys.exit(1)
        return True
    except FileNotFoundError:
        click.echo("[ERROR] Git not found")
        click.echo("")
        click.echo("  The --tag flag requires Git to be installed.")
        click.echo("")
        sys.exit(1)


def resolve_pack_argument(pack_argument: str, packs_dir: Path) -> Path:
    """Resolve an upload argument that may be a pack name or a pack path.

    Every other command takes a pack name, so upload accepts one too. The
    literal path is resolved first, leaving an explicit Packs/MyPack behaving
    exactly as it always has; only a bare name with no separator falls back to
    the configured packs directory.

    Args:
        pack_argument: The PACK argument as typed.
        packs_dir: The configured packs directory.

    Returns:
        The resolved path. May not exist; the caller reports that.
    """
    literal = Path(pack_argument).resolve()
    if literal.exists():
        return literal

    if Path(pack_argument).parent == Path("."):
        by_name = (packs_dir / pack_argument).resolve()
        if by_name.is_dir():
            return by_name

    return literal


def check_git_identity(command_name: str = "bump-version", pack_name: str = "MyPack") -> bool:
    """
    Check that git user.name and user.email are set, exiting if they are not.

    This runs as a precondition, before any version files are written. The
    check used to sit inside create_pack_tag, which runs last, so a missing
    identity aborted the command with the version already bumped, the release
    notes written and the README updated. Re-running then bumped a second
    time from the version the failed run had left behind, producing a release
    note and a history entry for a version that was never tagged.

    Args:
        command_name: Name of command for error messages.
        pack_name: Pack name to show in the remediation example.

    Returns:
        True if the identity is configured, exits with error otherwise.
    """
    try:
        git_user_name = subprocess.run(
            ["git", "config", "--get", "user.name"],
            capture_output=True, text=True
        )
        git_user_email = subprocess.run(
            ["git", "config", "--get", "user.email"],
            capture_output=True, text=True
        )
    except FileNotFoundError:
        click.echo("[ERROR] Git not found")
        click.echo("")
        click.echo("  The --tag flag requires Git to be installed.")
        click.echo("")
        sys.exit(1)

    if git_user_name.stdout.strip() and git_user_email.stdout.strip():
        return True

    click.echo("")
    click.echo("[ERROR] Git identity not configured")
    click.echo("")
    click.echo("  The --tag flag requires git user.name and user.email to be set.")
    click.echo("")
    click.echo("  Configuration           Status")
    click.echo("  ---------------------   ------")
    name_status = "[OK] set" if git_user_name.stdout.strip() else "[MISSING]"
    email_status = "[OK] set" if git_user_email.stdout.strip() else "[MISSING]"
    click.echo(f"  user.name               {name_status}")
    click.echo(f"  user.email              {email_status}")
    click.echo("")
    click.echo("  No files were changed.")
    click.echo("")
    click.echo("When using Docker, mount your git config:")
    click.echo("")
    click.echo("  docker run --rm \\")
    click.echo("    -v $(pwd):/content \\")
    click.echo("    -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \\")
    click.echo(f"    ghcr.io/gocortexio/spellbook {command_name} {pack_name} --tag")
    click.echo("")
    sys.exit(1)


def create_release_notes(pack_name: str, version: str, pack_path: Path, message: str | None = None, tag: bool = False) -> Path:
    """
    Create a release notes file for a pack version.

    When --tag and --message are both provided, the release notes file
    contains the commit message as a pack-wide entry under
    `## <pack display name>`, the form demisto-sdk's update-release-notes
    writes. It used to go under `#### <PackFolder>`, which is not a content
    type, so demisto/content's CI rejects it (RN113) once the pack is merged.
    Otherwise, the file contains the full placeholder scaffold for manual
    editing.

    Args:
        pack_name: Name of the pack.
        version: Version string (without 'v' prefix).
        pack_path: Path to the pack directory.
        message: Optional commit message to use as release notes content.
        tag: Whether --tag was specified.

    Returns:
        Path to the release notes file.
    """
    release_notes_dir = pack_path / "ReleaseNotes"
    release_notes_dir.mkdir(exist_ok=True)

    version_filename = version.replace(".", "_") + ".md"
    release_notes_path = release_notes_dir / version_filename

    if not release_notes_path.exists():
        display_name = pack_name
        try:
            metadata = json.loads((pack_path / "pack_metadata.json").read_text(encoding="utf-8"))
            if isinstance(metadata, dict) and isinstance(metadata.get("name"), str) and metadata["name"].strip():
                display_name = metadata["name"].strip()
        except (OSError, UnicodeDecodeError, ValueError):
            pass
        if message and tag:
            release_content = f"## {display_name}\n\n- {message}\n"
            with open(release_notes_path, "w", encoding="utf-8") as f:
                f.write(release_content)
            click.echo(f"[OK] Created release notes: ReleaseNotes/{version_filename}")
            click.echo("[INFO] Release notes populated from commit message")
        else:
            # A pack-wide placeholder. The scaffold used to name a parsing
            # rule, a modelling rule and a correlation rule by invented names,
            # whether or not the pack had them, and the store rejects an item
            # header that matches no item (RN114).
            release_content = f"## {display_name}\n\n- (Describe the changes in this version.)\n"
            with open(release_notes_path, "w", encoding="utf-8") as f:
                f.write(release_content)
            click.echo(f"[OK] Created release notes: ReleaseNotes/{version_filename}")
            click.echo("")
            click.echo("[INFO] Remember to update the release notes with your changes:")
            click.echo(f"       {release_notes_path}")
            click.echo("       For changes to particular items, list them under a content")
            click.echo("       type instead: `#### Correlation Rules` then `##### <rule name>`.")

    return release_notes_path


def update_version_history(pack_name: str, pack_path: Path, version: str, commit_message: str) -> None:
    """
    Insert a single new version entry into the version history in a pack README.md.

    Adds the entry at the top of the existing history (newest first), preserving
    all previous entries. Only called when --tag is used, so a commit message is
    always available (user-supplied via -m or the default "PackName vX.Y.Z").

    Every skip is reported at [WARN]. A release that silently stops recording
    its own history is a degraded outcome, not routine progress, and the tier
    matters: [INFO] reads as noise and is the first thing a caller filters out.
    Two packs lost four and five releases of history each to exactly that.

    Args:
        pack_name: Name of the pack (for console output).
        pack_path: Path to the pack directory.
        version: Version string for the new entry (e.g. "1.2.3").
        commit_message: The commit message to use as the version history entry.
    """
    readme_path = pack_path / "README.md"
    if not readme_path.exists():
        click.echo(f"[WARN] {pack_name}: README.md not found, version history not updated")
        return

    readme_content = readme_path.read_text(encoding="utf-8")

    start_marker = "<!-- spellbook:version-history:start -->"
    end_marker = "<!-- spellbook:version-history:end -->"

    if start_marker not in readme_content or end_marker not in readme_content:
        click.echo(
            f"[WARN] {pack_name}: no spellbook:version-history marker in "
            f"README.md, version history not updated"
        )
        return

    start_idx = readme_content.index(start_marker) + len(start_marker)
    end_idx = readme_content.index(end_marker)

    if start_idx > end_idx:
        click.echo(f"[WARN] {pack_name}: version history markers are in the wrong order in README.md, skipping update")
        return

    new_entry = f"### {version}\n\n- {commit_message}\n\n"

    existing_history = readme_content[start_idx:end_idx]

    new_content = (
        readme_content[:start_idx]
        + "\n"
        + new_entry
        + existing_history.lstrip("\n")
        + readme_content[end_idx:]
    )

    readme_path.write_text(new_content, encoding="utf-8")
    click.echo(f"[OK] Updated version history in {pack_name}/README.md")


def create_pack_tag(pack_name: str, version: str, pack_path: Path, command_name: str = "bump-version", message: str | None = None) -> bool:
    """
    Stage all files in pack directory, commit, and create a Git tag.
    
    Args:
        pack_name: Name of the pack.
        version: Version string (without 'v' prefix).
        pack_path: Path to the pack directory.
        command_name: Name of command for error messages.
        message: Optional custom commit message. If not provided, uses default format.
    
    Returns:
        True if successful, False otherwise.
    """
    # Callers preflight this before writing anything; repeated here so the
    # helper stays safe to call on its own.
    check_git_identity(command_name, pack_name)

    tag_name = f"{pack_name}-v{version}"
    try:
        subprocess.run(
            ["git", "add", str(pack_path)],
            capture_output=True,
            text=True,
            check=True
        )
        commit_message = message if message else f"{pack_name} v{version}"
        subprocess.run(
            ["git", "commit", "-m", commit_message],
            capture_output=True,
            text=True,
            check=True
        )
        click.echo(f"[OK] Committed: {commit_message}")
        subprocess.run(
            ["git", "tag", tag_name],
            capture_output=True,
            text=True,
            check=True
        )
        click.echo(f"[OK] Created Git tag: {tag_name}")
        click.echo(f"     Push with: git push && git push origin {tag_name}")
        return True
    except subprocess.CalledProcessError as e:
        click.echo(f"[WARN] Failed to create Git tag: {e.stderr.strip()}")
        return False
    except FileNotFoundError:
        click.echo("[WARN] Git not found, skipping tag creation")
        return False


BANNER = r"""
                                  ....
                                .'' .'''
.                             .'   :
\\                          .:    :
 \\                        _:    :       ..----.._
  \\                    .:::.....:::.. .'         ''.
   \\                 .'  #-. .-######'     #        '.
    \\                 '.##'/ ' ################       :
     \\                  #####################         :
      \\               ..##.-.#### .''''###'.._        :
       \\             :--:########:            '.    .' :
        \\..__...--.. :--:#######.'   '.         '.     :
        :     :  : : '':'-:'':'::        .         '.  .'
        '---'''..: :    ':    '..'''.      '.        :'
           \\  :: : :     '      ''''''.     '.      .:
            \\ ::  : :     '            '.      '      :
             \\::   : :           ....' ..:       '     '.
              \\::  : :    .....####\\ .~~.:.             :
               \\':.:.:.:'#########.===. ~ |.'-.   . '''.. :
                \\    .'  ########## \ \ _.' '. '-.       '''.
                :\\  :     ########   \ \      '.  '-.        :
               :  \\'    '   #### :    \ \      :.    '-.      :
              :  .'\\   :'  :     :     \ \       :      '-.    :
             : .'  .\\  '  :      :     :\ \       :        '.   :
             ::   :  \\'  :.      :     : \ \      :          '. :
             ::. :    \\  : :      :    ;  \ \     :           '.:
              : ':    '\\ :  :     :     :  \:\     :        ..'
                 :    ' \\ :        :     ;  \|      :   .'''
                 '.   '  \\:                         :.''
                  .:..... \\:       :            ..''
                 '._____|'.\\......'''''''.:..'''
                            \\
"""


@click.group(invoke_without_command=True)
@click.version_option(version=build_version(), prog_name="Spellbook")
@click.pass_context
def cli(ctx):
    """Spellbook - Cortex Platform Content Pack Builder

    A tool for building, validating, and packaging Cortex Platform
    content packs.
    """
    if ctx.invoked_subcommand is None:
        versions = get_version_info()
        click.echo(BANNER)
        click.echo("  GoCortex Spellbook")
        click.echo("  Cortex Platform Content Pack Builder")
        click.echo("")
        click.echo(f"  spellbook-version: {versions['spellbook']}")
        click.echo(f"  demisto-sdk-version: {versions['demisto_sdk']} {versions['demisto_sdk_note']}")
        click.echo(f"  python-version: {versions['python']}")
        click.echo("")
        click.echo("  Run 'spellbook.py --help' for available commands.")
        click.echo("")


@cli.command()
@click.argument("instance_name")
@click.option(
    "--author",
    "-a",
    default="",
    help="Default author for packs in this instance."
)
@click.option(
    "--description",
    "-d",
    default="",
    help="Description of the instance."
)
@click.option(
    "--no-ci",
    is_flag=True,
    default=False,
    help="Skip creating GitHub Actions workflows."
)
def init(instance_name, author, description, no_ci):
    """Initialise a new content instance.

    Creates a new folder with its own Git structure, GitHub Actions,
    and starter pack. The instance is independent from Spellbook
    and can be pushed to your own repository.
    """
    click.echo(f"Spellbook v{__version__}")
    click.echo("")
    manager = InstanceManager()
    try:
        instance_path = manager.create_instance(
            instance_name,
            author=author,
            description=description,
            include_ci=not no_ci
        )
        click.echo(f"[OK] Created instance: {instance_path}")
        click.echo("")
        click.echo("Next steps:")
        click.echo(f"  1. cd {instance_name}")
        click.echo("  2. git init")
        click.echo("  3. git branch -M main")
        click.echo("  4. git add .")
        click.echo('  5. git commit -s -m "Initial commit"')
        click.echo("")
        click.echo("Optional (if using a remote repository):")
        click.echo("  6. git remote add origin <your-repo-url>")
        click.echo("  7. git push -u origin main")
        click.echo("")
        click.echo("Then start developing your packs in Packs/")
        click.echo("")
        click.echo("To build packs (creates zip in artifacts/):")
        click.echo("  docker run --rm -v $(pwd):/content ghcr.io/gocortexio/spellbook:latest build --all")
    except FileExistsError as e:
        click.echo(f"[ERROR] {e}")
        sys.exit(1)


@cli.command()
def list_instances():
    """List all content instances."""
    manager = InstanceManager()
    instances = manager.list_instances()

    if not instances:
        click.echo("No instances found.")
        click.echo("Create one with: docker run --rm -v $(pwd):/content ghcr.io/gocortexio/spellbook:latest init <name>")
        return

    click.echo(f"Found {len(instances)} instance(s):\n")
    for ws in instances:
        click.echo(f"  - {ws}/")


@cli.command()
@click.option(
    "--config",
    "-c",
    default="spellbook.yaml",
    help="Path to configuration file."
)
def list_packs(config):
    """List all discovered content packs."""
    click.echo(f"Spellbook v{__version__}")
    click.echo("")
    check_environment(config)
    builder = PackBuilder(config)
    packs = builder.discover_packs()
    sample_packs = discover_sample_packs(builder)

    if not packs and not sample_packs:
        click.echo("No packs found.")
        return

    if packs:
        click.echo(f"Found {len(packs)} pack(s):\n")
        for pack in packs:
            try:
                metadata = builder.read_pack_metadata(pack)
            except UnreadablePackMetadata as error:
                # Listing is read-only, so one bad pack must not hide the rest.
                click.echo(f"  {pack}: [ERROR] {error}")
                continue
            version = metadata.get("currentVersion", "unknown")
            description = metadata.get("description", "")[:50]
            click.echo(f"  - {pack} (v{version})")
            if description:
                click.echo(f"    {description}...")
    else:
        click.echo("No packs found.")

    if sample_packs:
        click.echo("")
        click.echo("Sample pack(s), excluded from bulk build and validation:\n")
        for pack in sample_packs:
            click.echo(f"  - {pack} (build directly with: build {pack})")


@cli.command()
@click.argument("pack_name", required=False)
@click.option(
    "--all",
    "-a",
    "build_all",
    is_flag=True,
    help="Build all discovered packs."
)
@click.option(
    "--validate/--no-validate",
    default=True,
    help="Run validation before packaging."
)
@click.option(
    "--verbose",
    "-v",
    is_flag=True,
    default=False,
    envvar="SPELLBOOK_VERBOSE",
    help="Show what is otherwise left out: the temporary git repository being "
         "set up, and demisto-sdk's pull-request summary when it passed. Also "
         "SPELLBOOK_VERBOSE=1."
)
@click.option(
    "--config",
    "-c",
    default="spellbook.yaml",
    help="Path to configuration file."
)
def build(pack_name, build_all, validate, verbose, config):
    """Build and package content packs.

    Specify a PACK_NAME to build a single pack, or use --all to build
    all discovered packs. The version is read from pack_metadata.json.
    """
    click.echo(f"Spellbook v{__version__}")
    check_environment(config)
    builder = PackBuilder(config)

    if build_all:
        packs = builder.discover_packs()
        if not packs:
            fail_no_packs(builder)
        if validate:
            for pack in packs:
                run_xsiam_validation(builder.packs_dir, pack)
        try:
            results = builder.build_all_packs(validate=validate, verbose=verbose)
        except UnreadablePackMetadata as error:
            abort_on_unreadable_metadata(error)
        success = sum(1 for r in results.values() if r is not None)
        failed = len(results) - success
        click.echo(f"\nBuild complete: {success} succeeded, {failed} failed")
        if failed:
            # Exiting 0 here made a pipeline green over an empty or partial
            # artifacts/ directory - the exact failure README.md promises is
            # guarded against. The single-pack branch below has always exited
            # non-zero; --all silently did not.
            for name, result in sorted(results.items()):
                if result is None:
                    click.echo(f"[ERROR] {name}: build failed")
            sys.exit(1)
    elif pack_name:
        builder.validate_pack_exists(pack_name)
        if validate:
            run_xsiam_validation(builder.packs_dir, pack_name)
        try:
            result = builder.build_pack(pack_name, validate=validate, verbose=verbose)
        except UnreadablePackMetadata as error:
            abort_on_unreadable_metadata(error)
        if result:
            click.echo(f"\nBuild successful: {result}")
        else:
            click.echo("\nBuild failed")
            sys.exit(1)
    else:
        click.echo("Please specify a pack name or use --all")
        sys.exit(1)


@cli.command()
@click.argument("pack_name")
@click.option(
    "--config",
    "-c",
    default="spellbook.yaml",
    help="Path to configuration file."
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Emit findings as JSON for a caller that parses rather than reads."
)
@click.option(
    "--verbose",
    "-v",
    is_flag=True,
    default=False,
    envvar="SPELLBOOK_VERBOSE",
    help="Show what is otherwise left out: the temporary git repository being "
         "set up, and demisto-sdk's pull-request summary when it passed. Also "
         "SPELLBOOK_VERBOSE=1."
)
def validate(pack_name, config, as_json, verbose):
    """Validate a content pack using demisto-sdk and XSIAM checks."""
    check_environment(config)
    builder = PackBuilder(config)
    builder.validate_pack_exists(pack_name)
    
    # With --json, stdout must carry exactly one parseable document. Routing
    # each click.echo individually does not hold: demisto-sdk writes its own
    # output, and so do checks several layers down, so a new print anywhere
    # would silently break the contract again. Redirecting the stream for the
    # whole computation is the version that cannot rot - everything human ends
    # up on stderr, and the JSON is written to the real stdout afterwards.
    if as_json:
        with contextlib.redirect_stdout(sys.stderr):
            stages_passed = builder.validate_pack(pack_name, quiet=True, verbose=verbose)
            xsiam_validator = XSIAMValidator(builder.packs_dir)
            xsiam_issues = xsiam_validator.validate_pack(pack_name)
    else:
        stages_passed = builder.validate_pack(pack_name, verbose=verbose)
        xsiam_validator = XSIAMValidator(builder.packs_dir)
        xsiam_issues = xsiam_validator.validate_pack(pack_name)

    xsiam_errors = [i for i in xsiam_issues if i.severity == "error"]
    passed = stages_passed and not xsiam_errors

    if as_json:
        # `passed: false` with `issues: []` left a caller nothing to act on and
        # no way to say which subsystem failed, so the demisto-sdk result is
        # named rather than folded into one boolean.
        #
        # validate_pack runs three stages - ruff, the pack's unit tests and
        # demisto-sdk - and names the ones that failed. Folding them all into
        # "demisto-sdk" blamed the SDK for a lint failure it never saw.
        failed_stages = list(builder.last_failed_stages)
        if not stages_passed and not failed_stages:
            failed_stages.append("demisto-sdk")
        if xsiam_errors:
            failed_stages.append("xsiam-checks")
        # Every failure in those stages is a finding, so the payload never
        # names a failed stage with nothing in `issues` to say why.
        issues = builder.last_stage_issues + xsiam_issues
        click.echo(json.dumps({
            "pack": pack_name,
            "passed": passed,
            # demisto-sdk's own verdict, as the name says. It was the whole
            # of validate_pack, so a lint failure read as an SDK failure.
            "sdk_passed": "demisto-sdk" not in failed_stages,
            "failed_stages": failed_stages,
            "issue_count": len(issues),
            "error_count": len([i for i in issues if i.severity == "error"]),
            "issues": [i.as_dict() for i in issues],
        }, indent=2))
        if not passed:
            sys.exit(1)
        return

    if xsiam_issues:
        click.echo("")
        click.echo(xsiam_validator.format_issues(xsiam_issues))
        click.echo("")

    if passed:
        click.echo("[PASS] Validation passed")
    else:
        click.echo("[FAIL] Validation failed")
        sys.exit(1)


@cli.command("validate-all")
@click.option(
    "--config",
    "-c",
    default="spellbook.yaml",
    help="Path to configuration file."
)
@click.option(
    "--verbose",
    "-v",
    is_flag=True,
    default=False,
    envvar="SPELLBOOK_VERBOSE",
    help="Show what is otherwise left out: the temporary git repository being "
         "set up, and demisto-sdk's pull-request summary when it passed. Also "
         "SPELLBOOK_VERBOSE=1."
)
def validate_all(config, verbose):
    """Validate all discovered content packs using demisto-sdk and XSIAM checks."""
    check_environment(config)
    builder = PackBuilder(config)
    packs = builder.discover_packs()

    if not packs:
        fail_no_packs(builder)

    xsiam_validator = XSIAMValidator(builder.packs_dir)
    failed = []
    
    for pack in packs:
        click.echo(f"Validating {pack}...")
        sdk_passed = builder.validate_pack(pack, verbose=verbose)
        
        xsiam_issues = xsiam_validator.validate_pack(pack)
        xsiam_errors = [i for i in xsiam_issues if i.severity == "error"]
        
        if xsiam_issues:
            click.echo(xsiam_validator.format_issues(xsiam_issues))
        
        if not sdk_passed or xsiam_errors:
            failed.append(pack)

    if failed:
        click.echo(f"\n[FAIL] Validation failed for: {', '.join(failed)}")
        sys.exit(1)
    else:
        click.echo(f"\n[PASS] All {len(packs)} packs validated")


@cli.command("format")
@click.argument("pack_name")
@click.option(
    "--config",
    "-c",
    default="spellbook.yaml",
    help="Path to configuration file."
)
def format_pack(pack_name, config):
    """Format a pack's Python for the content pipeline.

    Rewrites the pack's Python files the way `validate` expects to find them,
    using the same configuration it checks against.

    Run this when validate reports that Python content is not formatted. Do
    not run plain `ruff format` instead: it uses its own default line length
    of 88 where the pipeline uses 130, so it reformats files validate had
    already accepted and makes them fail.

    This is the only command that edits pack files. It applies the formatter
    only; lint findings are left alone, since fixing those is a judgement
    call.
    """
    check_environment(config)
    builder = PackBuilder(config)
    builder.validate_pack_exists(pack_name)

    pack_path = builder.get_pack_path(pack_name)
    if not run_ruff_format(pack_path):
        sys.exit(1)


@cli.command()
@click.argument("pack_name")
@click.option(
    "--description",
    "-d",
    default="",
    help="Pack description."
)
@click.option(
    "--author",
    "-a",
    default=None,
    help="Pack author."
)
@click.option(
    "--template",
    "-t",
    default="default",
    type=click.Choice(["default", "integration", "playbook", "minimal"]),
    help="Template to use for pack creation."
)
@click.option(
    "--no-author-image",
    is_flag=True,
    default=False,
    help="Do not scaffold the bundled author image (Author_image.png)."
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Scaffold over a pack that already exists, replacing its metadata "
         "and README."
)
@click.option(
    "--config",
    "-c",
    default="spellbook.yaml",
    help="Path to configuration file."
)
def create(pack_name, description, author, template, no_author_image, force, config):
    """Create a new content pack from template.

    Scaffolds a placeholder Author_image.png at the pack root by default; use
    --no-author-image to skip it, or replace the file with your own branding.
    """
    template_gen = PackTemplate(config)
    try:
        pack_path = template_gen.create_from_template(
            template,
            pack_name,
            description,
            author=author,
            include_author_image=not no_author_image,
            force=force,
        )
    except PackAlreadyExists as error:
        click.echo("")
        click.echo(f"[ERROR] {error}")
        click.echo("")
        click.echo("  Scaffolding is not idempotent: it rewrites")
        click.echo("  pack_metadata.json and README.md from the template, which")
        click.echo("  would discard a hand-written README and reset the version")
        click.echo("  to 1.0.0 while ReleaseNotes/ still holds the old one.")
        click.echo("")
        click.echo("  Pass --force if replacing the pack is what you intend.")
        click.echo("")
        sys.exit(1)
    click.echo(f"[OK] Created pack at: {pack_path}")


@cli.command()
@click.argument("pack_name")
@click.option(
    "--config",
    "-c",
    default="spellbook.yaml",
    help="Path to configuration file."
)
def version(pack_name, config):
    """Show version information for a pack."""
    builder = PackBuilder(config)
    builder.validate_pack_exists(pack_name)
    vm = VersionManager()

    metadata = builder.read_pack_metadata(pack_name)
    current = metadata.get("currentVersion", "unknown")

    click.echo(f"Pack: {pack_name}")
    click.echo(f"  Version:    {current}")

    if vm.is_git_repository():
        latest_tag_version = vm.get_latest_version(pack_name)
        if latest_tag_version != vm.DEFAULT_VERSION or vm.get_git_tags():
            latest_tag = f"{pack_name}-v{latest_tag_version}"
            click.echo(f"  Latest tag: {latest_tag}")
        else:
            click.echo("  Latest tag: (none)")


@cli.command()
@click.argument("pack_name")
@click.argument("new_version")
@click.option(
    "--tag",
    "-t",
    is_flag=True,
    default=False,
    help="Create a Git tag for the new version."
)
@click.option(
    "--message",
    "-m",
    default=None,
    help="Custom commit message (requires --tag)."
)
@click.option(
    "--config",
    "-c",
    default="spellbook.yaml",
    help="Path to configuration file."
)
def set_version(pack_name, new_version, tag, message, config):
    """Set the version for a pack.
    
    Accepts version with or without 'v' prefix (e.g., 2.0.0 or v2.0.0).
    Use --tag to stage all pack files, commit, and create a Git tag.
    """
    clean_version = normalise_version(new_version)
    
    if not validate_version_format(clean_version):
        click.echo(f"[ERROR] Invalid version format: {new_version}")
        click.echo("")
        click.echo("  Version must match format X.Y.Z where X, Y, Z are integers.")
        click.echo("")
        click.echo("  Examples:")
        click.echo("    python spellbook.py set-version MyPack 2.0.0")
        click.echo("    python spellbook.py set-version MyPack v2.0.0")
        click.echo("")
        sys.exit(1)
    
    if message and not tag:
        click.echo("[ERROR] --message requires --tag")
        click.echo("")
        click.echo("  The --message flag is only valid when creating a Git commit.")
        click.echo("")
        click.echo("  Usage:")
        click.echo("    python spellbook.py set-version MyPack 2.0.0 --tag --message \"Your message\"")
        click.echo("")
        sys.exit(1)
    
    if tag:
        check_git_repository("set-version")
        check_git_identity("set-version", pack_name)

    builder = PackBuilder(config)
    builder.validate_pack_exists(pack_name)
    try:
        builder.update_pack_version(pack_name, clean_version)
    except UnreadablePackMetadata as error:
        abort_on_unreadable_metadata(error)
    click.echo(f"[OK] Set {pack_name} version to {clean_version}")

    pack_path = builder.get_pack_path(pack_name)
    create_release_notes(pack_name, clean_version, pack_path, message, tag)

    run_xsiam_validation(builder.packs_dir, pack_name)

    if tag:
        commit_message = message if message else f"{pack_name} v{clean_version}"
        update_version_history(pack_name, pack_path, clean_version, commit_message)
        create_pack_tag(pack_name, clean_version, pack_path, "set-version", message)


@cli.command("bump-version")
@click.argument("pack_name")
@click.option(
    "--major",
    is_flag=True,
    default=False,
    help="Increment major version (x.0.0)."
)
@click.option(
    "--minor",
    is_flag=True,
    default=False,
    help="Increment minor version (0.x.0)."
)
@click.option(
    "--revision",
    is_flag=True,
    default=True,
    help="Increment revision version (0.0.x). Default."
)
@click.option(
    "--tag",
    "-t",
    is_flag=True,
    default=False,
    help="Create a Git tag for the new version."
)
@click.option(
    "--message",
    "-m",
    default=None,
    help="Custom commit message (requires --tag)."
)
@click.option(
    "--config",
    "-c",
    default="spellbook.yaml",
    help="Path to configuration file."
)
def bump_version(pack_name, major, minor, revision, tag, message, config):
    """Automatically increment a pack version.

    Reads the current version from pack_metadata.json, increments it,
    and writes the new version back. Also creates a ReleaseNotes file
    for the new version.

    Use --tag to also create a Git tag for the new version.

    With --tag, the pack README's version history is updated too, but only
    if it carries the spellbook:version-history marker block that `create`
    scaffolds. A pack whose README lacks it is bumped and tagged without a
    history entry, and says so at [WARN].
    """
    if message and not tag:
        click.echo("[ERROR] --message requires --tag")
        click.echo("")
        click.echo("  The --message flag is only valid when creating a Git commit.")
        click.echo("")
        click.echo("  Usage:")
        click.echo("    python spellbook.py bump-version MyPack --tag --message \"Your message\"")
        click.echo("")
        sys.exit(1)
    
    if tag:
        check_git_repository("bump-version")
        check_git_identity("bump-version", pack_name)

    builder = PackBuilder(config)
    builder.validate_pack_exists(pack_name)

    if major:
        increment_type = "major"
    elif minor:
        increment_type = "minor"
    else:
        increment_type = "revision"

    try:
        metadata = builder.read_pack_metadata(pack_name)
    except UnreadablePackMetadata as error:
        abort_on_unreadable_metadata(error)
    metadata_version = metadata.get("currentVersion", "1.0.0")

    if tag:
        tag_version = builder.version_manager.get_latest_version(pack_name)
        has_pack_tags = any(
            builder.version_manager.parse_tag(t, pack_name)
            for t in builder.version_manager.get_git_tags()
        )
        if has_pack_tags:
            current_version = max(
                [metadata_version, tag_version],
                key=lambda v: builder.version_manager._version_tuple(v)
            )
        else:
            current_version = metadata_version
    else:
        current_version = metadata_version

    new_version = builder.version_manager.increment_version(
        current_version, increment_type
    )

    try:
        builder.update_pack_version(pack_name, new_version)
    except UnreadablePackMetadata as error:
        abort_on_unreadable_metadata(error)
    click.echo(f"[OK] Bumped {pack_name} from {current_version} to {new_version}")

    pack_path = builder.get_pack_path(pack_name)
    create_release_notes(pack_name, new_version, pack_path, message, tag)

    run_xsiam_validation(builder.packs_dir, pack_name)

    if tag:
        commit_message = message if message else f"{pack_name} v{new_version}"
        update_version_history(pack_name, pack_path, new_version, commit_message)
        create_pack_tag(pack_name, new_version, pack_path, "bump-version", message)


@cli.command("rename-content")
@click.argument("pack_name")
@click.option(
    "--config",
    "-c",
    default="spellbook.yaml",
    help="Path to configuration file."
)
def rename_content(pack_name, config):
    """Rename all content items to match the pack name.

    Use this after copying content from another pack to fix naming
    mismatches. This command renames folders, files, and internal
    IDs in ModelingRules, ParsingRules, and CorrelationRules.
    """
    click.echo("[INFO] The rename-content command is temporarily unavailable.")
    click.echo("")
    click.echo("This command is being improved to handle additional edge cases.")
    click.echo("For now, please rename content items manually:")
    click.echo("  1. Rename folders and files to match the pack name")
    click.echo("  2. Update id, name, rules, and schema/samples fields in YAML files")
    click.echo("  3. Update vendor, product, and target_dataset in XIF files")
    click.echo("  4. Update dataset references in correlation rule XQL queries")
    sys.exit(0)


def marketplace_preflight(
    pack_path: Path, target: str, flag_name: str, strict: bool
) -> bool:
    """Warn about content the upload's target marketplace will leave out.

    demisto-sdk filters a pack's content by marketplace at upload time and
    says nothing about it. Two checks: the pack's own marketplaces against
    the target, and every item whose effective marketplaces lack it.

    Both read the pack's marketplaces as demisto-sdk resolves them: a missing
    or empty list is its default, [xsoar, marketplacev2]. The pack-level check
    used to take either for a mismatch with every target, so it warned about,
    and under --strict-marketplace refused, an --xsiam upload that dropped
    nothing, beside an item check that found nothing to drop.

    Args:
        pack_path: The pack directory.
        target: platform or marketplacev2.
        flag_name: The flag that chose it, for the message.
        strict: Report errors rather than warnings (--strict-marketplace).

    Returns:
        False when strict and anything was reported, so upload must refuse.
    """
    pack_name = pack_path.name
    level = "ERROR" if strict else "WARN"
    metadata_path = pack_path / "pack_metadata.json"
    resolved = _pack_marketplaces(pack_path)
    if resolved is None and metadata_path.exists():
        click.echo(
            f"[WARN] Could not read {metadata_path} for marketplace pre-flight check: "
            f"it cannot be read as a JSON object"
        )

    mismatched = resolved is not None and target not in resolved[0]
    if mismatched:
        pack_marketplaces, defaulted = resolved
        if defaulted:
            detail = (
                f"pack_metadata.json names no marketplaces, so demisto-sdk's default "
                f"[{', '.join(pack_marketplaces)}] applies, which does not include '{target}'"
            )
        else:
            detail = f"marketplaces={pack_marketplaces} does not include '{target}'"
        click.echo(
            f"[{level}] Marketplace mismatch: pack '{pack_name}' {detail} (required by {flag_name})."
        )
        click.echo(
            f"        demisto-sdk will silently filter content not tagged for '{target}' at upload time."
        )
        if defaulted:
            click.echo(
                f"        Give {metadata_path} a 'marketplaces' array that includes \"{target}\" before uploading."
            )
        else:
            click.echo(
                f"        Add \"{target}\" to the 'marketplaces' array in {metadata_path} before uploading."
            )

    dropped = check_marketplace_drops(pack_path, target, strict=strict)
    for issue in dropped:
        for line in render_issue(issue, level):
            click.echo(line)
    return not (strict and (mismatched or dropped))


@cli.command()
@click.argument("pack_path", metavar="PACK")
@click.option(
    "--platform",
    "-p",
    "platform",
    is_flag=True,
    default=False,
    help="Upload to a Cortex Platform tenant (recommended, and what upload does when neither --platform nor --xsiam is given). Required for content types that the legacy XSIAM marketplace excludes, including Jobs."
)
@click.option(
    "--xsiam",
    "-x",
    is_flag=True,
    default=False,
    help="Upload to XSIAM server (legacy). Note: the XSIAM marketplace silently drops Jobs and other Platform-only content types; prefer --platform."
)
@click.option(
    "--insecure",
    is_flag=True,
    default=False,
    help="Skip certificate validation."
)
@click.option(
    "--skip-validation",
    is_flag=True,
    default=False,
    help="Skip pack validation before upload. The marketplace and pack-file pre-flight checks still run: they are about what gets uploaded."
)
@click.option(
    "--strict-marketplace",
    is_flag=True,
    default=False,
    help="Treat marketplace mismatches as errors instead of warnings: pack_metadata.json against the target, and every item the target would leave out."
)
@click.option(
    "--verbose",
    "-v",
    is_flag=True,
    default=False,
    envvar="SPELLBOOK_VERBOSE",
    help="Show demisto-sdk's full output, including the progress lines spellbook "
         "drops, which is written to artifacts/logs/ either way, and every "
         "validation warning in full rather than counted in one line. Also "
         "SPELLBOOK_VERBOSE=1."
)
@click.option(
    "--config",
    "-c",
    default="spellbook.yaml",
    help="Path to configuration file."
)
def upload(pack_path, platform, xsiam, insecure, skip_validation, strict_marketplace, verbose, config):
    """Upload a content pack to Cortex Platform.

    PACK is a pack name (e.g., MyPack), as every other command takes, or a
    path to the pack directory (e.g., Packs/MyPack). Both work.

    With neither --platform nor --xsiam, upload behaves as --platform.

    Required environment variables:
      DEMISTO_BASE_URL - Your instance URL
      DEMISTO_API_KEY  - API key with Instance Administrator role
      XSIAM_AUTH_ID    - Authentication ID from your instance
    """
    if xsiam and platform:
        click.echo("[ERROR] --xsiam and --platform are mutually exclusive")
        click.echo("        Pick one: --platform (recommended for Cortex Platform tenants) or --xsiam (legacy).")
        sys.exit(1)

    if not (platform or xsiam):
        # demisto-sdk's own default is the XSOAR marketplace, which drops
        # every modelling, parsing and correlation rule from the upload
        # without a word - never what a Cortex Platform pack wants.
        platform = True
        click.echo("[INFO] Neither --platform nor --xsiam given: uploading to Cortex Platform, "
                   "as --platform does (pass --xsiam for a legacy XSIAM tenant)")

    base_url = os.environ.get("DEMISTO_BASE_URL")
    api_key = os.environ.get("DEMISTO_API_KEY")
    xsiam_auth_id = os.environ.get("XSIAM_AUTH_ID")

    env_vars = [
        ("DEMISTO_BASE_URL", base_url),
        ("DEMISTO_API_KEY", api_key),
        ("XSIAM_AUTH_ID", xsiam_auth_id),
    ]

    missing = [name for name, value in env_vars if not value]

    if missing:
        click.echo("")
        click.echo("[ERROR] Missing required environment variables for upload")
        click.echo("")
        click.echo("  Variable           Status")
        click.echo("  ----------------   ------")
        for name, value in env_vars:
            status = "[OK] set" if value else "[MISSING]"
            click.echo(f"  {name:<18} {status}")
        click.echo("")
        click.echo("Example Docker command:")
        click.echo("")
        click.echo('  docker run --rm -v $(pwd):/content \\')
        click.echo('    -e DEMISTO_BASE_URL="https://your-instance.xdr.paloaltonetworks.com" \\')
        click.echo('    -e DEMISTO_API_KEY="your-api-key" \\')
        click.echo('    -e XSIAM_AUTH_ID="your-auth-id" \\')
        click.echo(f'    ghcr.io/gocortexio/spellbook upload Packs/MyPack {"--xsiam" if xsiam else "--platform"}')
        click.echo("")
        click.echo("Or use an env file:")
        click.echo("")
        click.echo("  docker run --rm -v $(pwd):/content --env-file .env \\")
        click.echo("    ghcr.io/gocortexio/spellbook upload Packs/MyPack")
        click.echo("")
        sys.exit(1)

    builder = PackBuilder(config)

    input_file = resolve_pack_argument(pack_path, builder.packs_dir)

    if not input_file.exists():
        click.echo(f"[ERROR] Pack not found: {pack_path}")
        click.echo("")
        click.echo(f"  Looked for a pack named '{pack_path}' in {builder.packs_dir}")
        click.echo(f"  and for a directory at '{pack_path}'")
        click.echo("")
        click.echo("Usage: upload MyPack --platform")
        click.echo("       upload Packs/MyPack --platform")
        click.echo("")
        sys.exit(1)

    if not input_file.is_dir():
        click.echo(f"[ERROR] Pack path must be a directory: {pack_path}")
        click.echo("")
        click.echo("Usage: upload Packs/MyPack --platform")
        click.echo("")
        click.echo("Note: Upload from pre-built zip files is not supported.")
        click.echo("Always upload from the pack directory.")
        sys.exit(1)

    pack_name = input_file.name
    try:
        input_file.relative_to(builder.packs_dir.resolve())
    except ValueError:
        click.echo(f"[ERROR] Pack path '{pack_path}' is not inside the configured packs directory")
        click.echo(f"        Packs directory: {builder.packs_dir}")
        # The usual cause: a source checkout run from outside the content
        # directory without -c, so the default spellbook.yaml - and Packs/ -
        # were looked for in the working directory.
        own = next(
            (parent / "spellbook.yaml" for parent in input_file.parents
             if (parent / "spellbook.yaml").is_file()),
            None,
        )
        if own is not None and own.resolve() != Path(config).resolve():
            click.echo(f"        The pack's content directory has its own configuration: "
                       f"add -c {display_path(own)}")
        click.echo("")
        click.echo("Usage: upload Packs/MyPack --platform")
        click.echo("       upload MyPack --platform -c <content directory>/spellbook.yaml")
        sys.exit(1)
    mismatched = builder.check_content_naming(pack_name)
    if mismatched:
        click.echo(f"[WARN] Content naming mismatch: {pack_name} has items with different names")
        for item in mismatched[:5]:
            click.echo(f"  - {item}")
        if len(mismatched) > 5:
            click.echo(f"  ... and {len(mismatched) - 5} more")
        click.echo("")
        click.echo("This may cause upload to fail. Rename the mismatched items so that")
        click.echo(f"folders, files, and internal id/name fields start with '{pack_name}',")
        click.echo(f"then rebuild with: spellbook build {pack_name}")
        click.echo("")

    # A modelling rule schema that is present but unreadable used to reach
    # demisto-sdk and abort mid-upload as an unhandled traceback naming no
    # file. Refuse here instead, with the same finding validate would give.
    schema_issues = check_modeling_schemas(input_file)
    if schema_issues:
        click.echo("")
        for issue in schema_issues:
            click.echo(f"[ERROR] {issue.file_path}: {issue.message}")
        click.echo("")
        click.echo(f"[ERROR] {pack_name}: modelling rule schema is not usable, "
                   f"refusing to upload")
        click.echo(f"        Fix the schema, then: {validate_command(pack_name, config)}")
        click.echo("")
        sys.exit(1)

    # Sibling modelling rules sharing a fromversion upload cleanly and report
    # success for each, then only one of them ever activates. The failure is
    # silent and total for the shadowed datasets, and it survives validate,
    # lint, a version bump and a full reinstall, so refuse rather than warn.
    activation_issues = check_modeling_rule_activation(input_file)
    if activation_issues:
        click.echo("")
        for issue in activation_issues:
            click.echo(f"[ERROR] {issue.file_path}: {issue.message}")
        click.echo("")
        click.echo(f"[ERROR] {pack_name}: modelling rules cannot all activate, "
                   f"refusing to upload")
        click.echo(f"        Fix the layout, then: {validate_command(pack_name, config)}")
        click.echo("")
        sys.exit(1)

    # A worktree's or submodule's .git naming a git directory the container
    # does not have crashes demisto-sdk's upload ("Reference at 'HEAD' does
    # not exist") after it has contacted the tenant. Refused before that.
    gitdir_issue = gitdir_unreachable_issue(
        input_file.parent.parent.resolve(), pack_name,
        consequence=(
            "demisto-sdk reads the repository and crashes without it, so the "
            "pack cannot be uploaded; the cause is the .git and where it "
            "points, not the pack"
        ),
    )
    if gitdir_issue is not None:
        click.echo("")
        for line in render_issue(gitdir_issue, "ERROR"):
            click.echo(line)
        click.echo("")
        click.echo(f"[ERROR] {pack_name}: the repository cannot be read, refusing to upload")
        click.echo("")
        sys.exit(1)

    # What the upload will lack or lose. Not validation, so --skip-validation
    # does not skip it; and before the tenant is contacted or a temporary
    # repository made, so a refusal here leaves neither. Both checks report
    # before either refuses, so one run names everything to fix.
    file_issues = check_pack_files(input_file)
    for issue in file_issues:
        for line in render_issue(issue, "ERROR" if issue.severity == "error" else "WARN"):
            click.echo(line)
    marketplace_ok = marketplace_preflight(
        input_file, "platform" if platform else "marketplacev2",
        "--platform" if platform else "--xsiam", strict_marketplace,
    )
    refused = False
    if any(issue.severity == "error" for issue in file_issues):
        # demisto-sdk fails every upload of a pack without a README, so the
        # tenant is not asked first.
        click.echo("")
        click.echo(f"[ERROR] {pack_name}: README.md is missing, refusing to upload")
        refused = True
    if not marketplace_ok:
        click.echo("")
        click.echo(f"[ERROR] {pack_name}: the upload would leave content out, "
                   f"refusing to upload (--strict-marketplace)")
        click.echo("        Re-run without --strict-marketplace to downgrade these to warnings.")
        refused = True
    if refused:
        click.echo("")
        sys.exit(1)

    # demisto-sdk reports every failure of its first call to the tenant -
    # swapped credentials included - as "Could not connect to the server".
    # Make that call here first, so the refusal names its cause.
    if report_tenant_readiness(insecure) != "ok":
        click.echo("")
        click.echo(f"[ERROR] {pack_name}: the tenant cannot be reached with these "
                   f"settings, refusing to upload")
        click.echo("")
        sys.exit(1)

    if not skip_validation:
        run_xsiam_validation(
            input_file.parent, pack_name, summarise_warnings=not verbose, config=config
        )

    cmd = ["demisto-sdk", "upload", "-i", str(input_file), "-z"]

    if platform:
        cmd.extend(["--marketplace", "platform"])
    elif xsiam:
        cmd.append("--xsiam")

    if insecure:
        cmd.append("--insecure")
        click.echo("[WARN] Certificate validation: disabled (--insecure)")

    if skip_validation:
        cmd.append(SDK_UPLOAD_SKIP_VALIDATION_FLAG)

    # Everything the console drops is kept here: the unfiltered output, and
    # the SDK's own DEBUG log beside it. Under the mounted instance, so it
    # outlives `docker run --rm`; outside the packs directory, so nothing
    # uploads or validates it; and the instance's .gitignore excludes
    # artifacts/ and *.log. Replaced by each upload of the pack.
    log_dir = builder.artifacts_dir / "logs" / f"upload-{pack_name}"
    try:
        shutil.rmtree(log_dir, ignore_errors=True)
        log_dir.mkdir(parents=True)
    except OSError:
        log_dir = None
    if log_dir is not None:
        cmd.extend(["--log-file-path", str(log_dir)])

    # Set up only now, after every check that can refuse the upload and after
    # validation, which reads files and needs no repository: each used to
    # come between creating it and the try whose finally removes it, so a
    # --strict-marketplace refusal, a validation crash or a Ctrl-C left it in
    # the content directory, and every later run took it for the user's own.
    # The try opens before `git init`, and the repository is spellbook's from
    # then: an init stopped half-way leaves a .git as well.
    content_root = input_file.parent.parent.resolve()
    git_dir = content_root / ".git"
    temporary_git = not git_dir.exists()

    try:
        if temporary_git:
            if verbose:
                click.echo("Setting up temporary git repository for upload...")
            try:
                subprocess.run(
                    ["git", "init"],
                    cwd=str(content_root),
                    capture_output=True,
                    check=True
                )
                subprocess.run(
                    ["git", "add", "-A"],
                    cwd=str(content_root),
                    capture_output=True,
                    check=True
                )
                subprocess.run(
                    ["git", "-c", "user.name=Spellbook", "-c", "user.email=spellbook@localhost",
                     "commit", "-m", "Temporary commit for upload", "--allow-empty"],
                    cwd=str(content_root),
                    capture_output=True,
                    check=True
                )
                # Not checked, as in validate: without it the SDK only
                # prints its origin warning again.
                subprocess.run(
                    ["git", "remote", "add", "origin", TEMP_REPO_ORIGIN_URL],
                    cwd=str(content_root),
                    capture_output=True,
                    check=False
                )
            except subprocess.CalledProcessError as e:
                click.echo(f"[WARN] Could not initialise git repository: {e}")

        click.echo(f"Uploading {pack_name} to {base_url}...")

        try:
            env = sdk_environment(content_root)

            console_log = None if log_dir is None else log_dir / "console.log"
            returncode = run_sdk_streamed(
                cmd, env=env, cwd=str(content_root),
                log_path=console_log,
                verbose=verbose,
            )
            if returncode == 0:
                click.echo("[OK] Upload completed")
            else:
                explain_upload_failure(input_file, console_log, insecure)
                click.echo("[FAIL] Upload failed")
                if log_dir is not None:
                    click.echo(f"        Full demisto-sdk output: {display_path(log_dir)}")
                sys.exit(returncode)
        except FileNotFoundError:
            click.echo("[ERROR] demisto-sdk not found")
            click.echo("Install it with: pip install demisto-sdk")
            sys.exit(1)
    finally:
        if temporary_git:
            leftover = remove_temporary_git_dir(git_dir)
            if leftover:
                click.echo("")
                for line in render_issue(leftover, "WARN"):
                    click.echo(line)
                click.echo("")


@cli.command(name="check-init")
@click.option(
    "--config",
    "-c",
    default="spellbook.yaml",
    help="Path to configuration file."
)
@click.option(
    "--insecure",
    is_flag=True,
    default=False,
    help="Skip certificate validation when contacting the tenant, as upload --insecure does."
)
def check_init(config, insecure):
    """Check the initialised instance environment.
    
    Validates that the current content instance is properly configured
    and ready for use. Run this command to troubleshoot issues before
    running other commands.
    """
    versions = get_version_info()
    click.echo("")
    click.echo("Spellbook Check-Init")
    click.echo("====================")
    click.echo("")
    
    click.echo("Version Information")
    click.echo("-------------------")
    click.echo(f"  spellbook-version: {versions['spellbook']}")
    click.echo(f"  demisto-sdk-version: {versions['demisto_sdk']} {versions['demisto_sdk_note']}")
    click.echo(f"  python-version: {versions['python']}")
    click.echo("")
    
    all_ok = True
    has_warnings = False
    
    click.echo("Environment Checks")
    click.echo("------------------")
    
    config_file = Path(config)
    if config_file.exists():
        click.echo(f"[OK] Configuration file: {config}")
    else:
        click.echo(f"[FAIL] Configuration file: {config} (not found)")
        all_ok = False
    
    if config_file.exists():
        builder = PackBuilder(config)
        if builder.check_packs_dir_exists():
            packs = builder.discover_packs()
            click.echo(f"[OK] Packs directory: {builder.packs_dir} ({len(packs)} pack(s))")
        else:
            click.echo(f"[FAIL] Packs directory: {builder.packs_dir} (not found)")
            all_ok = False
        
        if builder.artifacts_dir.exists():
            click.echo(f"[OK] Artefacts directory: {builder.artifacts_dir}")
        else:
            click.echo(f"[INFO] Artefacts directory: {builder.artifacts_dir} (will be created)")
    
    try:
        git_check = subprocess.run(["git", "--version"], capture_output=True, text=True)
        if git_check.returncode == 0:
            click.echo(f"[OK] Git: {git_check.stdout.strip()}")
        else:
            click.echo("[FAIL] Git: not found")
            all_ok = False
    except FileNotFoundError:
        click.echo("[FAIL] Git: not found")
        all_ok = False
        git_check = None
    
    if git_check and git_check.returncode == 0:
        try:
            git_user_name = subprocess.run(
                ["git", "config", "--get", "user.name"],
                capture_output=True, text=True
            )
            git_user_email = subprocess.run(
                ["git", "config", "--get", "user.email"],
                capture_output=True, text=True
            )
            
            # Information, not a warning: only --tag commits, and it checks
            # the identity itself before writing anything. Counted towards the
            # verdict, it made every container without a mounted gitconfig -
            # most of them - "need attention".
            if git_user_name.stdout.strip():
                click.echo(f"[OK] Git user.name: {git_user_name.stdout.strip()}")
            else:
                click.echo("[INFO] Git user.name: not set (only needed for bump-version/set-version --tag)")

            if git_user_email.stdout.strip():
                click.echo(f"[OK] Git user.email: {git_user_email.stdout.strip()}")
            else:
                click.echo("[INFO] Git user.email: not set (only needed for bump-version/set-version --tag)")
        except FileNotFoundError:
            pass
    
    try:
        sdk_check = subprocess.run(
            ["demisto-sdk", "--version"],
            capture_output=True, text=True
        )
        if sdk_check.returncode == 0:
            click.echo(f"[OK] demisto-sdk: available")
        else:
            click.echo("[FAIL] demisto-sdk: not found")
            all_ok = False
    except FileNotFoundError:
        click.echo("[FAIL] demisto-sdk: not found")
        all_ok = False
    
    click.echo("")
    click.echo("Upload Environment Variables")
    click.echo("----------------------------")
    
    base_url = os.environ.get("DEMISTO_BASE_URL")
    api_key = os.environ.get("DEMISTO_API_KEY")
    xsiam_auth_id = os.environ.get("XSIAM_AUTH_ID")
    
    if base_url:
        click.echo(f"[OK] DEMISTO_BASE_URL: {base_url[:30]}...")
    else:
        click.echo("[INFO] DEMISTO_BASE_URL: not set (required for upload)")
    
    if api_key:
        click.echo("[OK] DEMISTO_API_KEY: set (hidden)")
    else:
        click.echo("[INFO] DEMISTO_API_KEY: not set (required for upload)")
    
    if xsiam_auth_id:
        click.echo("[OK] XSIAM_AUTH_ID: set (hidden)")
    else:
        # Every upload sends it: with neither flag, upload goes to Cortex
        # Platform, as --platform does, and both targets need the auth ID.
        click.echo("[INFO] XSIAM_AUTH_ID: not set (required for upload)")

    upload_ready = base_url and (api_key or os.environ.get("DEMISTO_ADVANCED_API_KEY"))

    # Set but wrong is a failure, unlike unset: a swapped key and auth ID
    # otherwise surface only at upload, as "Could not connect to the server".
    # No route to the tenant is only a warning - it does not affect builds,
    # and `check-init && build --all` runs in CI jobs that have none.
    if upload_ready:
        readiness = report_tenant_readiness(
            insecure=insecure, label="FAIL", unreachable_label="WARN"
        )
        if readiness == "failed":
            all_ok = False
        elif readiness == "unreachable":
            has_warnings = True
    elif api_key or xsiam_auth_id:
        credential_issues = check_credentials()
        for issue in credential_issues:
            for line in render_issue(issue, "FAIL"):
                click.echo(line)
        if credential_issues:
            all_ok = False
    
    click.echo("")
    if not all_ok:
        # Exited 0 here, so `check-init && build --all` - the use the
        # command's own docstring advertises - ran the build anyway.
        click.echo("[ERROR] Some checks failed - see above for details")
        click.echo("")
        sys.exit(1)
    elif has_warnings:
        click.echo("[WARN] Ready for builds, but some items need attention")
    elif not upload_ready:
        click.echo("[INFO] Ready for local builds. Upload requires environment variables.")
    else:
        click.echo("[OK] All checks passed")
    click.echo("")


@cli.group()
def summon():
    """Import and generate content for Cortex Platform packs.

    Summon commands import content from Cortex Platform exports or
    generate new content from templates.

    \b
    Import from exports:
        cat export.json | spellbook summon correlation MyPack
        cat rule.xif | spellbook summon datamodel MyPack

    \b
    Place an authored correlation rule (YAML):
        cat MyRule.yml | spellbook summon correlation MyPack

    \b
    Create a prompt (LLM) script from prompt text:
        cat prompt.txt | spellbook summon prompt MyPack --name TriagePrompt

    \b
    Generate from templates:
        spellbook summon template intel_retrohunt MyPack \\
            --set DATASET=microsoft_windows_raw --set LOOKBACK=30d

    \b
    List available templates:
        spellbook summon template --list
    """
    pass


@summon.command("correlation")
@click.argument("pack_name")
@click.option(
    "--config",
    "-c",
    default="spellbook.yaml",
    help="Path to configuration file."
)
def summon_correlation(pack_name, config):
    """Import correlation rules from a JSON export or authored YAML.

    Reads correlation rules from stdin (piped input or interactive paste
    followed by Ctrl+D, or Ctrl+Z then Enter on Windows) and creates YAML
    files in the pack's CorrelationRules directory. A terminal passes at most
    4095 bytes of one pasted line, so pipe one-line JSON in rather than paste
    it; a [WARN] names a pasted line that reached the limit.

    \b
    Two forms are read:
      - a JSON array, as a tenant exports it (even for one rule): input
        that opens with [ is read as this, and nothing else
      - authored YAML: one rule as a mapping, several as a list, or several
        documents separated by ---

    Both forms are placed the same way. Every rule is cleaned of tenant-local
    fields (rule_id, simple_schedule, lookup_mapping) and given fromversion
    when it has none; a fromversion below the house floor, and a timezone
    that names a place, are warned about. Its xql_query is kept byte for
    byte (CRLF and CR become LF), and long lines are written unfolded.

    Each rule's identity is resolved against the pack. A rule carrying a
    global_rule_id updates the file that holds that id, whatever the file is
    called; one without updates the file holding a rule of the same name,
    and keeps that file's id. Either is said as "updated". Only a rule
    matching neither is a new file, named <Pack>_<rule name>.yml and, if it
    carries no id, given a new one. Summoning a revised rule, or re-importing
    an export of one already in the pack, therefore updates it rather than
    installing a second copy. A name or id that is ambiguous is refused
    rather than guessed.

    \b
    Example:
      cat rules.json | spellbook summon correlation MyPack
      spellbook summon correlation MyPack < rules.json
      cat MyRule.yml | spellbook summon correlation MyPack
    """
    check_environment(config)
    builder = PackBuilder(config)
    builder.validate_pack_exists(pack_name)

    click.echo(f"Spellbook v{__version__}")
    click.echo("")
    click.echo(f"Summoning correlation rules into {pack_name}...")
    content = read_stdin_or_exit(
        "JSON or YAML",
        "cat rules.json | docker run -i --rm -v \"$PWD\":/content \\\n"
        "      ghcr.io/gocortexio/spellbook summon correlation MyPack",
    )
    content = content.replace("\r\n", "\n")

    importer = CorrelationImporter(builder.packs_dir)

    try:
        form, results = importer.import_rules(content, pack_name)
    except ValueError as e:
        click.echo(f"[ERROR] {e}")
        sys.exit(1)

    if form == "yaml":
        click.echo(f"[INFO] Read {len(results)} correlation rule(s) from YAML")

    success_count = 0
    for result in results:
        if result["success"]:
            for note in result.get("info", []):
                click.echo(f"[INFO] {result['name']}: {note}")
            for warning in result.get("warnings", []):
                click.echo(f"[WARN] {result['name']}: {warning}")
            if result.get("updated"):
                click.echo(f"[OK] {result['name']}: updated {result['filename']}")
            else:
                click.echo(f"[OK] {result['name']}: created {result['filename']}")
            success_count += 1
        else:
            click.echo(f"[ERROR] {result['name']}: {result['error']}")

    click.echo("")
    if success_count == len(results):
        click.echo(f"[OK] Summoned {success_count} correlation rule(s) to {pack_name}")
    else:
        failed = len(results) - success_count
        click.echo(f"[WARN] Summoned {success_count} rule(s), {failed} failed")
        sys.exit(1)


@summon.command("datamodel")
@click.argument("pack_name")
@click.option(
    "--name",
    "name",
    default=None,
    help="Base name for the rule (default: derived from the dataset). "
         "The 'ModelingRule' suffix is appended automatically."
)
@click.option(
    "--minimal-schema",
    is_flag=True,
    default=False,
    help="Emit only _raw_log in the schema instead of inferring columns."
)
@click.option(
    "--fromversion",
    "from_version",
    default=DEFAULT_FROM_VERSION,
    help="Platform version the rule declares (default: "
         f"{DEFAULT_FROM_VERSION}). Sibling modelling rules in one pack must "
         "not share it, or only one of them activates on the tenant."
)
@click.option(
    "--config",
    "-c",
    default="spellbook.yaml",
    help="Path to configuration file."
)
def summon_datamodel(pack_name, name, minimal_schema, from_version, config):
    """Import a data model rule from XIF text.

    Reads raw XIF rule text from stdin (piped input or interactive paste
    followed by Ctrl+D, or Ctrl+Z then Enter on Windows) and creates a
    modelling rule package in the pack's
    ModelingRules directory. A [WARN] names a pasted line that reached the
    4095 bytes a terminal passes of one line.

    The input must start with a [MODEL: dataset="..."] header, as copied from
    the tenant rule editor. Three files are written and kept stem-aligned so
    demisto-sdk binds them together: the rule YAML, the XIF, and the schema.

    The package is named after the dataset by default (for example
    cloudflare_account_audit_raw becomes CloudflareAccountAudit), so a pack can
    hold many rules without collision. Use --name to override the base name.

    Schema columns are inferred from the fields the rule reads but never
    assigns, so _raw_log is declared only when the rule reads it. A column
    compared to a bareword true/false is typed boolean; everything else is
    written as string, and a [WARN] names the columns whose type most likely
    needs correcting. Review those before uploading.

    Example:
      cat rule.xif | spellbook summon datamodel MyPack
      spellbook summon datamodel MyPack < rule.xif
    """
    check_environment(config)
    builder = PackBuilder(config)
    builder.validate_pack_exists(pack_name)

    click.echo(f"Spellbook v{__version__}")
    click.echo("")
    click.echo(f"Summoning data model rule into {pack_name}...")
    xif_content = read_stdin_or_exit(
        "XIF",
        "cat rule.xif | docker run -i --rm -v \"$PWD\":/content \\\n"
        "      ghcr.io/gocortexio/spellbook summon datamodel MyPack",
    )

    importer = ModelingRuleImporter(builder.packs_dir)

    try:
        result = importer.import_from_xif(
            xif_content,
            pack_name,
            name=name,
            minimal_schema=minimal_schema,
            from_version=from_version,
        )
    except ValueError as e:
        click.echo(f"[ERROR] {e}")
        sys.exit(1)

    click.echo(f"[INFO] Dataset(s): {', '.join(result['datasets'])}")
    click.echo(f"[INFO] Package: ModelingRules/{result['stem']}")
    click.echo("")

    for file_result in result["files"]:
        location = f"ModelingRules/{result['stem']}/{file_result['filename']}"
        if file_result["overwritten"]:
            click.echo(f"[WARN] Overwrote: {location}")
        else:
            click.echo(f"[OK] Created: {location}")

    for warning in result["warnings"]:
        click.echo(f"[WARN] {warning}")

    click.echo("")
    click.echo(f"[OK] Summoned data model rule to {pack_name}")


@cli.command("sync-defaults")
@click.argument("pack_name", required=False)
@click.option("--all", "all_packs", is_flag=True, default=False,
              help="Sync every discovered pack.")
@click.option("--apply", "apply_changes", is_flag=True, default=False,
              help="Write the changes. Without this nothing is modified.")
@click.option("--config", "-c", default="spellbook.yaml",
              help="Path to configuration file.")
def sync_defaults(pack_name, all_packs, apply_changes, config):
    """Carry configured identity values into existing packs.

    A pack created before a value was set in spellbook.yaml carries the empty
    value it was scaffolded with. This fills those in: url, email, githubUser
    and CONTRIBUTORS.json.

    Only EMPTY fields are filled. A pack holding a different value keeps it and
    the difference is reported, so a deliberate per-pack choice is never
    silently discarded.

    Reports what would change and writes nothing unless --apply is given.

    Example:
      spellbook sync-defaults --all
      spellbook sync-defaults --all --apply
    """
    check_environment(config)
    builder = PackBuilder(config)

    if all_packs:
        packs = builder.discover_packs()
    elif pack_name:
        builder.validate_pack_exists(pack_name)
        packs = [pack_name]
    else:
        click.echo("[ERROR] Specify a pack name or use --all")
        sys.exit(1)

    click.echo(f"Spellbook v{__version__}")
    click.echo("")
    if not apply_changes:
        click.echo("Dry run - nothing will be written. Add --apply to make changes.")
        click.echo("")

    filled = differs = skipped = 0
    for pack in packs:
        try:
            records = builder.sync_pack_defaults(pack, apply=apply_changes)
        except UnreadablePackMetadata as error:
            # Report and skip rather than abort: under --all, one unreadable
            # pack must not stop the rest, and skipping is what protects it.
            click.echo(f"{pack}")
            click.echo(f"  [ERROR] {error}")
            click.echo("  [SKIPPED] not touched - fix the JSON and run again")
            click.echo("")
            skipped += 1
            continue
        rows = [r for r in records if r["action"] != "set"]
        if not rows:
            continue
        click.echo(f"{pack}")
        for r in rows:
            if r["action"] == "fill":
                filled += 1
                verb = "FILLED" if apply_changes else "would fill"
                click.echo(
                    f"  [{verb}] {r['field']}: {json.dumps(r['configured'])}"
                )
            else:
                differs += 1
                click.echo(
                    f"  [differs] {r['field']}: keeping "
                    f"{json.dumps(r['current'])} "
                    f"(config has {json.dumps(r['configured'])})"
                )
        click.echo("")

    label = "[OK]" if not skipped else "[WARN]"
    click.echo(
        f"{label} {filled} field(s) {'filled' if apply_changes else 'to fill'}, "
        f"{differs} left as they are"
        + (f", {skipped} pack(s) SKIPPED as unreadable" if skipped else "")
    )
    if differs and not apply_changes:
        click.echo(
            "      a 'differs' field is never overwritten - change it by hand "
            "if the config value is the one you want"
        )


@summon.command("parsing")
@click.argument("pack_name")
@click.option(
    "--name",
    "name",
    default=None,
    help="Base name for the rule (default: derived from the target dataset). "
         "The 'ParsingRule' suffix is appended automatically."
)
@click.option(
    "--config",
    "-c",
    default="spellbook.yaml",
    help="Path to configuration file."
)
def summon_parsing(pack_name, name, config):
    """Import a parsing rule from XIF text.

    Reads raw XIF rule text from stdin (piped input or interactive paste
    followed by Ctrl+D, or Ctrl+Z then Enter on Windows) and creates a
    parsing rule package in the pack's
    ParsingRules directory. A [WARN] names a pasted line that reached the
    4095 bytes a terminal passes of one line.

    The input must start with an [INGEST: ...] header, as copied from the
    tenant rule editor. Two files are written and kept stem-aligned so
    demisto-sdk binds them together: the rule YAML and the XIF. Both are
    required - a lone XIF is invisible to demisto-sdk, so the pack uploads
    and installs while the rule never deploys.

    The package is named after the target dataset by default (for example
    acme_widget_raw becomes AcmeWidget), so a pack can hold a parsing rule
    per source without collision. Use --name to override the base name.

    Example:
      cat rule.xif | spellbook summon parsing MyPack
      spellbook summon parsing MyPack < rule.xif
    """
    check_environment(config)
    builder = PackBuilder(config)
    builder.validate_pack_exists(pack_name)

    click.echo(f"Spellbook v{__version__}")
    click.echo("")
    click.echo(f"Summoning parsing rule into {pack_name}...")
    xif_content = read_stdin_or_exit(
        "XIF",
        "cat rule.xif | docker run -i --rm -v \"$PWD\":/content \\\n"
        "      ghcr.io/gocortexio/spellbook summon parsing MyPack",
    )

    importer = ParsingRuleImporter(builder.packs_dir)

    try:
        result = importer.import_from_xif(xif_content, pack_name, name=name)
    except ValueError as e:
        click.echo(f"[ERROR] {e}")
        sys.exit(1)

    click.echo(f"[INFO] Target dataset(s): {', '.join(result['datasets'])}")
    click.echo(f"[INFO] Package: ParsingRules/{result['stem']}")
    click.echo("")

    for file_result in result["files"]:
        location = f"ParsingRules/{result['stem']}/{file_result['filename']}"
        if file_result["overwritten"]:
            click.echo(f"[WARN] Overwrote: {location}")
        else:
            click.echo(f"[OK] Created: {location}")

    for warning in result["warnings"]:
        click.echo(f"[WARN] {warning}")

    click.echo("")
    click.echo(f"[OK] Summoned parsing rule to {pack_name}")


def refuse_a_pasted_prompt() -> None:
    """Exit rather than read a prompt pasted at a terminal.

    A terminal in canonical mode passes at most TERMINAL_LINE_LIMIT bytes of
    one line (1023 on a macOS host) and drops the rest, and it reads some
    control characters as editing keys. A prompt pasted that way can arrive
    changed with nothing to show it: the read-back check compares the file
    with text that is already cut, and passes. A file or a pipe has neither
    problem, so a terminal on stdin is refused before anything is read.
    """
    click.echo("[ERROR] summon prompt does not read a prompt pasted at a terminal")
    click.echo("")
    click.echo(f"  A terminal passes at most {TERMINAL_LINE_LIMIT} bytes of one pasted line")
    click.echo("  and drops the rest without a sign, so the prompt could be stored")
    click.echo("  cut. Keep it in a file inside the content directory and pass")
    click.echo("  --prompt-file:")
    click.echo("    docker run --rm -v \"$PWD\":/content ghcr.io/gocortexio/spellbook \\")
    click.echo("      summon prompt MyPack --name TriagePrompt --prompt-file prompt.txt")
    click.echo("")
    click.echo("  or pipe it in with -i, not -it:")
    click.echo("    cat prompt.txt | docker run -i --rm -v \"$PWD\":/content \\")
    click.echo("      ghcr.io/gocortexio/spellbook summon prompt MyPack --name TriagePrompt")
    click.echo("")
    sys.exit(1)


@summon.command("prompt")
@click.argument("pack_name")
@click.option(
    "--name",
    "name",
    required=True,
    help="Script name: becomes the folder, the file name, the id and the name. "
         "Letters, digits and underscores, starting with a letter."
)
@click.option(
    "--prompt-file",
    "prompt_file",
    default=None,
    help="Read the prompt from this file instead of stdin. In Docker it must be "
         "inside the mounted content directory."
)
@click.option("--pretty-name", "pretty_name", default=None,
              help="Display name (prettyname). Left out when not given.")
@click.option("--comment", default=None,
              help="The script's description (comment). Left out when not given.")
@click.option(
    "--tier",
    "model_tier",
    type=click.Choice(MODEL_TIERS),
    default=None,
    help="promptConfig.modelTier. Left out when not given, so the platform's "
         "default tier applies."
)
@click.option(
    "--max-output-tokens",
    "max_output_tokens",
    type=click.IntRange(min=1),
    default=None,
    help="promptConfig.maxOutputTokens. Left out when not given."
)
@click.option(
    "--web-search/--no-web-search",
    "web_search",
    default=False,
    help="promptConfig.webSearch (default: off)."
)
@click.option(
    "--input",
    "input_name",
    default=DEFAULT_INPUT_NAME,
    help=f"Name of the script's one input (default: {DEFAULT_INPUT_NAME})."
)
@click.option(
    "--input-description",
    "input_description",
    default=DEFAULT_INPUT_DESCRIPTION,
    help="Description of the input."
)
@click.option(
    "--input-required/--input-optional",
    "input_required",
    default=DEFAULT_INPUT_REQUIRED,
    help="Mark the input required or optional (default: required)."
)
@click.option(
    "--output-path",
    "output_path",
    default=None,
    help=f"Context path of the script's one output "
         f"(default: <name>.{DEFAULT_OUTPUT_LEAF})."
)
@click.option(
    "--output-description",
    "output_description",
    default=DEFAULT_OUTPUT_DESCRIPTION,
    help="Description of the output."
)
@click.option(
    "--fromversion",
    "from_version",
    default=PROMPT_FROM_VERSION,
    help=f"Platform version the script declares (default: {PROMPT_FROM_VERSION}, "
         f"not the {HOUSE_FROM_VERSION} other generated content declares)."
)
@click.option(
    "--config",
    "-c",
    default="spellbook.yaml",
    help="Path to configuration file."
)
def summon_prompt(pack_name, name, prompt_file, pretty_name, comment, model_tier,
                  max_output_tokens, web_search, input_name, input_description,
                  input_required, output_path, output_description, from_version,
                  config):
    """Create a prompt (LLM) script from prompt text.

    Reads the prompt from --prompt-file or from a pipe on stdin, as UTF-8,
    and writes Scripts/<name>/<name>.yml: a script marked `isllm: true`
    whose `userprompt` is the prompt, word for word. A prompt pasted at a
    terminal is refused: the terminal passes at most 4095 bytes of one line
    (1023 on macOS) and drops the rest without a sign.

    The prompt is copied, not changed. Line endings become LF, a leading
    byte-order mark and trailing line breaks are dropped; blank lines,
    indentation, trailing spaces and tabs are kept. The file is read back
    before it is written, and a prompt that would not read back exactly as
    given is refused - for example one holding U+2028, which YAML reads as a
    line break. A [WARN] names the first line demisto-sdk itself will change
    on upload: it quotes a bare '=' after 'simple:', and turns 'Cortex XSOAR'
    and a version after it into 'Cortex'.

    The script runs on the platform marketplace only, takes one input (issue,
    required, by default) and has exactly one output. No README is
    written: demisto-sdk's RM103 fails a prompt script that has one. It
    declares fromversion 8.15.0 unless --fromversion says otherwise, and a
    [WARN] says when that is higher than the rest of the pack: a tenant older
    than it will not get the prompt.

    Re-running over a prompt script replaces it. A name taken by a code
    script, or differing from an existing script folder only in case, is
    refused before anything is written.

    \b
    Example:
      cat prompt.txt | spellbook summon prompt MyPack --name TriagePrompt
      spellbook summon prompt MyPack --name TriagePrompt --prompt-file prompt.txt
    """
    check_environment(config)
    builder = PackBuilder(config)
    builder.validate_pack_exists(pack_name)

    click.echo(f"Spellbook v{__version__}")
    click.echo("")
    click.echo(f"Summoning prompt script into {pack_name}...")

    if prompt_file:
        prompt_path = Path(prompt_file)
        if not prompt_path.is_file():
            click.echo(f"[ERROR] Prompt file not found: {prompt_file}")
            click.echo("")
            click.echo("  In Docker the file must be inside the mounted content")
            click.echo("  directory; give its path relative to that directory.")
            click.echo("")
            sys.exit(1)
        try:
            prompt_text = prompt_path.read_text(encoding="utf-8")
        except UnicodeDecodeError as e:
            click.echo(f"[ERROR] Prompt file is not UTF-8 text: {prompt_file} ({e.reason} "
                       f"at byte {e.start})")
            sys.exit(1)
        except OSError as e:
            click.echo(f"[ERROR] Cannot read prompt file {prompt_file}: {e.strerror or e}")
            sys.exit(1)
    else:
        if sys.stdin.isatty():
            refuse_a_pasted_prompt()
        prompt_text = read_stdin_or_exit(
            "prompt text",
            "cat prompt.txt | docker run -i --rm -v \"$PWD\":/content \\\n"
            "      ghcr.io/gocortexio/spellbook summon prompt MyPack --name TriagePrompt",
            paste=False,
            strict_utf8=True,
        )

    importer = PromptScriptImporter(builder.packs_dir)

    try:
        result = importer.import_prompt(
            prompt_text,
            pack_name,
            name,
            pretty_name=pretty_name,
            comment=comment,
            model_tier=model_tier,
            max_output_tokens=max_output_tokens,
            web_search=web_search,
            input_name=input_name,
            input_description=input_description,
            input_required=input_required,
            output_path=output_path,
            output_description=output_description,
            from_version=from_version,
        )
    except ValueError as e:
        click.echo(f"[ERROR] {e}")
        sys.exit(1)

    click.echo(
        f"[INFO] Prompt: {result['characters']} characters, {result['lines']} lines"
    )
    click.echo(f"[INFO] Package: Scripts/{result['name']}")
    click.echo("")

    for file_result in result["files"]:
        location = f"Scripts/{result['name']}/{file_result['filename']}"
        if file_result["overwritten"]:
            click.echo(f"[WARN] Overwrote: {location}")
        else:
            click.echo(f"[OK] Created: {location}")

    for warning in result["warnings"]:
        click.echo(f"[WARN] {warning}")

    click.echo("")
    click.echo(f"[OK] Summoned prompt script to {pack_name}")


@summon.command("template")
@click.argument("template_name", required=False, default=None)
@click.argument("pack_name", required=False, default=None)
@click.option(
    "--set",
    "token_values",
    multiple=True,
    help="Set a token value (KEY=VALUE). Repeatable."
)
@click.option(
    "--list", "list_mode",
    is_flag=True,
    default=False,
    help="List available templates and their required tokens."
)
@click.option(
    "--config",
    "-c",
    default="spellbook.yaml",
    help="Path to configuration file."
)
def summon_template(template_name, pack_name, token_values, list_mode, config):
    """Generate content from a template.

    Renders a template with the provided token values and writes the
    result to the target pack. Templates can produce multiple content
    types (Playbooks, Triggers, Jobs, etc.).

    \b
    Usage:
        spellbook summon template intel_retrohunt MyPack \\
            --set DATASET=microsoft_windows_raw \\
            --set MATCH_FIELD=dest_ip \\
            --set LOOKBACK=30d

    \b
    List available templates:
        spellbook summon template --list

    \b
    Interactive mode (prompts for missing tokens):
        spellbook summon template intel_retrohunt MyPack
    """
    click.echo(f"Spellbook v{__version__}")
    click.echo("")

    config_path = Path(config)
    templates_dir = config_path.parent / "templates"

    if list_mode:
        if not templates_dir.is_dir():
            click.echo("[INFO] No templates directory found")
            click.echo("")
            click.echo("  Templates are created during 'spellbook init'.")
            click.echo("  You can also create a templates/ directory manually.")
            click.echo("")
            return

        templates = list_templates(templates_dir)
        if not templates:
            click.echo("[INFO] No templates found")
            return

        click.echo("Available templates:")
        click.echo("")
        for tmpl in templates:
            click.echo(f"  {tmpl['name']}")
            if tmpl.get("content_types"):
                click.echo(f"    Content types: {', '.join(tmpl['content_types'])}")
            if tmpl["tokens"]:
                click.echo("    Tokens:")
                for token in tmpl["tokens"]:
                    click.echo(f"      %%{token}%%")
            else:
                click.echo("    (no tokens required)")
            click.echo("")
        return

    if not template_name:
        click.echo("[ERROR] Template name is required")
        click.echo("")
        click.echo("  Usage: spellbook summon template <template> <pack> --set KEY=VALUE")
        click.echo("  List:  spellbook summon template --list")
        click.echo("")
        sys.exit(1)

    if not pack_name:
        click.echo("[ERROR] Pack name is required")
        click.echo("")
        click.echo(f"  Usage: spellbook summon template {template_name} <pack> --set KEY=VALUE")
        click.echo("")
        sys.exit(1)

    check_environment(config)
    builder = PackBuilder(config)
    builder.validate_pack_exists(pack_name)

    if not templates_dir.is_dir():
        click.echo("[ERROR] Templates directory not found")
        click.echo("")
        click.echo("  Expected: templates/")
        click.echo("  Templates are created during 'spellbook init'.")
        click.echo("")
        sys.exit(1)

    try:
        renderer = TemplateRenderer(template_name, templates_dir)
    except ValueError as e:
        click.echo(f"[ERROR] {e}")
        click.echo("")
        available = list_templates(templates_dir)
        if available:
            click.echo("  Available templates:")
            for tmpl in available:
                click.echo(f"    {tmpl['name']}")
        click.echo("")
        sys.exit(1)

    try:
        user_tokens = renderer.discover_tokens()
        auto_tokens = renderer.discover_auto_tokens()
    except ValueError as e:
        click.echo(f"[ERROR] {e}")
        sys.exit(1)

    auto_token_set = set(auto_tokens)

    values = {}
    for item in token_values:
        if "=" not in item:
            click.echo(f"[ERROR] Invalid --set format: {item} (expected KEY=VALUE)")
            sys.exit(1)
        key, val = item.split("=", 1)
        key = key.upper()
        if key in auto_token_set:
            click.echo(
                f"[ERROR] Cannot --set auto-derived token: {key} "
                f"(filled in automatically; use @@ sigil in templates)"
            )
            sys.exit(1)
        values[key] = val

    missing = [t for t in user_tokens if t not in values]

    if missing:
        click.echo(f"Template: {template_name}")
        click.echo("")
        for token in missing:
            prompt_text = f"  {token}"
            value = click.prompt(prompt_text)
            values[token] = value
        click.echo("")

    if "TEMPLATE_HASH" in auto_token_set:
        author = (builder.config.get("defaults") or {}).get("author", "")
        dataset = values.get("DATASET", "")
        lookback = values.get("LOOKBACK", "")
        hash_input = f"{author}:{dataset}:{lookback}"
        values["TEMPLATE_HASH"] = hashlib.sha1(
            hash_input.encode("utf-8")
        ).hexdigest()[:8]

    template_hash = values.get("TEMPLATE_HASH", "")
    for token in auto_tokens:
        if TASK_UUID_PATTERN.match(token) and token not in values:
            task_index = token[len("TASK_UUID_"):]
            uuid_seed = f"{template_hash}:{task_index}"
            values[token] = str(
                uuid.uuid5(uuid.NAMESPACE_OID, uuid_seed)
            )

    click.echo(f"Generating from template: {template_name}")
    click.echo(f"Target pack: {pack_name}")
    click.echo("")

    for token in user_tokens:
        click.echo(f"  {token} = {values[token]}")
    for token in auto_tokens:
        if token in values:
            click.echo(f"  {token} = {values[token]}")
    click.echo("")

    pack_path = builder.packs_dir / pack_name

    try:
        results = renderer.render(values, pack_path)
    except ValueError as e:
        click.echo(f"[ERROR] {e}")
        sys.exit(1)

    for result in results:
        if result.get("overwritten"):
            click.echo(f"[WARN] Overwrote: {result['content_type']}/{result['filename']}")
        else:
            click.echo(f"[OK] Created: {result['content_type']}/{result['filename']}")

    click.echo("")
    click.echo(f"[OK] Generated {len(results)} artefact(s) from {template_name}")


if __name__ == "__main__":
    cli()

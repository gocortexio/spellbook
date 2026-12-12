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
import errno
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import click

from spellbook import HOUSE_FROM_VERSION, PROMPT_FROM_VERSION, __version__, build_version
from spellbook.config import InvalidConfig
from spellbook.pack_builder import (
    EXCLUDED_PACKS,
    NO_ZIP,
    PackBuilder,
    TEMP_REPO_ORIGIN_URL,
    UnreadablePackMetadata,
    gitdir_unreachable_issue,
    remove_temporary_git_dir,
    sdk_environment,
    config_flag,
)
from spellbook.pack_template import PackAlreadyExists, PackTemplate, pack_name_problem
from spellbook.version_manager import VersionManager
from spellbook.instance import InstanceManager
from spellbook.xsiam_validator import (
    ValidationIssue,
    XSIAMValidator,
    check_modeling_rule_activation,
    check_modeling_schemas,
    render_issue,
)
from spellbook.tenant import (
    INSTALLED_READ_KINDS,
    NETWORK_PATH_RULES,
    check_base_url,
    check_credentials,
    credential_variables,
    describe_base_url,
    classify_upload_failure,
    describe_page_refusal,
    describe_sdk_connect_failure,
    describe_upload_failure,
    failed_upload_errors,
    installed_pack_version,
    probe_tenant,
    shown_url,
    verification_disabled,
)
from spellbook.upload_checks import (
    check_marketplace_drops,
    check_pack_files,
    check_pack_metadata,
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
    NO_CONTENT_FOLDER,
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


def config_issue(error: InvalidConfig, location: str, message: str) -> ValidationIssue:
    """An unusable spellbook.yaml as a finding, with why: and rule: lines.

    It printed only a fix: line, so a grep on "  rule:" could not find it.
    """
    return ValidationIssue(
        rule_name="config_invalid",
        severity="error",
        file_path=location,
        message=message,
        consequence="spellbook reads its settings from it, so nothing was run",
        remediation=error.fix,
    )


def check_environment(config_path: str, require_packs: bool = True,
                      stdin_example: str | None = None) -> bool:
    """Check that required files and directories exist.

    stdin_example is the piped Docker command a command that reads stdin
    gives, with its -i: the generic hint omitted it, and named no command.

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
            if stdin_example:
                click.echo(f"    {stdin_example}")
            else:
                click.echo('    docker run --rm -v "$PWD":/content \\')
                click.echo("      ghcr.io/gocortexio/spellbook <command>")
            click.echo("")
            click.echo("  Run this command from your content instance directory")
            click.echo("  (the folder containing spellbook.yaml and Packs/).")
        else:
            click.echo(f"  Check that the path '{config_path}' is correct.")
        click.echo("")
        sys.exit(1)

    # Read once here, so a file that is not YAML, holds a list, or points a
    # directory outside the instance is refused as a finding rather than as
    # the traceback each command's own PackBuilder raised.
    try:
        builder = PackBuilder(config_path)
    except InvalidConfig as error:
        click.echo("")
        for line in render_issue(config_issue(error, error.config_path, error.problem), "ERROR"):
            click.echo(line)
        click.echo("")
        sys.exit(1)

    if require_packs:
        if not builder.check_packs_dir_exists():
            # spellbook.yaml was found, so the mount is right: the instance
            # has no Packs/ yet, as a fresh clone has none (git keeps no
            # empty folder). The mount advice sent the user the wrong way.
            click.echo("")
            click.echo(f"[ERROR] Packs directory not found: {display_path(builder.packs_dir)}")
            click.echo("")
            if config_path == "spellbook.yaml":
                where = f"{config_file.name} is here but {builder.packs_dir.name}/ is not"
            else:
                # Not "here": -c named a configuration in another folder.
                where = (
                    f"{display_path(config_file)} exists but "
                    f"{display_path(builder.packs_dir)}/ does not"
                )
            click.echo(f"  {where}. create makes it:")
            click.echo("")
            click.echo('    docker run --rm -v "$PWD":/content \\')
            click.echo(f"      ghcr.io/gocortexio/spellbook create MyPack{config_flag(config_path)}")
            click.echo("")
            sys.exit(1)
    
    return True


# Where the image expects the user's folder, mounted with -v "$PWD":/content.
CONTENT_MOUNT = Path("/content")


def content_mount_missing(cwd: Path | None = None, mountinfo: str | None = None) -> bool:
    """True when running in /content with nothing of the host mounted there.

    Without -v, init and create wrote into the container's own /content,
    reported [OK], and lost everything when the container exited. A mount
    at /content or beneath it - CI mounts Packs/ and spellbook.yaml one by
    one - counts. Outside /content, as from a source checkout, this is
    never true.

    Args:
        cwd: The working directory; Path.cwd() when None.
        mountinfo: /proc/self/mountinfo's text; read when None.
    """
    try:
        if (cwd or Path.cwd()) != CONTENT_MOUNT:
            return False
        if mountinfo is None:
            mountinfo = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
    except OSError:
        return False
    for line in mountinfo.splitlines():
        fields = line.split()
        target = fields[4] if len(fields) > 4 else ""
        if target == str(CONTENT_MOUNT) or target.startswith(f"{CONTENT_MOUNT}/"):
            return False
    return True


def refuse_unmounted(command: str) -> None:
    """Refuse to write into an unmounted /content, which the container discards."""
    for line in render_issue(ValidationIssue(
        rule_name="content_not_mounted",
        severity="error",
        file_path=str(CONTENT_MOUNT),
        message="no folder from the host is mounted here",
        consequence=(
            f"what {command.split()[0]} writes would be lost when the container exits"
        ),
        remediation=(
            f'run it in the folder to work in, mounted: docker run --rm '
            f'-v "$PWD":/content ghcr.io/gocortexio/spellbook {command}'
        ),
    ), "ERROR"):
        click.echo(line)
    sys.exit(1)


def discover_sample_packs(builder: PackBuilder) -> list[str]:
    """Return built-in sample packs present in the instance.

    Sample packs (currently SamplePack) are excluded from discovery, so
    bulk operations skip them. They can still be built directly by name.
    """
    return [
        p for p in EXCLUDED_PACKS
        if (builder.packs_dir / p / "pack_metadata.json").exists()
    ]


def fail_no_packs(builder: PackBuilder, command: str = "build") -> None:
    """Report an instance with no discoverable packs and exit.

    Bulk commands must not succeed silently when nothing was found: in
    CI a missing volume mount would otherwise produce a green pipeline
    and an empty release. That exits 1.

    An instance holding only the sample pack, as init leaves it, is
    different: the mount is plainly there, and failing made the CI init
    writes red from its first push. That is an [INFO] and exits 0.

    Args:
        builder: The instance's PackBuilder.
        command: The single-pack command the sample can be run with by
            name, "build" or "validate".
    """
    sample_packs = discover_sample_packs(builder)
    if sample_packs:
        done = "built" if command == "build" else "validated"
        click.echo("")
        click.echo(
            f"[INFO] No packs to {command} in {display_path(builder.packs_dir)}: "
            f"{', '.join(sample_packs)} is example content, which bulk commands skip"
        )
        flag = config_flag(builder.config_path)
        click.echo(
            f"  Sample packs can be {done} directly by name, e.g. "
            f"spellbook {command} {sample_packs[0]}{flag}. To create your own pack:"
        )
        click.echo("")
        click.echo('    docker run --rm -v "$PWD":/content \\')
        click.echo(f"      ghcr.io/gocortexio/spellbook create MyPack{flag}")
        click.echo("")
        sys.exit(0)
    click.echo("")
    click.echo(f"[ERROR] No packs found in {display_path(builder.packs_dir)}")
    click.echo("")
    click.echo("  When using Docker, ensure you mount the content directory:")
    click.echo("")
    click.echo('    docker run --rm -v "$PWD":/content \\')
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
    credential_issues = check_base_url() + check_credentials()
    for issue in credential_issues:
        for line in render_issue(issue, label):
            click.echo(line)
    if credential_issues:
        return "failed"

    # Said before the unverified call, not after it, and for
    # DEMISTO_VERIFY_SSL=false as well as --insecure.
    disabled_by = verification_disabled(insecure)
    if disabled_by:
        click.echo(f"[WARN] Certificate validation: disabled ({disabled_by})")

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


def upload_variables() -> list[tuple[str, str, str | None]]:
    """The three settings upload needs: (name, the variable supplying it, value).

    demisto_client sends DEMISTO_ADVANCED_API_KEY and DEMISTO_API_KEY_ID in
    preference to DEMISTO_API_KEY and XSIAM_AUTH_ID, so either of a pair
    supplies it. upload required DEMISTO_API_KEY and XSIAM_AUTH_ID by name
    while check-init accepted the others, so `check-init && upload` passed
    its first step and refused at its second; both read this now.
    """
    key_var, auth_var = credential_variables()
    auth_var = auth_var or "XSIAM_AUTH_ID"
    return [
        ("DEMISTO_BASE_URL", "DEMISTO_BASE_URL", os.environ.get("DEMISTO_BASE_URL")),
        ("DEMISTO_API_KEY", key_var, os.environ.get(key_var)),
        ("XSIAM_AUTH_ID", auth_var, os.environ.get(auth_var)),
    ]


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
) -> int:
    """Run non-blocking XSIAM validation on a pack and display results.

    Output uses grepable format. Does not block the calling operation, but
    returns how many errors it found, so build and upload can say they went
    ahead despite them (despite_findings).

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

    Returns:
        The number of errors, which fail validate.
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
    return sum(1 for issue in issues if issue.severity == "error")


def despite_findings(pack_name: str, errors: int, done: str, config: str) -> str:
    """The line build and upload end a pack on when its own checks found errors.

    Those checks do not block build or upload, by design, but their [ERROR]
    lines and a closing [OK] read as a contradiction - validate fails the
    same pack - so this says the pack went ahead anyway, and how to see why
    validate would not.
    """
    noun = "finding that fails" if errors == 1 else "findings that fail"
    return (
        f"[WARN] {pack_name}: {done} despite {errors} {noun} validate - "
        f"run: {validate_command(pack_name, config)}"
    )


def build_checks(packs_dir: Path, config: str):
    """spellbook's own checks as build runs them, under each pack's banner.

    build --all printed every pack's findings before the first banner, so
    none sat with its pack. Returns what build_pack calls with a pack's name:
    it prints the findings and returns the despite_findings line to end the
    pack on once it is built, or None.
    """
    def check(pack_name: str) -> str | None:
        errors = run_xsiam_validation(packs_dir, pack_name, config=config)
        return despite_findings(pack_name, errors, "built", config) if errors else None
    return check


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


def scratch_console_log() -> Path | None:
    """Make a temporary file for an upload's console output, or None.

    For an upload whose log folder cannot be created: the output is read back
    from it to explain a failure, and the caller removes it afterwards.
    """
    try:
        handle, name = tempfile.mkstemp(prefix="spellbook-upload-", suffix=".log")
    except OSError:
        return None
    os.close(handle)
    return Path(name)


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
    progress. Nor after a 401 on the upload itself, which installed nothing.

    With no row for the pack, demisto-sdk stopped before its summary: a
    crash on a refusal that is a firewall's or proxy's page, or its own first
    call to the tenant failing moments after upload's check passed, is named
    instead. Prints nothing for any other failure, or when there is no log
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
    if error is None:
        # No row for the pack: demisto-sdk stopped before its summary.
        issue = (describe_page_refusal(output, pack_name)
                 or describe_sdk_connect_failure(output, pack_name))
        if issue is not None:
            click.echo("")
            for line in render_issue(issue, "ERROR"):
                click.echo(line)
        return
    kind = classify_upload_failure(error)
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
    elif installed == "":
        click.echo(
            f"[INFO] {pack_name}: the tenant lists the pack as installed, without a "
            f"version; that cannot show whether an install is still running"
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


def refuse_unbumpable_version(pack_name: str, raw_version, config: str = "spellbook.yaml") -> None:
    """Refuse to bump a currentVersion that is not X.Y.Z, and exit.

    Nothing has been written when this runs. The set-version example pads a
    short numeric version ("2.1" becomes 2.1.0), the reading most likely
    meant; anything else gets the X.Y.Z placeholder.
    """
    parts = normalise_version(str(raw_version)).split(".")
    if 0 < len(parts) < 3 and all(part.isdigit() for part in parts):
        example = ".".join(parts + ["0"] * (3 - len(parts)))
    else:
        example = "X.Y.Z"
    click.echo(
        f"[ERROR] {pack_name}: pack_metadata.json's currentVersion "
        f"{json.dumps(raw_version)} is not X.Y.Z, so it cannot be bumped"
    )
    click.echo("")
    click.echo("  No files were changed. Set the version you mean, then bump from there:")
    click.echo("")
    click.echo(f"    spellbook set-version {pack_name} {example}{config_flag(config)}")
    click.echo("")
    sys.exit(1)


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
                       strict_utf8: bool = False,
                       file_example: str | None = None) -> str:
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
        file_example: A complete invocation that reads the input from a file
            instead, for a command that takes one (summon prompt's
            --prompt-file). Named first when nothing is received.

    Returns:
        The content read from stdin.
    """
    # Paste instructions only where a paste can happen: at a terminal. A pipe
    # or a file on stdin was told to paste and press Ctrl+D too.
    if paste and sys.stdin.isatty():
        click.echo(f"Reading from stdin (paste {kind}, then {STDIN_EOF_HINT} to finish)")
    elif paste:
        click.echo(f"Reading {kind} from stdin")
    else:
        click.echo(f"Reading the {kind} from stdin")
    click.echo("")

    try:
        content = _read_stdin(strict_utf8)
    except KeyboardInterrupt:
        # 130, as a shell gives a command stopped by Ctrl+C: exiting 0 let
        # "summon ... && build" carry on as if the summon had happened.
        click.echo("")
        click.echo("[INFO] Cancelled - nothing was written")
        sys.exit(130)
    except UnicodeDecodeError as e:
        click.echo(f"[ERROR] stdin is not UTF-8 text ({where_not_utf8(e)})")
        click.echo("")
        click.echo(f"  Save the {kind} as UTF-8 and pipe it in again:")
        click.echo(f"    {example}")
        click.echo("")
        sys.exit(1)

    # A leading byte-order mark marks the encoding; it is no text.
    if content.lstrip("\ufeff").strip():
        if sys.stdin.isatty():
            _warn_about_cut_lines(content, kind, example)
        return content

    click.echo(f"[ERROR] No {kind} received")
    click.echo("")
    if not sys.stdin.isatty():
        if content:
            # Something arrived, so -i was given: only its content is at fault.
            click.echo("  stdin delivered only blank lines: the input that was")
            click.echo(f"  piped in holds no {kind}.")
        else:
            click.echo("  stdin is not a terminal and delivered nothing. Either the")
            click.echo("  container was started without -i, so it read end-of-file")
            click.echo("  immediately, or the input that was piped in is empty.")
        click.echo("")
        if file_example:
            click.echo("  Keep it in a file inside the content directory and pass")
            click.echo("  --prompt-file:")
            click.echo(f"    {file_example}")
            click.echo("")
            click.echo("  or pipe it in with -i:")
        elif content:
            click.echo(f"  Pipe in a file that holds the {kind}:")
        else:
            click.echo("  To pipe a file in, add -i:")
        click.echo(f"    {example}")
        if paste:
            # The command is the one in the pipe example, not a placeholder.
            _, image, command = example.partition("ghcr.io/gocortexio/spellbook ")
            click.echo("")
            click.echo("  To paste interactively, add -it and run without a pipe:")
            click.echo("    docker run -it --rm -v \"$PWD\":/content \\")
            click.echo(f"      ghcr.io/gocortexio/spellbook {command if image else '<command>'}")
    else:
        click.echo(f"  Paste the {kind} and press {STDIN_EOF_HINT}, or pipe it in:")
        click.echo(f"    {example}")
    click.echo("")
    sys.exit(1)


def where_not_utf8(error: UnicodeDecodeError) -> str:
    """Name where text stopped being UTF-8: its line, and its byte on that line.

    Both counted from 1, as an editor counts them. The codec's own reason
    ("invalid continuation byte") describes the encoding, not the text, and its
    offset counted from 0 across the whole input.
    """
    data = error.object
    line = data.count(b"\n", 0, error.start) + 1
    byte = error.start - (data.rfind(b"\n", 0, error.start) + 1) + 1
    return f"line {line}, byte {byte}"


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


def metadata_error_shown(error: Exception) -> str:
    """An unreadable pack_metadata.json's message, its path named from here.

    The message opens with the file's path; named from the content
    directory, not as /content/..., a path only the container has.
    """
    path, separator, reason = str(error).partition(": ")
    return f"{display_path(Path(path))}{separator}{reason}" if separator else str(error)


def abort_on_unreadable_metadata(error: Exception) -> None:
    """Turn an unreadable pack_metadata.json into a refusal, not a traceback.

    Every command that reaches this was about to WRITE. Refusing is the whole
    point: the previous behaviour substituted a synthetic stub and overwrote the
    real file with it.
    """
    click.echo("")
    click.echo(f"[ERROR] {metadata_error_shown(error)}")
    click.echo("")
    click.echo("  Refusing to continue: a command that cannot read this file")
    click.echo("  cannot safely write it, and writing would replace the pack's")
    click.echo("  metadata with a near-empty stub.")
    click.echo("")
    click.echo("  Fix the JSON, then run the command again.")
    click.echo("")
    sys.exit(1)


def running_in_container() -> bool:
    """Whether spellbook runs in a container, as the image runs it."""
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def _inside_cwd(path: Path) -> bool:
    """Whether the path is in the working directory - in Docker, the mount."""
    try:
        path.resolve().relative_to(Path.cwd().resolve())
    except (OSError, ValueError):
        return False
    return True


def _refusing_path(error: OSError) -> Path | None:
    """The file or folder whose permissions refused the access.

    A path that exists refused it with its own bits: a file opened for
    writing, or a folder listed. One not there yet was refused by its folder.
    One that cannot even be looked at sits in a folder that may not be
    searched, and the nearest folder that can be looked at is that one.
    """
    if not error.filename:
        return None
    path = Path(error.filename)
    try:
        path.stat()
        return path
    except FileNotFoundError:
        return path.parent
    except OSError:
        pass
    for parent in path.parents:
        try:
            parent.stat()
            return parent
        except OSError:
            continue
    return None


def explain_os_error(error: OSError, access: str = "write") -> None:
    """Say why a file could not be read or written, and how to fix it.

    The image runs as uid 1000 (USER spellbook). A mounted folder owned by
    another uid - a CI runner's checkout is uid 1001, as README_CICD.md says -
    cannot be written by it, and that used to surface as a raw PermissionError
    traceback, or as "[Errno 13] ..." once per rule.

    The advice names what refused - a file opened for writing is refused by
    its own bits, not its folder's - and fits who owns it: running as the
    owner cannot help when spellbook already runs as the owner, and a path
    outside the mounted folder is the image's own, which no --user reaches.
    For that one nothing is said here; the caller says where the file has
    to be.
    """
    if error.errno == errno.EROFS:
        click.echo("  The folder is mounted read-only: mount it without :ro.")
        return
    if error.errno not in (errno.EACCES, errno.EPERM):
        return
    refusing = _refusing_path(error)
    in_container = running_in_container()
    if refusing is not None and in_container and not _inside_cwd(refusing):
        return
    try:
        is_file = refusing is not None and refusing.is_file()
        owner = refusing.stat().st_uid if refusing is not None else None
    except OSError:
        is_file, owner = False, None
    kind = "file" if is_file else "folder"
    where = display_path(refusing) if refusing is not None else f"this {kind}"
    allowed = "readable" if access == "read" else "writable"
    uid = os.getuid() if hasattr(os, "getuid") else None
    if uid is not None and owner == uid:
        mode = "u+rwx" if kind == "folder" else ("u+r" if access == "read" else "u+w")
        click.echo(f"  {where} belongs to uid {uid}, the user spellbook runs as, but is not {allowed}.")
        click.echo(f"  Make it {allowed}: chmod {mode} {where}")
    elif uid is not None and in_container:
        click.echo(f"  The container runs as uid {uid}, which {where} does not allow.")
        click.echo(f"  Run it as the {kind}'s owner (docker run --user \"$(id -u):$(id -g)\" ...),")
        click.echo(f"  or make the {kind} {allowed} by uid {uid}.")
    elif uid is not None:
        click.echo(f"  This user (uid {uid}) is not allowed there: run as the")
        click.echo(f"  {kind}'s owner, or change its permissions.")
    else:
        click.echo(f"  {where} is not {allowed} by this user: change its permissions.")


def abort_on_os_error(error: OSError, verb: str, written: str) -> None:
    """Turn an OSError into one [ERROR] naming the path, then exit 1.

    Args:
        error: What open, mkdir or stat raised.
        verb: What was being done to the path: read, write or create.
        written: Whether anything was written, said as a sentence.
    """
    path = display_path(Path(error.filename)) if error.filename else "a file"
    click.echo(f"[ERROR] Cannot {verb} {path}: {error.strerror or error}")
    click.echo("")
    explain_os_error(error, "read" if verb == "read" else "write")
    click.echo(f"  {written}")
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
                # It blamed a mounted gitconfig, which cannot cause this: the
                # image sets safe.directory in the SYSTEM config, and a
                # mounted global one adds to that rather than replacing it.
                click.echo("  Outside Docker, mark it safe as git says above. The image")
                click.echo("  already marks every path safe in its system gitconfig, so in")
                click.echo("  Docker this means that file was not read (GIT_CONFIG_NOSYSTEM")
                click.echo("  or GIT_CONFIG_SYSTEM is set). Unset it, or add the setting for")
                click.echo("  this run:")
                click.echo("")
                click.echo("    -e GIT_CONFIG_COUNT=1 \\")
                click.echo("    -e GIT_CONFIG_KEY_0=safe.directory \\")
                click.echo("    -e GIT_CONFIG_VALUE_0='*'")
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


def check_git_identity(
    command_name: str = "bump-version", pack_name: str = "MyPack", new_version: str | None = None,
    options: str = "--tag",
) -> bool:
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
        new_version: The version set-version was given, which its example
            needs: without it the command copied from the hint is a usage
            error.
        options: The options the example repeats, --tag among them
            (tag_options). With --tag alone, the copied command lost the
            bump level and -m, so it bumped the wrong level or was refused
            for its placeholder release note.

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
    click.echo('    -v "$PWD":/content \\')
    click.echo("    -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \\")
    arguments = f"{pack_name} {new_version}" if new_version else pack_name
    click.echo(f"    ghcr.io/gocortexio/spellbook {command_name} {arguments} {options}")
    click.echo("")
    sys.exit(1)


def tag_options(level: str, message: str | None, config: str) -> str:
    """The options a --tag hint repeats: the bump level, --tag, the -m given
    (or a placeholder to replace, since --tag refuses to commit the
    placeholder release note) and a configuration other than the default."""
    words = [level] if level else []
    words += ["--tag", "-m", shlex.quote(message) if message else '"What changed"']
    if config != "spellbook.yaml":
        words += ["-c", shlex.quote(config)]
    return " ".join(words)


def release_note_file(pack_path: Path, version: str) -> Path:
    """The release note a version's notes are written to, existing or not."""
    return pack_path / "ReleaseNotes" / (version.replace(".", "_") + ".md")


# The bullet create_release_notes writes when it has no message to write.
RELEASE_NOTE_PLACEHOLDER = "- (Describe the changes in this version.)"


def refuse_placeholder_release_note(
    pack_name: str, version: str, pack_path: Path, message: str | None, example: str
) -> None:
    """Refuse a --tag release whose release note would be the placeholder.

    --tag commits the release note as it stands and tags that commit. Without
    -m the note was the placeholder, so the tagged release carried "(Describe
    the changes in this version.)" while the same run said to update it -
    which by then meant amending a commit and moving a tag. -m fills only a
    note that does not exist yet, so an existing placeholder is refused too.
    Runs before anything is written.
    """
    note = release_note_file(pack_path, version)
    shown = f"ReleaseNotes/{note.name}"
    if note.exists():
        try:
            if RELEASE_NOTE_PLACEHOLDER not in note.read_text(encoding="utf-8"):
                return
        except (OSError, UnicodeDecodeError):
            return
        click.echo(
            f"[ERROR] {pack_name}: {shown} still holds the placeholder, and --tag "
            f"would commit and tag it"
        )
        click.echo("")
        click.echo("  No files were changed. Write the changes into it, then run the")
        click.echo("  command again; -m does not replace an existing note.")
        click.echo("")
        sys.exit(1)
    if message:
        return
    click.echo(
        f"[ERROR] {pack_name}: --tag without -m would commit and tag a placeholder "
        f"release note"
    )
    click.echo("")
    click.echo("  No files were changed. Give the release note with -m:")
    click.echo("")
    click.echo(f"    {example}")
    click.echo("")
    click.echo(f"  or write {shown} first and run the command again.")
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
            metadata = json.loads((pack_path / "pack_metadata.json").read_text(encoding="utf-8-sig"))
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
            release_content = f"## {display_name}\n\n{RELEASE_NOTE_PLACEHOLDER}\n"
            with open(release_notes_path, "w", encoding="utf-8") as f:
                f.write(release_content)
            click.echo(f"[OK] Created release notes: ReleaseNotes/{version_filename}")
            click.echo("")
            click.echo("[INFO] Remember to update the release notes with your changes:")
            click.echo(f"       {display_path(release_notes_path)}")
            click.echo("       For changes to particular items, list them under a content")
            click.echo("       type instead: `#### Correlation Rules` then `##### <rule name>`.")
    else:
        # Kept without a word, a hand-written note for the version looked
        # as if the bump had ignored it, or as if it had been replaced.
        click.echo(f"[INFO] Kept the existing release notes: ReleaseNotes/{version_filename}")

    return release_notes_path


def update_version_history(pack_name: str, pack_path: Path, version: str, commit_message: str) -> bool:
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

    Returns:
        True when README.md was written, False when it was skipped.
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
    return True


def refuse_existing_tag(pack_name: str, version: str) -> None:
    """Refuse a --tag release whose tag already exists, before anything is written.

    git refused the tag only after the version, release note and README
    history were written and committed, so a second untagged commit carried
    a second history entry while the tag stayed on the old commit.
    """
    tag_name = f"{pack_name}-v{version}"
    try:
        found = subprocess.run(
            ["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag_name}"],
            capture_output=True, text=True,
        ).returncode == 0
    except FileNotFoundError:
        return
    if not found:
        return
    click.echo(f"[ERROR] {pack_name}: tag {tag_name} already exists")
    click.echo("")
    click.echo("  No files were changed. Choose a new version, or, if the tag was")
    click.echo("  never pushed, delete it first:")
    click.echo("")
    click.echo(f"    git tag -d {tag_name}")
    click.echo("")
    sys.exit(1)


def report_tag_failure(
    pack_name: str, tag_name: str, commit_message: str, pack_path: Path,
    step: str, detail: str, written: list[Path],
) -> None:
    """Name a failed git step of --tag, what was written, and the way out."""
    reason = detail.splitlines()[0] if detail else "git exited non-zero"
    where = display_path(pack_path)
    files = ", ".join(display_path(path) for path in written) or where
    click.echo("")
    if step == "tag":
        click.echo(f"[ERROR] {pack_name}: committed, but git could not create tag {tag_name}: {reason}")
        click.echo("")
        click.echo("  Fix what git reported, then tag the commit by hand:")
        click.echo("")
        click.echo(f"    git tag {tag_name}")
        click.echo("")
        return
    click.echo(
        f"[ERROR] {pack_name}: git could not {step} the release, so nothing was "
        f"committed or tagged: {reason}"
    )
    click.echo("")
    click.echo(f"  Written and left uncommitted: {files}")
    click.echo("")
    click.echo("  Fix what git reported, then commit and tag by hand:")
    click.echo("")
    # Quoted for the shell it is pasted into: json.dumps wrapped it in double
    # quotes, where $ and backticks expand, and escaped a non-ASCII letter.
    click.echo(
        f"    git add {shlex.quote(where)} && git commit -m {shlex.quote(commit_message)} "
        f"&& git tag {tag_name}"
    )
    click.echo("")
    click.echo("  Or undo the writes: restore the changed files from git")
    click.echo("  (git checkout HEAD -- <file>) and delete a new release note.")
    click.echo("")


def create_pack_tag(
    pack_name: str, version: str, pack_path: Path, command_name: str = "bump-version",
    message: str | None = None, written: list[Path] | None = None,
) -> bool:
    """
    Stage all files in pack directory, commit, and create a Git tag.

    A git failure exits 1 with an [ERROR] that names what this run wrote and
    how to finish or undo it. It was a [WARN] and exit 0, which left a
    bumped, uncommitted pack behind a line that said only "Failed to create
    Git tag" - even when it was `git add` that failed.

    Args:
        pack_name: Name of the pack.
        version: Version string (without 'v' prefix).
        pack_path: Path to the pack directory.
        command_name: Name of command for error messages.
        message: Optional custom commit message. If not provided, uses default format.
        written: The files this run wrote, for the failure message.

    Returns:
        True if successful; a git failure exits.
    """
    # Callers preflight this before writing anything; repeated here so the
    # helper stays safe to call on its own.
    check_git_identity(command_name, pack_name)

    tag_name = f"{pack_name}-v{version}"
    commit_message = message if message else f"{pack_name} v{version}"
    step = "stage"
    try:
        subprocess.run(
            ["git", "add", str(pack_path)],
            capture_output=True,
            text=True,
            check=True
        )
        step = "commit"
        subprocess.run(
            ["git", "commit", "-m", commit_message],
            capture_output=True,
            text=True,
            check=True
        )
        click.echo(f"[OK] Committed: {commit_message}")
        step = "tag"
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
        report_tag_failure(
            pack_name, tag_name, commit_message, pack_path, step,
            (e.stderr or e.stdout or "").strip(), written or [],
        )
        sys.exit(1)
    except FileNotFoundError:
        click.echo("[WARN] Git not found, skipping tag creation")
        return False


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
        click.echo("  GoCortex Spellbook")
        click.echo("  Cortex Platform Content Pack Builder")
        click.echo("")
        # The build stamp --version shows, so the two agree on what is running.
        click.echo(f"  spellbook-version: {build_version()}")
        click.echo(f"  demisto-sdk-version: {versions['demisto_sdk']} {versions['demisto_sdk_note']}")
        click.echo(f"  python-version: {versions['python']}")
        click.echo("")
        click.echo("  Run 'spellbook --help' for available commands.")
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
    help="Skip the GitHub Actions and GitLab CI files."
)
def init(instance_name, author, description, no_ci):
    """Initialise a new content instance.

    Creates a new folder holding spellbook.yaml, Packs/ with SamplePack, and
    GitHub Actions and GitLab CI files. Run git init in it afterwards. The
    instance is independent from Spellbook and can be pushed to your own
    repository.
    """
    click.echo(f"Spellbook v{__version__}")
    click.echo("")
    if content_mount_missing():
        refuse_unmounted(f"init {instance_name}")
    manager = InstanceManager()
    try:
        instance_path = manager.create_instance(
            instance_name,
            author=author,
            description=description,
            include_ci=not no_ci
        )
        click.echo(f"[OK] Created instance: {display_path(instance_path)}")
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
        click.echo("Then create your first pack in Packs/ and build it (a zip in artifacts/):")
        click.echo('  docker run --rm -v "$PWD":/content ghcr.io/gocortexio/spellbook create MyPack')
        click.echo('  docker run --rm -v "$PWD":/content ghcr.io/gocortexio/spellbook build MyPack')
    except (FileExistsError, ValueError) as e:
        click.echo(f"[ERROR] {e}")
        sys.exit(1)


@cli.command()
def list_instances():
    """List all content instances."""
    manager = InstanceManager()
    instances = manager.list_instances()

    if not instances:
        # It scans sub-folders only, so run inside an instance - as README's
        # command table had it - it found nothing and suggested nesting one.
        if Path("spellbook.yaml").is_file():
            click.echo(
                "No instances found here (this folder is itself an instance; "
                "run list-instances from its parent)."
            )
            return
        click.echo("No instances found.")
        click.echo('Create one with: docker run --rm -v "$PWD":/content ghcr.io/gocortexio/spellbook init <name>')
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
                click.echo(f"  {pack}: [ERROR] {metadata_error_shown(error)}")
                continue
            version = metadata.get("currentVersion") or "unknown"
            # null, or a non-string, is not a description to cut short.
            description = metadata.get("description")
            description = description if isinstance(description, str) else ""
            click.echo(f"  - {pack} (v{version})")
            if description:
                shown = description if len(description) <= 50 else f"{description[:50]}..."
                click.echo(f"    {shown}")
    else:
        click.echo("No packs found.")

    if sample_packs:
        click.echo("")
        click.echo("Sample pack(s), excluded from bulk build and validation:\n")
        for pack in sample_packs:
            click.echo(f"  - {pack} (build directly with: spellbook build {pack})")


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
         "set up, demisto-sdk's known chatter (such as its repeated \"Could not "
         "get repository properties\" line), and its pull-request summary when "
         "it passed. Also SPELLBOOK_VERBOSE=1."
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
    # A name given with --all was ignored, and every pack was built.
    if pack_name and build_all:
        click.echo("[ERROR] Give a pack name or --all, not both")
        sys.exit(1)
    check_environment(config)
    builder = PackBuilder(config)

    if build_all:
        packs = builder.discover_packs()
        if not packs:
            fail_no_packs(builder)
        results = builder.build_all_packs(
            validate=validate, verbose=verbose,
            pack_checks=build_checks(builder.packs_dir, config) if validate else None,
        )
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
        result = builder.build_pack(
            pack_name, validate=validate, verbose=verbose,
            pack_checks=build_checks(builder.packs_dir, config) if validate else None,
        )
        if result is NO_ZIP:
            pass  # build_pack has said it built the pack without a zip
        elif result:
            click.echo(f"\nBuild successful: {display_path(result)}")
        else:
            # build_pack has said why, in a [FAIL] line.
            sys.exit(1)
    else:
        click.echo("[ERROR] Give a pack name, or --all to build every pack")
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
         "set up, demisto-sdk's known chatter (such as its repeated \"Could not "
         "get repository properties\" line), and its pull-request summary when "
         "it passed. Also SPELLBOOK_VERBOSE=1."
)
def validate(pack_name, config, as_json, verbose):
    """Validate one pack with demisto-sdk and XSIAM checks.

    It runs ruff lint and format, the pack's unit tests (this runs its test
    code), demisto-sdk, and spellbook's own checks.
    """
    if as_json:
        # A refusal before validation starts - no configuration, no such
        # pack - printed prose on stdout, where a caller parsing it found no
        # JSON at all. The prose goes to stderr with the rest, and stdout
        # still carries one document.
        refusal = io.StringIO()
        try:
            with contextlib.redirect_stdout(refusal):
                check_environment(config)
                builder = PackBuilder(config)
                builder.validate_pack_exists(pack_name)
        except SystemExit:
            click.echo(refusal.getvalue(), nl=False, err=True)
            click.echo(json.dumps(not_started_document(pack_name, refusal.getvalue()), indent=2))
            sys.exit(1)
        click.echo(refusal.getvalue(), nl=False, err=True)
    else:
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
        skipped_stages = list(builder.last_skipped_stages)
        click.echo(json.dumps({
            "pack": pack_name,
            "passed": passed,
            # demisto-sdk's own verdict, as the name says. It was the whole
            # of validate_pack, so a lint failure read as an SDK failure.
            # Not a pass when validation.enabled: false meant it never ran.
            "sdk_passed": "demisto-sdk" not in failed_stages + skipped_stages,
            "failed_stages": failed_stages,
            "skipped_stages": skipped_stages,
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

    if passed and builder.last_skipped_stages:
        # validation.enabled: false - nothing but spellbook's own checks ran.
        click.echo(
            "[WARN] Validation incomplete: spellbook's own checks passed; "
            "demisto-sdk, lint and unit tests did not run"
        )
    elif passed:
        click.echo("[PASS] Validation passed")
    else:
        click.echo("[FAIL] Validation failed")
        sys.exit(1)


def not_started_document(pack_name: str, refusal: str) -> dict:
    """validate --json's document for a run refused before anything was checked.

    The refusal's [ERROR] line is the finding's message, and the lines after
    it, which say what to do, its fix, one per line: joined with spaces,
    a docker run example ran on into the sentence after it. failed_stages
    is ["setup"], and sdk_passed is false: demisto-sdk never ran.
    """
    lines = [line.strip() for line in refusal.splitlines()]
    lines = [line for line in lines if line]
    first = next((line for line in lines if line.startswith("[ERROR] ")), "")
    issue = ValidationIssue(
        rule_name="validate_not_started",
        severity="error",
        file_path=pack_name,
        message=first.removeprefix("[ERROR] ") or "validate could not start",
        consequence="validate stopped before checking anything, so the pack is unvalidated",
        remediation="\n".join(line for line in lines if line != first) or "see stderr",
    )
    return {
        "pack": pack_name,
        "passed": False,
        "sdk_passed": False,
        "failed_stages": ["setup"],
        # The same keys as every other validate --json document, so a caller
        # reading skipped_stages does not fail on a refusal alone.
        "skipped_stages": [],
        "issue_count": 1,
        "error_count": 1,
        "issues": [issue.as_dict()],
    }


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
         "set up, demisto-sdk's known chatter (such as its repeated \"Could not "
         "get repository properties\" line), and its pull-request summary when "
         "it passed. Also SPELLBOOK_VERBOSE=1."
)
def validate_all(config, verbose):
    """Validate every pack with demisto-sdk and XSIAM checks.

    For each discovered content pack it runs ruff lint and format, the
    pack's unit tests (this runs their test code), demisto-sdk, and
    spellbook's own checks.
    """
    check_environment(config)
    builder = PackBuilder(config)
    packs = builder.discover_packs()

    if not packs:
        fail_no_packs(builder, "validate")

    xsiam_validator = XSIAMValidator(builder.packs_dir)
    failed = []
    skipped = []
    
    for pack in packs:
        click.echo(f"Validating {pack}...")
        sdk_passed = builder.validate_pack(pack, verbose=verbose)
        if builder.last_skipped_stages:
            skipped.append(pack)
        
        xsiam_issues = xsiam_validator.validate_pack(pack)
        xsiam_errors = [i for i in xsiam_issues if i.severity == "error"]
        
        if xsiam_issues:
            click.echo(xsiam_validator.format_issues(xsiam_issues))
        
        # The pack's own verdict. The stage line above it is only
        # demisto-sdk's, and read as the pack passing when spellbook's own
        # checks then failed it.
        if not sdk_passed or xsiam_errors:
            failed.append(pack)
            click.echo(f"[FAIL] {pack}")
        elif builder.last_skipped_stages:
            # validation.enabled: false - no pass for stages that never ran.
            click.echo(f"[WARN] {pack}: validation incomplete")
        else:
            click.echo(f"[PASS] {pack}")

    if failed:
        click.echo(f"\n[FAIL] Validation failed for: {', '.join(failed)}")
        sys.exit(1)
    elif skipped:
        click.echo(
            f"\n[WARN] Validation incomplete for: {', '.join(skipped)}; "
            f"spellbook's own checks passed, and demisto-sdk, lint and unit "
            f"tests did not run"
        )
    else:
        validated = "1 pack" if len(packs) == 1 else f"All {len(packs)} packs"
        click.echo(f"\n[PASS] {validated} validated")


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

    It changes only the formatting of the pack's Python files, and only
    when run by name. Lint findings are left alone, since fixing those is a
    judgement call.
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
    help="Scaffold over a pack that already exists, replacing its "
         "pack_metadata.json and README.md. Its other files are kept."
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
    # Like every other pack command: with no spellbook.yaml, create wrote
    # Packs/<name> with an empty author into whatever folder it was run in.
    # Packs/ itself is not required: create makes it.
    check_environment(config, require_packs=False)
    if content_mount_missing():
        refuse_unmounted(f"create {pack_name}")
    template_gen = PackTemplate(config)
    # What --force is about to replace, so the run can say so.
    existing = template_gen.packs_dir / pack_name
    replacing = (
        force and pack_name_problem(pack_name) is None
        and (existing / "pack_metadata.json").is_file()
    )
    if replacing:
        was_version = pack_current_version(existing) or "unreadable"
        old_notes = sorted(n.name for n in (existing / "ReleaseNotes").glob("*.md"))
    try:
        pack_path = template_gen.create_from_template(
            template,
            pack_name,
            description,
            author=author,
            include_author_image=not no_author_image,
            force=force,
        )
    except ValueError as error:
        # A name that is empty, a path, or no valid git tag; or one that
        # leaves Packs/. Refused before anything is written.
        click.echo(f"[ERROR] {error}")
        sys.exit(1)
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
    click.echo(f"[OK] Created pack: {display_path(pack_path)}")
    if replacing:
        # A pack still at 1.0.0 read "(was 1.0.0, now 1.0.0)".
        version_change = (
            "version still 1.0.0" if was_version == "1.0.0"
            else f"was {was_version}, now 1.0.0"
        )
        click.echo(
            f"[WARN] {pack_name}: --force replaced pack_metadata.json "
            f"({version_change}) and README.md; its other files were kept"
        )
        if old_notes:
            click.echo(f"[WARN]   ReleaseNotes/ still holds {', '.join(old_notes)}")
    try:
        metadata = json.loads((pack_path / "pack_metadata.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        metadata = {}
    if not metadata.get("author"):
        click.echo(
            f"[WARN] {pack_name}: no author configured - pack_metadata.json author "
            f"is empty; pass --author or set defaults.author in spellbook.yaml"
        )
    if not metadata.get("categories"):
        # The scaffold leaves it empty on purpose, as the author's decision,
        # and validate fails until it is made.
        click.echo(
            f"[INFO] {pack_name}: categories is empty - validate fails until it "
            f"is set; set it in pack_metadata.json, or set defaults.categories in "
            f"spellbook.yaml"
        )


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
    check_environment(config)
    builder = PackBuilder(config)
    builder.validate_pack_exists(pack_name)
    vm = VersionManager()

    try:
        metadata = builder.read_pack_metadata(pack_name)
    except UnreadablePackMetadata as error:
        # Read-only, so a plain refusal: nothing here would have written.
        click.echo(f"[ERROR] {metadata_error_shown(error)}")
        click.echo("        Fix the JSON, then run the command again.")
        sys.exit(1)
    current = metadata.get("currentVersion", "unknown")

    click.echo(f"Pack: {pack_name}")
    click.echo(f"  Version:    {current}")

    if vm.is_git_repository():
        latest_tag_version = vm.get_latest_version(pack_name)
        # Only a tag of this pack's: any other pack's tag used to print
        # <pack>-v1.0.0, a tag that does not exist.
        if any(vm.parse_tag(t, pack_name) for t in vm.get_git_tags()):
            latest_tag = f"{pack_name}-v{latest_tag_version}"
            click.echo(f"  Latest tag: {latest_tag}")
        else:
            click.echo("  Latest tag: (none)")
    else:
        # git refusing the repository for its owner dropped this line
        # without a word, as if there were no repository.
        try:
            refusal = subprocess.run(
                ["git", "rev-parse", "--git-dir"], capture_output=True, text=True
            ).stderr.strip()
        except FileNotFoundError:
            refusal = ""
        if "dubious ownership" in refusal:
            reason = refusal.splitlines()[0].removeprefix("fatal: ")
            click.echo(f"  Latest tag: (unknown: git refused to read the repository - {reason})")


@cli.command()
@click.argument("pack_name")
@click.argument("new_version")
@click.option(
    "--tag",
    "-t",
    is_flag=True,
    default=False,
    help="Commit the new version and create a Git tag for it. Needs -m "
         "unless ReleaseNotes/<version>.md is already written."
)
@click.option(
    "--message",
    "-m",
    default=None,
    help="With --tag: the release note, commit message and README history "
         "entry. --tag needs it unless ReleaseNotes/<version>.md is already "
         "written."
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
    --tag refuses to commit a placeholder release note: give -m, or write
    the note first.
    """
    clean_version = normalise_version(new_version)
    
    if not validate_version_format(clean_version):
        click.echo(f"[ERROR] Invalid version format: {new_version}")
        click.echo("")
        click.echo("  Version must match format X.Y.Z where X, Y, Z are integers.")
        click.echo("")
        click.echo("  Examples:")
        click.echo("    spellbook set-version MyPack 2.0.0")
        click.echo("    spellbook set-version MyPack v2.0.0")
        click.echo("")
        sys.exit(1)
    
    if message and not tag:
        click.echo("[ERROR] --message requires --tag")
        click.echo("")
        click.echo("  The --message flag is only valid when creating a Git commit.")
        click.echo("")
        click.echo("  Usage:")
        click.echo("    spellbook set-version MyPack 2.0.0 --tag --message \"Your message\"")
        click.echo("")
        sys.exit(1)
    
    # Before anything else reads the instance: with no spellbook.yaml or no
    # mount, the pack-not-found message named neither.
    check_environment(config)

    if tag:
        check_git_repository("set-version")
        check_git_identity(
            "set-version", pack_name, clean_version, tag_options("", message, config)
        )

    builder = PackBuilder(config)
    builder.validate_pack_exists(pack_name)
    pack_path = builder.get_pack_path(pack_name)
    if tag:
        refuse_existing_tag(pack_name, clean_version)
        refuse_placeholder_release_note(
            pack_name, clean_version, pack_path, message,
            f'spellbook set-version {pack_name} {clean_version} {tag_options("", None, config)}',
        )
    note = release_note_file(pack_path, clean_version)
    written = [pack_path / "pack_metadata.json"] + ([] if note.exists() else [note])
    try:
        builder.update_pack_version(pack_name, clean_version)
    except UnreadablePackMetadata as error:
        abort_on_unreadable_metadata(error)
    click.echo(f"[OK] Set {pack_name} version to {clean_version}")

    create_release_notes(pack_name, clean_version, pack_path, message, tag)

    run_xsiam_validation(builder.packs_dir, pack_name)

    if tag:
        commit_message = message if message else f"{pack_name} v{clean_version}"
        if update_version_history(pack_name, pack_path, clean_version, commit_message):
            written.append(pack_path / "README.md")
        create_pack_tag(pack_name, clean_version, pack_path, "set-version", message, written)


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
    default=False,
    help="Increment revision version (0.0.x). The default when no level is given."
)
@click.option(
    "--tag",
    "-t",
    is_flag=True,
    default=False,
    help="Commit the new version and create a Git tag for it. Needs -m "
         "unless ReleaseNotes/<version>.md is already written."
)
@click.option(
    "--message",
    "-m",
    default=None,
    help="With --tag: the release note, commit message and README history "
         "entry. --tag needs it unless ReleaseNotes/<version>.md is already "
         "written."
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

    Use --tag to also create a Git tag for the new version. --tag refuses
    to commit a placeholder release note: give -m, or write the note first.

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
        click.echo("    spellbook bump-version MyPack --tag --message \"Your message\"")
        click.echo("")
        sys.exit(1)
    
    # --major --minor bumped major and said nothing about the other flag.
    if sum((major, minor, revision)) > 1:
        click.echo("[ERROR] Give one of --major, --minor or --revision, not more than one")
        click.echo("")
        click.echo("  No files were changed.")
        click.echo("")
        sys.exit(1)

    check_environment(config)

    if tag:
        check_git_repository("bump-version")
        given_level = "--major" if major else "--minor" if minor else ""
        check_git_identity(
            "bump-version", pack_name, options=tag_options(given_level, message, config)
        )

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
    raw_version = metadata.get("currentVersion")
    # Where the version bumped from came from, when it is not simply
    # pack_metadata.json's currentVersion: the [OK] line says so.
    base_note = ""
    if raw_version in (None, ""):
        raw_version = VersionManager.DEFAULT_VERSION
        base_note = (
            f" (pack_metadata.json has no currentVersion, so "
            f"{VersionManager.DEFAULT_VERSION} was assumed)"
        )
    # A version that is not X.Y.Z used to be "incremented" to 1.0.0 and
    # written with an [OK], so a --minor bump of 2.1 moved the pack backwards.
    # A leading v is stripped, as set-version strips it.
    metadata_version = normalise_version(str(raw_version))
    if not validate_version_format(metadata_version):
        refuse_unbumpable_version(pack_name, raw_version, config)

    current_version = metadata_version
    if tag:
        tag_version = builder.version_manager.get_latest_version(pack_name)
        has_pack_tags = any(
            builder.version_manager.parse_tag(t, pack_name)
            for t in builder.version_manager.get_git_tags()
        )
        if has_pack_tags and (
            builder.version_manager._version_tuple(tag_version)
            > builder.version_manager._version_tuple(metadata_version)
        ):
            current_version = tag_version
            base_note = (
                f" (tag {pack_name}-v{tag_version}, ahead of "
                f"pack_metadata.json's {metadata_version})"
            )

    new_version = builder.version_manager.increment_version(
        current_version, increment_type
    )

    pack_path = builder.get_pack_path(pack_name)
    if tag:
        refuse_existing_tag(pack_name, new_version)
        level = f"--{increment_type}" if (major or minor) else ""
        refuse_placeholder_release_note(
            pack_name, new_version, pack_path, message,
            f'spellbook bump-version {pack_name} {tag_options(level, None, config)}',
        )
    note = release_note_file(pack_path, new_version)
    written = [pack_path / "pack_metadata.json"] + ([] if note.exists() else [note])
    try:
        builder.update_pack_version(pack_name, new_version)
    except UnreadablePackMetadata as error:
        abort_on_unreadable_metadata(error)
    except OSError as error:
        abort_on_os_error(error, "write", "Nothing was written.")
    click.echo(f"[OK] Bumped {pack_name} from {current_version}{base_note} to {new_version}")

    try:
        create_release_notes(pack_name, new_version, pack_path, message, tag)
    except OSError as error:
        abort_on_os_error(
            error, "write",
            f"pack_metadata.json already says {new_version}; no release notes were written.",
        )

    run_xsiam_validation(builder.packs_dir, pack_name)

    if tag:
        commit_message = message if message else f"{pack_name} v{new_version}"
        if update_version_history(pack_name, pack_path, new_version, commit_message):
            written.append(pack_path / "README.md")
        create_pack_tag(pack_name, new_version, pack_path, "bump-version", message, written)


@cli.command("rename-content")
@click.argument("pack_name")
@click.option(
    "--config",
    "-c",
    default="spellbook.yaml",
    help="Path to configuration file."
)
def rename_content(pack_name, config):
    """Disabled: print the manual steps to rename content.

    Renaming content copied from another pack to match this pack's name is
    disabled in this release, and nothing is renamed. The command prints
    the steps to do it by hand and exits 1.
    """
    # Exited 0 under an [INFO] for every input, so `rename-content X && ...`
    # carried on as if the rename had happened.
    click.echo("[ERROR] rename-content is disabled in this release: nothing was renamed")
    click.echo("")
    click.echo("To rename content items to match the pack name by hand:")
    click.echo("  1. Rename folders and files to match the pack name")
    click.echo("  2. Update id, name, rules, and schema/samples fields in YAML files")
    click.echo("  3. Update vendor, product, and target_dataset in XIF files")
    click.echo("  4. Update dataset references in correlation rule XQL queries")
    sys.exit(1)


def marketplace_preflight(
    pack_path: Path, target: str, flag_name: str, strict: bool
) -> bool:
    """Warn about content the upload's target marketplace will leave out.

    demisto-sdk filters a pack's content by marketplace at upload time and
    says nothing about it. check_marketplace_drops names the pack's own
    marketplaces lacking the target, with the items that inherit them, in
    one finding on pack_metadata.json, and every item whose own list lacks
    it. The pack-level mismatch used to be a block of its own before that
    finding, untagged after its first line, giving the same fix twice.

    Args:
        pack_path: The pack directory.
        target: platform or marketplacev2.
        flag_name: The flag that chose it, for the message.
        strict: Report errors rather than warnings (--strict-marketplace).

    Returns:
        False when strict and anything was reported, so upload must refuse.
    """
    level = "ERROR" if strict else "WARN"
    dropped = check_marketplace_drops(pack_path, target, strict=strict, flag_name=flag_name)
    for issue in dropped:
        for line in render_issue(issue, level):
            click.echo(line)
    return not (strict and dropped)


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

    \b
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

    env_vars = upload_variables()
    base_url = env_vars[0][2]

    missing = [name for name, _source, value in env_vars if not value]

    if missing:
        click.echo("")
        click.echo("[ERROR] Missing required environment variables for upload")
        click.echo("")
        click.echo("  Variable           Status")
        click.echo("  ----------------   ------")
        for name, source, value in env_vars:
            status = "[OK] set" if value else "[MISSING]"
            if value and source != name:
                status += f" ({source})"
            click.echo(f"  {name:<18} {status}")
        click.echo("")
        # Export, then pass each through with a bare -e NAME, as README does,
        # so no secret lands in the command line or shell history.
        click.echo("Example: export the three in your shell, then pass them through by name:")
        click.echo("")
        click.echo("  export DEMISTO_BASE_URL=... DEMISTO_API_KEY=... XSIAM_AUTH_ID=...")
        click.echo('  docker run --rm -v "$PWD":/content \\')
        click.echo("    -e DEMISTO_BASE_URL -e DEMISTO_API_KEY -e XSIAM_AUTH_ID \\")
        click.echo(f'    ghcr.io/gocortexio/spellbook upload Packs/MyPack {"--xsiam" if xsiam else "--platform"}')
        click.echo("")
        click.echo("Or use an env file:")
        click.echo("")
        click.echo('  docker run --rm -v "$PWD":/content --env-file .env \\')
        click.echo(f'    ghcr.io/gocortexio/spellbook upload Packs/MyPack {"--xsiam" if xsiam else "--platform"}')
        click.echo("")
        sys.exit(1)

    if config != "spellbook.yaml" and not Path(config).exists():
        # A -c naming no file - mistyped - was read as the default settings,
        # so upload went ahead whenever the pack sat in ./Packs. Every other
        # command refuses it, naming the path to check.
        check_environment(config)

    try:
        builder = PackBuilder(config)
    except InvalidConfig:
        # Not YAML, a list, or a directory outside the instance: a traceback
        # here, where every other command names it. check_environment does.
        check_environment(config)
        raise

    input_file = resolve_pack_argument(pack_path, builder.packs_dir)

    if not input_file.exists():
        # With no spellbook.yaml - a mistyped -c, or no mount - "not found in
        # /content/Packs" named neither cause. A path to a pack that exists
        # keeps its own hint below, which names the -c to add.
        if not Path(config).exists():
            check_environment(config)
        click.echo(f"[ERROR] Pack not found: {pack_path}")
        click.echo("")
        click.echo(f"  Looked for a pack named '{pack_path}' in {builder.packs_dir}")
        click.echo(f"  and for a directory at '{pack_path}'")
        click.echo("")
        click.echo("Usage: spellbook upload MyPack --platform")
        click.echo("       spellbook upload Packs/MyPack --platform")
        click.echo("")
        sys.exit(1)

    if not input_file.is_dir():
        click.echo(f"[ERROR] Pack path must be a directory: {pack_path}")
        click.echo("")
        click.echo("Usage: spellbook upload Packs/MyPack --platform")
        click.echo("")
        click.echo("Note: Upload from pre-built zip files is not supported.")
        click.echo("Always upload from the pack directory.")
        sys.exit(1)

    pack_name = input_file.name
    # The packs directory is inside itself, so it passed the check below as a
    # pack named Packs: told to create Packs/README.md, and then handed to
    # demisto-sdk, which found nothing to upload. The content directory, or
    # any folder holding the packs directory, is no pack either, and was told
    # to move into it. Only a packs directory that exists is held: run from
    # inside a pack with no spellbook.yaml, the default Packs/ is looked for
    # beneath the pack, which is then a pack outside it, not a content folder.
    packs_dir = builder.packs_dir.resolve()
    if input_file == packs_dir or (packs_dir.is_dir() and input_file in packs_dir.parents):
        example = next(iter(builder.discover_packs()), "MyPack")
        for line in render_issue(ValidationIssue(
            rule_name="packs_directory_not_a_pack",
            severity="error",
            file_path=pack_path,
            message=(
                "this is the packs directory, not a pack" if input_file == packs_dir
                else f"this holds the packs directory, "
                     f"{display_path(builder.packs_dir)}, and is not a pack"
            ),
            consequence="upload sends one pack, and the folder that holds them is not one",
            remediation=f"name one pack, for example: spellbook upload {example}",
        ), "ERROR"):
            click.echo(line)
        sys.exit(1)
    try:
        input_file.relative_to(builder.packs_dir.resolve())
    except ValueError:
        # Either a pack kept elsewhere in the content directory, or a source
        # checkout run from outside the content directory without -c, so the
        # default spellbook.yaml - and Packs/ - were looked for in the
        # working directory. The second has a configuration of its own.
        own = next(
            (parent / "spellbook.yaml" for parent in input_file.parents
             if (parent / "spellbook.yaml").is_file()),
            None,
        )
        if own is not None and own.resolve() != Path(config).resolve():
            fix = (f"add -c {display_path(own)}: the pack's content directory "
                   f"has its own configuration")
        else:
            fix = (f"move the pack into {display_path(builder.packs_dir)}/, or pass -c "
                   f"with the spellbook.yaml of the content directory that holds it")
        for line in render_issue(ValidationIssue(
            rule_name="pack_outside_packs_dir",
            severity="error",
            file_path=pack_path,
            message=f"not inside the packs directory, {display_path(builder.packs_dir)}",
            consequence=(
                "upload takes a pack only from the packs directory its "
                "configuration names, where validate and build read it too"
            ),
            remediation=fix,
        ), "ERROR"):
            click.echo(line)
        sys.exit(1)
    # A correlation rule not named for the pack is validation's
    # xsiam_filename_pack_prefix warning, counted with the others below. Its
    # own untagged block here said "This may cause upload to fail" before an
    # upload that worked, and advised a rebuild that upload does not read.

    # A modelling rule schema that is present but unreadable used to reach
    # demisto-sdk and abort mid-upload as an unhandled traceback naming no
    # file. Refuse here instead, with the same finding validate would give.
    schema_issues = check_modeling_schemas(input_file)
    if schema_issues:
        click.echo("")
        for issue in schema_issues:
            for line in render_issue(issue, "ERROR"):
                click.echo(line)
        click.echo("")
        click.echo(f"[ERROR] {pack_name}: modelling rule schema is not usable, "
                   f"refusing to upload")
        click.echo(f"        Fix each finding above, then: {validate_command(pack_name, config)}")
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
            for line in render_issue(issue, "ERROR"):
                click.echo(line)
        click.echo("")
        click.echo(f"[ERROR] {pack_name}: modelling rules cannot all activate, "
                   f"refusing to upload")
        click.echo(f"        Fix each finding above, then: {validate_command(pack_name, config)}")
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
    # repository made, so a refusal here leaves neither. Every check reports
    # before any refuses, so one run names everything to fix.
    metadata_issues = check_pack_metadata(input_file)
    for issue in metadata_issues:
        for line in render_issue(issue, "ERROR"):
            click.echo(line)
    file_issues = check_pack_files(input_file)
    for issue in file_issues:
        for line in render_issue(issue, "ERROR" if issue.severity == "error" else "WARN"):
            click.echo(line)
    # Without readable metadata there is nothing to check marketplaces against.
    marketplace_ok = bool(metadata_issues) or marketplace_preflight(
        input_file, "platform" if platform else "marketplacev2",
        "--platform" if platform else "--xsiam", strict_marketplace,
    )
    refused = False
    if metadata_issues:
        # demisto-sdk cannot dump the pack: it crashed mid-upload, after the
        # tenant had been contacted.
        click.echo("")
        click.echo(f"[ERROR] {pack_name}: pack_metadata.json cannot be read, refusing to upload")
        refused = True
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
    # Make that call here first, so the refusal names its cause. The closing
    # line follows findings about the settings, made offline, and answers
    # the tenant gave, as well as no route to it, so it claims none of them.
    if report_tenant_readiness(insecure) != "ok":
        click.echo("")
        click.echo(f"[ERROR] {pack_name}: the tenant check above failed, refusing to upload")
        click.echo("")
        sys.exit(1)

    native_errors = 0
    if not skip_validation:
        native_errors = run_xsiam_validation(
            input_file.parent, pack_name, summarise_warnings=not verbose, config=config
        )

    cmd = ["demisto-sdk", "upload", "-i", str(input_file), "-z"]

    if platform:
        cmd.extend(["--marketplace", "platform"])
    elif xsiam:
        cmd.append("--xsiam")

    if insecure:
        cmd.append("--insecure")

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
        # artifacts/ read-only, or artifacts/logs a file. Said, because the
        # output is then shown in full, and a failure names no log folder.
        click.echo(f"[WARN] {display_path(log_dir)} could not be created; "
                   f"demisto-sdk's output is shown in full and not kept")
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
    scratch_log = None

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

        click.echo(f"Uploading {pack_name} to {shown_url(base_url)}...")

        try:
            env = sdk_environment(content_root)

            if log_dir is not None:
                console_log = log_dir / "console.log"
            else:
                # With no log folder, a gateway or dropped-connection failure
                # lost its explanation, which exists to stop an immediate
                # re-upload. The output goes to a scratch file instead, read
                # back to explain a failure and then removed; it is shown in
                # full, since nothing kept holds what would be dropped.
                console_log = scratch_log = scratch_console_log()
            try:
                returncode = run_sdk_streamed(
                    cmd, env=env, cwd=str(content_root),
                    log_path=console_log,
                    verbose=verbose or log_dir is None,
                )
            except KeyboardInterrupt as stop:
                # click's bare "Aborted!" said nothing of the upload, which
                # may have been sent: the outcome is as unknown as an
                # interrupted one's. Exit 1, as click's abort did. A SIGTERM
                # is named as such: "Ctrl-C" was printed for a docker stop or
                # a CI cancellation nobody pressed a key for.
                how = "Ctrl-C"
                if stop.args == (SIGTERM_STOP,):
                    how = "docker stop" if running_in_container() else "SIGTERM"
                click.echo(f"[FAIL] Upload stopped ({how}): the pack may already have been "
                           "sent; check its installed version in the console before "
                           "uploading again")
                sys.exit(1)
            if returncode == 0:
                click.echo("[OK] Upload completed")
                if native_errors:
                    click.echo(despite_findings(pack_name, native_errors, "uploaded", config))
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
        if scratch_log is not None:
            scratch_log.unlink(missing_ok=True)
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
    builder = None
    if config_file.exists():
        try:
            builder = PackBuilder(config)
        except InvalidConfig as error:
            for line in render_issue(config_issue(error, "Configuration file", str(error)), "FAIL"):
                click.echo(line)
            all_ok = False
        else:
            click.echo(f"[OK] Configuration file: {config}")
    else:
        if config == "spellbook.yaml":
            fix = (
                'run check-init from the instance folder, mounted: '
                'docker run --rm -v "$PWD":/content ghcr.io/gocortexio/spellbook check-init'
            )
        else:
            fix = f"check that the path '{config}' is correct"
        for line in render_issue(ValidationIssue(
            rule_name="config_not_found",
            severity="error",
            file_path="Configuration file",
            message=f"{config} (not found)",
            consequence="every command that works on packs reads it, and stops without it",
            remediation=fix,
        ), "FAIL"):
            click.echo(line)
        all_ok = False
    
    if builder is not None:
        if builder.check_packs_dir_exists():
            packs = builder.discover_packs()
            # SamplePack is not counted, so a fresh instance read "(0 pack(s))"
            # with no word of the pack it does hold.
            samples = discover_sample_packs(builder)
            skipped = (
                f"; {', '.join(samples)} is skipped by bulk commands" if samples else ""
            )
            click.echo(
                f"[OK] Packs directory: {display_path(builder.packs_dir)} ({len(packs)} pack(s){skipped})"
            )
        else:
            click.echo(f"[FAIL] Packs directory: {display_path(builder.packs_dir)} (not found)")
            all_ok = False
        
        if builder.artifacts_dir.exists():
            click.echo(f"[OK] Artefacts directory: {display_path(builder.artifacts_dir)}")
        else:
            click.echo(f"[INFO] Artefacts directory: {display_path(builder.artifacts_dir)} (will be created)")
    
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
    
    # The rule upload applies, so `check-init && upload` cannot pass its
    # first step and fail its second.
    (_, _, base_url), (_, key_source, api_key), (_, auth_source, xsiam_auth_id) = (
        upload_variables()
    )

    # Shape-checked offline, as the key is: a quoted URL, one with a line
    # break or with no scheme was [OK] here and then a network [WARN] that
    # no network change could fix.
    url_issues = check_base_url()
    if url_issues:
        for issue in url_issues:
            for line in render_issue(issue, "FAIL"):
                click.echo(line)
        all_ok = False
    elif base_url:
        click.echo(f"[OK] DEMISTO_BASE_URL: set ({describe_base_url(base_url)})")
    else:
        click.echo("[INFO] DEMISTO_BASE_URL: not set (required for upload)")
    
    # Checked before the table, so a variable a finding names gets the
    # finding in place of its line, as DEMISTO_BASE_URL does: "[OK] ... set
    # (hidden)" followed by a [FAIL] for the same variable said both.
    credential_issues = check_credentials()
    shown_issues = []

    def credential_findings(variable: str) -> bool:
        """Print the findings that name variable; True if there were any."""
        named = [
            issue for issue in credential_issues
            if variable in (part.strip() for part in str(issue.file_path).split("/"))
        ]
        for issue in named:
            if issue not in shown_issues:
                shown_issues.append(issue)
                for line in render_issue(issue, "FAIL"):
                    click.echo(line)
        return bool(named)

    if api_key:
        if not credential_findings(key_source):
            via = f" as {key_source}" if key_source != "DEMISTO_API_KEY" else ""
            click.echo(f"[OK] DEMISTO_API_KEY: set{via} (hidden)")
    else:
        click.echo("[INFO] DEMISTO_API_KEY: not set (required for upload)")
    
    if xsiam_auth_id:
        if not credential_findings(auth_source):
            via = f" as {auth_source}" if auth_source != "XSIAM_AUTH_ID" else ""
            click.echo(f"[OK] XSIAM_AUTH_ID: set{via} (hidden)")
    else:
        # Every upload sends it: with neither flag, upload goes to Cortex
        # Platform, as --platform does, and both targets need the auth ID.
        click.echo("[INFO] XSIAM_AUTH_ID: not set (required for upload)")

    upload_ready = bool(base_url and api_key and xsiam_auth_id) and not url_issues

    # Set but wrong is a failure, unlike unset: a swapped key and auth ID
    # otherwise surface only at upload, as "Could not connect to the server".
    # No route to the tenant is only a warning - it does not affect builds,
    # and `check-init && build --all` runs in CI jobs that have none.
    for issue in credential_issues:
        if issue not in shown_issues:
            for line in render_issue(issue, "FAIL"):
                click.echo(line)
    if credential_issues:
        # Wrong settings: the tenant would only reject them, so it is not
        # called, as report_tenant_readiness itself would not.
        all_ok = False
    elif upload_ready:
        readiness = report_tenant_readiness(
            insecure=insecure, label="FAIL", unreachable_label="WARN"
        )
        if readiness == "failed":
            all_ok = False
        elif readiness == "unreachable":
            has_warnings = True
    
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
        cat rule.xif | spellbook summon parsing MyPack

    \b
    Place an authored correlation rule (YAML):
        cat MyRule.yml | spellbook summon correlation MyPack

    \b
    Create a prompt (LLM) script from prompt text:
        cat prompt.txt | spellbook summon prompt MyPack --name TriagePrompt

    \b
    Generate from templates (every token set):
        spellbook summon template intel_retrohunt MyPack \\
            --set DATASET=panw_ngfw_traffic_raw --set LOOKBACK=30d \\
            --set INDICATOR_TYPE='"IP"' --set MATCH_FIELD=target_ipv4 \\
            --set SOURCE_FIELDS='source_ip, dest_ip, _time'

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
    when it has none; a fromversion below 8.4.0 (the version spellbook gives
    the items it generates), and a timezone that names a place, are warned
    about. Its xql_query is kept byte for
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
    example = (
        "cat rules.json | docker run -i --rm -v \"$PWD\":/content \\\n"
        "      ghcr.io/gocortexio/spellbook summon correlation MyPack"
    )
    check_environment(config, stdin_example=example)
    builder = PackBuilder(config)
    builder.validate_pack_exists(pack_name)

    click.echo(f"Spellbook v{__version__}")
    click.echo("")
    click.echo(f"Summoning correlation rules into {pack_name}...")
    content = read_stdin_or_exit("JSON or YAML", example, strict_utf8=True)
    content = content.replace("\r\n", "\n")

    importer = CorrelationImporter(builder.packs_dir)

    try:
        form, results = importer.import_rules(content, pack_name)
    except ValueError as e:
        click.echo(f"[ERROR] {e}")
        sys.exit(1)
    except OSError as e:
        # Raised before any rule is placed: CorrelationRules cannot be made
        # or listed. Each rule's own write failure is reported per rule.
        try:
            verb = "write" if e.filename and Path(e.filename).exists() else "create"
        except OSError:
            verb = "write"
        abort_on_os_error(e, verb, "Nothing was written.")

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

    unwritable = next((r["os_error"] for r in results if r.get("os_error")), None)
    if unwritable is not None:
        click.echo("")
        explain_os_error(unwritable)

    click.echo("")
    if success_count == len(results):
        click.echo(f"[OK] Summoned {success_count} correlation rule(s) to {pack_name}")
    else:
        # An [ERROR], as validate and upload end a failure with one: the
        # command exits 1, whether or not any rule was written.
        failed = len(results) - success_count
        click.echo(
            f"[ERROR] Summoned {success_count} of {len(results)} correlation "
            f"rule(s): {failed} failed - see above"
        )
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
    help="Platform version the rule declares, as X.Y.Z (default: "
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
    cloudflare_account_audit_raw becomes CloudflareAccountAudit). Use --name
    to override the base name. To model several datasets, put a
    [MODEL: dataset=...] block for each in one rule: two modelling rule
    directories in a pack at the same --fromversion cannot both activate, and
    a [WARN] says when the pack already holds one at it.

    Schema columns are inferred from the fields the rule reads but never
    assigns, each dataset's from its own [MODEL:] block and the [RULE:]
    sections it calls, so _raw_log is declared only when the rule reads it.
    A column compared to a bareword true/false is typed boolean; everything
    else is written as string, and a [WARN] names the columns whose type most
    likely needs correcting. Review those before uploading. --minimal-schema
    writes only _raw_log, with a [WARN] naming the columns the rule reads that
    it leaves out.

    \b
    Example:
      cat rule.xif | spellbook summon datamodel MyPack
      spellbook summon datamodel MyPack < rule.xif
    """
    check_environment(config, stdin_example=(
        "cat rule.xif | docker run -i --rm -v \"$PWD\":/content \\\n"
        "      ghcr.io/gocortexio/spellbook summon datamodel MyPack"
    ))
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
    value it was scaffolded with. This fills in the configured url, email and
    githubUser, and writes a missing or empty CONTRIBUTORS.json with the
    default credit create writes.

    Only EMPTY fields are filled. A pack holding a different value keeps it and
    the difference is reported, so a deliberate per-pack choice is never
    silently discarded. A filled CONTRIBUTORS.json is left as it is.

    Reports what would change and writes nothing unless --apply is given. A
    pack whose pack_metadata.json or CONTRIBUTORS.json cannot be read is
    skipped, and the command then exits 1.

    \b
    Example:
      spellbook sync-defaults --all
      spellbook sync-defaults --all --apply
    """
    # A name given with --all was ignored, and every pack was synced.
    if pack_name and all_packs:
        click.echo("[ERROR] Give a pack name or --all, not both")
        sys.exit(1)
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

    filled = differs = 0
    skipped = []
    for pack in packs:
        try:
            records = builder.sync_pack_defaults(pack, apply=apply_changes)
        except UnreadablePackMetadata as error:
            # Report and skip rather than abort: under --all, one unreadable
            # pack must not stop the rest, and skipping is what protects it.
            click.echo(f"{pack}")
            click.echo(f"  [ERROR] {metadata_error_shown(error)}")
            click.echo("  [SKIPPED] not touched - fix the JSON and run again")
            click.echo("")
            skipped.append(pack)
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

    # The skipped packs are counted once, in the [ERROR] line below that
    # names them: said here too, the count came twice, in two casings.
    label = "[OK]" if not skipped else "[WARN]"
    click.echo(
        f"{label} {filled} field(s) {'filled' if apply_changes else 'to fill'}, "
        f"{differs} left as they are"
    )
    if differs and not apply_changes:
        click.echo(
            "      a 'differs' field is never overwritten - change it by hand "
            "if the config value is the one you want"
        )
    if skipped:
        # Exited 0, so `sync-defaults X --apply && ...` carried on as if the
        # pack had been synced when nothing was written to it.
        click.echo(
            f"[ERROR] {len(skipped)} pack(s) skipped as unreadable: "
            f"{', '.join(skipped)}"
        )
        sys.exit(1)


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

    \b
    Example:
      cat rule.xif | spellbook summon parsing MyPack
      spellbook summon parsing MyPack < rule.xif
    """
    check_environment(config, stdin_example=(
        "cat rule.xif | docker run -i --rm -v \"$PWD\":/content \\\n"
        "      ghcr.io/gocortexio/spellbook summon parsing MyPack"
    ))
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
    script, already the id of another script in Scripts/ (a flat
    script-<name>.yml included), or differing from an existing script folder
    only in case, is refused before anything is written.

    \b
    Example:
      cat prompt.txt | spellbook summon prompt MyPack --name TriagePrompt
      spellbook summon prompt MyPack --name TriagePrompt --prompt-file prompt.txt
    """
    check_environment(config, stdin_example=None if prompt_file else (
        "cat prompt.txt | docker run -i --rm -v \"$PWD\":/content \\\n"
        "      ghcr.io/gocortexio/spellbook summon prompt MyPack --name TriagePrompt"
    ))
    builder = PackBuilder(config)
    builder.validate_pack_exists(pack_name)

    click.echo(f"Spellbook v{__version__}")
    click.echo("")
    click.echo(f"Summoning prompt script into {pack_name}...")

    if prompt_file:
        prompt_path = Path(prompt_file)
        try:
            is_directory = prompt_path.is_dir()
        except OSError:
            # One the container may not search (a root user's ~) is left to
            # the is_file check below, which meets the same error.
            is_directory = False
        if is_directory:
            click.echo(f"[ERROR] Prompt file is a directory, not a file: {prompt_file}")
            click.echo("")
            click.echo("  Give the path of the file that holds the prompt.")
            click.echo("")
            sys.exit(1)
        try:
            prompt_is_file = prompt_path.is_file()
        except OSError as e:
            # A folder uid 1000 cannot search, such as root's home: is_file()
            # raised rather than answering, and the run ended in a traceback.
            click.echo(f"[ERROR] Cannot read prompt file {prompt_file}: {e.strerror or e}")
            click.echo("")
            if not _inside_cwd(prompt_path):
                click.echo("  In Docker the file must be inside the mounted content")
                click.echo("  directory; give its path relative to that directory.")
            explain_os_error(e, "read")
            click.echo("  Nothing was written.")
            click.echo("")
            sys.exit(1)
        if not prompt_is_file:
            click.echo(f"[ERROR] Prompt file not found: {prompt_file}")
            click.echo("")
            click.echo("  In Docker the file must be inside the mounted content")
            click.echo("  directory; give its path relative to that directory.")
            click.echo("")
            sys.exit(1)
        try:
            prompt_text = prompt_path.read_text(encoding="utf-8")
        except UnicodeDecodeError as e:
            click.echo(f"[ERROR] Prompt file is not UTF-8 text: {prompt_file} "
                       f"({where_not_utf8(e)})")
            click.echo("")
            click.echo("  Save it as UTF-8 and run again.")
            click.echo("")
            sys.exit(1)
        except OSError as e:
            click.echo(f"[ERROR] Cannot read prompt file {prompt_file}: {e.strerror or e}")
            sys.exit(1)
        if not prompt_text.lstrip("\ufeff").strip():
            click.echo(f"[ERROR] Prompt file is empty: {prompt_file}")
            click.echo("")
            click.echo("  It holds no prompt text, only blank lines or nothing at all.")
            click.echo("")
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
            file_example=(
                "docker run --rm -v \"$PWD\":/content ghcr.io/gocortexio/spellbook \\\n"
                "      summon prompt MyPack --name TriagePrompt --prompt-file prompt.txt"
            ),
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
        f"[INFO] Prompt: {result['characters']} characters, {result['lines']} "
        f"{'line' if result['lines'] == 1 else 'lines'}"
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
    Usage (every token of intel_retrohunt set):
        spellbook summon template intel_retrohunt MyPack \\
            --set DATASET=panw_ngfw_traffic_raw \\
            --set LOOKBACK=30d \\
            --set INDICATOR_TYPE='"IP"' \\
            --set MATCH_FIELD=target_ipv4 \\
            --set SOURCE_FIELDS='source_ip, dest_ip, _time'

    \b
    List available templates:
        spellbook summon template --list

    \b
    Interactive mode (asks for each token not set; in Docker, add -i):
        spellbook summon template intel_retrohunt MyPack
    """
    click.echo(f"Spellbook v{__version__}")
    click.echo("")

    config_path = Path(config)
    templates_dir = config_path.parent / "templates"

    if list_mode:
        if not templates_dir.is_dir() and not config_path.exists():
            # Outside an instance: exiting 0 with "created during init" never
            # said the user was in the wrong folder, as the generate path does.
            click.echo("[ERROR] Templates directory not found: templates/")
            click.echo("")
            click.echo(f"  Run this command from your content instance directory (no {config} here).")
            click.echo("")
            sys.exit(1)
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
            else:
                # Listed as if it were usable, then refused when used.
                click.echo("    No content folder (Playbooks, CorrelationRules and the")
                click.echo("    like), so it generates nothing")
                click.echo("")
                continue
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
        # Refused before any prompt or header, not after them.
        if not renderer.discover_content_types():
            raise ValueError(NO_CONTENT_FOLDER.format(name=template_name))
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
            # Advice for the user who typed it, not the template's author.
            click.echo(
                f"[ERROR] {key} is filled in automatically and cannot be set - "
                f"remove --set {key}"
            )
            sys.exit(1)
        values[key] = val

    # A typo such as DATASETT was ignored while the real token was asked for
    # (or the run ended in "Aborted!"), and an unused key passed silently.
    unknown = [key for key in values if key not in user_tokens]
    if unknown:
        click.echo(
            f"[ERROR] {template_name} has no token {', '.join(unknown)} "
            f"(its tokens: {', '.join(user_tokens) or 'none'})"
        )
        sys.exit(1)

    missing = [t for t in user_tokens if t not in values]

    if missing:
        click.echo(f"Template: {template_name}")
        click.echo("")
        for position, token in enumerate(missing):
            try:
                values[token] = click.prompt(f"  {token}")
            except click.exceptions.Abort:
                # click's bare "Aborted!" named no token and no --set. With
                # no terminal - docker run without -i gives /dev/null, and a
                # pipe of answers can run out - there is no one to ask.
                click.echo("")
                if sys.stdin.isatty():
                    click.echo("[INFO] Cancelled - nothing was written")
                    sys.exit(130)
                unanswered = missing[position:]
                named = (
                    unanswered[0] if len(unanswered) == 1
                    else f"{', '.join(unanswered[:-1])} and {unanswered[-1]}"
                )
                click.echo(
                    f"[ERROR] No value for {named}, and stdin is not a terminal "
                    f"to ask for {'one' if len(unanswered) == 1 else 'them'}"
                )
                click.echo("")
                click.echo(
                    f"  Set {'it' if len(unanswered) == 1 else 'each'} with "
                    f"--set {unanswered[0]}=<value>, or run with -i (-it) to be asked."
                )
                click.echo("  Nothing was written.")
                click.echo("")
                sys.exit(1)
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
        for warning in result.get("warnings", []):
            click.echo(f"[WARN] {result['content_type']}/{result['filename']}: {warning}")

    click.echo("")
    click.echo(f"[OK] Generated {len(results)} artefact(s) from {template_name}")


# The argument cancel_on_sigterm gives its KeyboardInterrupt, so a message can
# say the run was stopped by SIGTERM rather than by Ctrl-C. An argument, not a
# subclass: subprocess.Popen's exit lets exactly KeyboardInterrupt through at
# once, and waited for demisto-sdk to finish on a subclass, so docker stop's
# grace ran out mid-upload and the temporary .git was left behind.
SIGTERM_STOP = "SIGTERM"


def cancel_on_sigterm(signum, frame) -> None:
    """Handle SIGTERM as Ctrl-C is handled, so every cleanup runs.

    docker stop, and a CI job's cancellation, end a run with SIGTERM. As the
    container's PID 1, python ignores a signal it has no handler for, so
    Docker killed it ten seconds later and the temporary .git validate makes
    stayed in the content directory, where every later run took it for the
    user's repository.
    """
    raise KeyboardInterrupt(SIGTERM_STOP)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, cancel_on_sigterm)
    # The image runs this file, so click would name it, spellbook.py, in
    # every usage line and error - a file a Docker user does not have.
    cli(prog_name="spellbook")

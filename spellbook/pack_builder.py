# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: GoCortexIO
"""
Pack Builder Module

Handles discovery, validation, and packaging of Cortex Platform content packs.
"""

import atexit
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import click
from packaging.version import InvalidVersion, Version

from .config import directory_inside, load_config
from .pack_template import DEFAULT_CONTRIBUTORS
import yaml

from .pack_tests import find_testable_packages, run_pack_tests
from .python_lint import run_ruff_check
from .python_lint import unparsable_files
from .sdk_console import SDK_NOISE_PATTERNS, SDK_VALIDATE_PASS_PATTERNS, drop_noise
from .sdk_console import SDK_VALIDATE_HINT_PATTERNS
from .sdk_console import display_path
from .version_manager import VersionManager
from .xsiam_validator import ValidationIssue, check_docker_images, render_issue
from .xsiam_validator import XSIAMValidator
from .xsiam_validator import pack_ignore_percent_issue


EXCLUDED_PACKS = ["SamplePack"]


# demisto-sdk's default_config.toml selects only these 15 codes for a path-based
# run, which is what `-i` resolves to. Restated here because `-sv` REPLACES the
# config's select rather than extending it (validate/config_reader.py:
# `select = explicitly_selected or sorted(section.get("select", []))`), so
# passing only the additions below would silently switch these 15 off and weaken
# the gate while appearing to strengthen it.
SDK_DEFAULT_VALIDATIONS = [
    "BA101", "BA105", "BA106", "BA116", "BA118", "DO104", "IN108", "IN130",
    "PA107", "PA108", "PA111", "PA115", "PA128", "PA130", "RP101",
]

# Validators the pinned SDK ships but its default config never selects. The
# first six each correspond to a finding the marketplace review bot raised
# against a pack that spellbook had already passed, so each was a gap this gate
# had. IN172 and RM103 are store errors added at the 1.39.15 bump (see below).
#
# Enabled rather than reimplemented: BA131's valid-module vocabulary changed
# between SDK 1.38 and 1.39, so a hand-written copy would rot against the pin.
SDK_ADDITIONAL_VALIDATIONS = [
    "ST111",   # missing `sectionorder` root key and per-parameter `section`
    "BA133",   # event collector without an isFetchEvents parameter
    "DS108",   # descriptions must end with a period
    "RM102",   # README and YAML must agree on context outputs
    "IN169",   # integration missing the `provider` field
    "MR108",   # modelling rule id/name must carry the required suffixes
    "IN172",   # duplicate integration command names; the server rejects the install
    "RM103",   # README beside an isllm or isInternal script
]

# MR108 closes an inconsistency of our own rather than only an upstream gap.
# `summon datamodel` already refuses to CREATE a rule whose stem breaks MR108
# (rule_importer._validate_stem), so spellbook would not let an author write the
# violation while happily shipping packs that already contained it.
#
# IN172 arrived in SDK 1.39.14 and is the one install-breaking check of that
# release: an integration with two commands of the same name installs nowhere.
# demisto/content's CI selects it as an error a pack cannot ignore, in both its
# modes.
#
# RM103 reports a README.md the SDK resolves for a prompt-backed (`isllm`) or
# `isInternal` script: the item's own directory, or for a flat unified
# Scripts/script-X.yml, Scripts/README.md or Scripts/script-X_README.md. A
# shared flat Scripts/README.md therefore fails every flat prompt or internal
# script beside it, which is the SDK's rule and the store's: demisto/content's
# CI selects RM103 in both modes and does not let a pack ignore it. It has no
# git status gate, so unlike RM110 it runs under `-i`.
#
# RM110 (every integration command named in the README) was selected from
# v1.25.0 and never ran: it is gated on git status ADDED or MODIFIED, and the
# path-based run `-i` resolves to gives every item no status, so it reported
# nothing on any pack. It is checked natively in xsiam_validator instead.
#
# Two upstream codes were measured and deliberately NOT selected:
#
#   ST110 - applies demisto-sdk's strict models. demisto/content's CI selects
#           it as an error a pack cannot ignore, and it fails a correlation
#           rule carrying platform fields (action, alert_domain, alert_type,
#           is_enabled, timezone) or a list suppression_fields - every rule a
#           tenant export produces. The estate keeps those for the tenant's
#           behaviour and ignores the store requirement (2026-10-22), so ST110
#           stays unselected; xsiam_validator applies the same models natively,
#           exempting those shapes (PLATFORM_CORRELATION_FIELDS) and reporting
#           anything else as a warning.
#   ST114 - reports the same licence codes BA133 already reports. Redundant, and
#           a second finding for one defect reads as two defects. Licence codes
#           in an integration are now also caught natively, as
#           supported_modules_invalid.

# BA131 (supportedModules) is deliberately NOT selected, despite the review bot
# raising it. It fires on two different things and only one of them is ours:
#
#   - a real defect, where an integration .yml declares licence codes such as
#     C1 / X1 / ENT_PLUS instead of module names, and
#   - an absence, where a correlation or modelling rule declares no
#     supportedModules at all, the SDK defaults the item to every module, and
#     BA131 then rejects that default as a superset of what the item type allows.
#
# Measured across the 24 packs in the content estate, the second case accounts
# for the finding in 20 of them - including packs with no integration at all.
# Selecting it would fail validate on packs whose files do not contain the word
# supportedModules anywhere, for a value they never wrote. Revisit if the estate
# ever declares supportedModules explicitly on rule items. The first case, the
# real defect, is checked natively as supported_modules_invalid.

# SDK defaults that spellbook checks natively instead of selecting, mapped to
# the function that stands in for each. validate_pack runs every one of them
# inside the demisto-sdk stage, where the code it replaces ran, so a stand-in
# blocks exactly what its SDK code blocked: build, validate and validate-all,
# and not upload, which never ran the SDK's validators. Running one with the
# other xsiam_validator checks instead made it advisory in build, which only
# prints those - a pack DO104 failed would then build and exit 0.
#
# DO104 (Python and PowerShell content must name a docker image) cannot run on a
# pack holding a prompt-backed script:
#
#   - a prompt script (`isllm: true`) runs no code and has no container, which
#     DO104 does not know, so it reports the script as missing an image;
#   - before it can say so, it asks Docker Hub for the newest image of
#     demisto/<subtype> to name in the message. A prompt script's
#     `type: python` carries no subtype, the SDK assumes python2, and there is
#     no demisto/python2 on Docker Hub - demisto's Python 2 image is
#     demisto/python - so the anonymous lookup gets a 401. It raises instead of
#     failing the item, so the whole SDK run dies and no validator reports.
#
# Measured on a real agent pack: every run crashed, and adding `subtype:
# python3` turned the crash into a false DO104 error. Unchanged upstream as of
# SDK 1.39.10. The native rule (missing_docker_image) keeps DO104's condition
# and reach, adds only the prompt exemption, and needs no network - where DO104
# needed Docker Hub to report any finding at all.
SDK_DEFAULTS_CHECKED_NATIVELY = {
    "DO104": check_docker_images,
}

SDK_SELECTED_VALIDATIONS = [
    code for code in SDK_DEFAULT_VALIDATIONS
    if code not in SDK_DEFAULTS_CHECKED_NATIVELY
] + SDK_ADDITIONAL_VALIDATIONS

# How a demisto-sdk run that failed is told apart from one that crashed: a
# failed run printed at least one finding line (SDK_FINDING_LINE_PATTERN,
# below), and a crashed one printed none, so it reported nothing an author or
# agent can act on. Anchored to the whole line shape, not to a bare `[XX000]`,
# which an exception message can quote.
SDK_TRACEBACK_HEADER = "Traceback (most recent call last):"
SDK_EXCEPTION_GROUP_HEADER = "Exception Group Traceback (most recent call last):"
# Every line of an exception group's traceback is prefixed with `|`.
SDK_EXCEPTION_GROUP_PREFIX = re.compile(r"^\s*\| ?")
# A traceback frame inside a validator module names the validator that raised.
SDK_VALIDATOR_FRAME_PATTERN = re.compile(
    r"validators[\\/][A-Z]{2}_validators[\\/]([A-Z]{2}\d{3})_"
)
# An exception line can carry a whole URL or response body.
SDK_CRASH_DETAIL_LIMIT = 300
# pydantic's ValidationError puts what failed on the lines after its own:
# each error's location (`contributors`, `contentItems -> Integration -> 1 ->
# supportedModules`), unindented, then its message, indented.
PYDANTIC_VALIDATION_ERROR = re.compile(r"ValidationError: \d+ validation errors? for \w+$")
PYDANTIC_ERROR_TYPE = re.compile(r"\s*\(type=[^)]*\)$")
SDK_CRASH_RULE = "sdk_crashed"
# One demisto-sdk finding, as it prints it: `<path>: [DS108] - <message>`.
SDK_FINDING_LINE_PATTERN = re.compile(
    r"^(?P<path>\S.*?): \[(?P<code>[A-Z]{2}\d{3})\] - (?P<message>.*)$", re.M
)
# What demisto-sdk logs when the path it was given is not content it can
# read - for a pack, most often a pack_metadata.json it cannot parse. It then
# validates nothing, prints "All validations passed." and exits 0, so the
# line is a failure whatever the exit code (initializer.py, base_content.py).
SDK_INVALID_CONTENT_PATH_PATTERN = re.compile(
    r"^Invalid content path provided: (?P<path>.+?)\. Please provide a valid "
    r"content item or pack path", re.M
)
SDK_PACK_UNREAD_RULE = "sdk_pack_unread"
# What demisto-sdk logs for an item it cannot parse, before it validates
# anything: the file and its parser's error (tools.py get_file), then the
# item (content_item.py, pack.py). It then fails the whole pack as BA102,
# "please refer to the error above", having checked nothing else in it, and
# that error above is untagged and absent from --json.
SDK_STRUCTURE_ISSUE_PATTERN = re.compile(
    r"^(?P<path>\S.*?) has a structure issue of file type \.?(?P<type>\w+)$"
)
SDK_UNPARSED_ITEM_PATTERNS = (
    re.compile(r"^Failed to parse (?P<path>\S.*?): (?P<cause>.*)$"),
    re.compile(r"^(?P<path>\S.*?) - invalid content item$"),
)
# Lines that start the SDK's next message, ending a parser error's detail.
SDK_PARSE_LOG_STARTS = (
    "Failed to parse ", "Could not parse content from ",
    "Invalid content path provided", "Starting validate items",
)
SDK_PARSE_POSITION = re.compile(r"line (\d+), column (\d+)")
SDK_PARSE_ERROR_ABOVE = "please refer to the error above"
SDK_PARSE_FILE_TYPES = {"yml": "YAML", "yaml": "YAML", "json": "JSON"}
# PA128's files, which its message names only as a group.
SDK_PA128_FILES = ("README.md", ".pack-ignore", ".secrets-ignore")

# How long to let HEAD settle before believing it does not resolve. On a Docker
# Desktop bind mount a commit made on the host moments before the container
# starts is often unreadable for a fraction of a second - measured at 4 of 5
# immediate reads - and a single read reported a committed repository as having
# no commit. Past a second it resolved every time.
HEAD_RESOLVE_ATTEMPTS = 5
HEAD_RESOLVE_DELAY_SECONDS = 0.5

# A content directory that is a git worktree or a submodule has a .git FILE,
# `gitdir: <path>`, naming the real git directory somewhere else. A container
# given only the content directory does not have that path, so git fails with
# "fatal: not a git repository: <path>", and demisto-sdk after it: validate
# crashed on HEAD, and upload with "Reference at 'HEAD' does not exist" after
# it had already contacted the tenant. Committing, retrying or `git init` -
# the advice for every other git finding - cannot work here, and mounting the
# main checkout instead of the worktree validates the wrong files, so the cause
# is named as its own finding with the mount that fixes it. A .git file git
# cannot follow at all - unreadable, or not `gitdir: <path>` - is this finding
# too (unusable_gitfile), with the repair in place of a mount.
GITDIR_UNREACHABLE_RULE = "sdk_gitdir_unreachable"
# git for Windows writes the gitfile as `gitdir: C:/Users/...`. POSIX git reads
# that as a relative path, and no Linux container can mount a path that begins
# with a drive letter.
WINDOWS_DRIVE_PATH = re.compile(r"^[A-Za-z]:[\\/]")

# The 'origin' remote given to the temporary repository validate and upload
# create. demisto-sdk reads origin whenever it builds a GitContentConfig - six
# times a run, once per marketplace, fetching demisto/content's core-pack
# lists - and prints "Could not get repository properties: Remote named
# 'origin' didn't exist" each time it is missing. Those six calls pin
# demisto/content, so the URL is read and then discarded. It must parse as
# host/owner/repo (a local path only changes the warning's text), must not
# contain "content" (get_content_path takes that for a fork of demisto/content
# and changes CONTENT_PATH), and must not be demisto/content. `.invalid` never
# resolves, so nothing can reach it. Nothing is fetched from or pushed to it.
TEMP_REPO_ORIGIN_URL = "https://spellbook.invalid/local/packs.git"

# How long to keep trying to remove the temporary repository validate and upload
# create when the content root has none. A single rmtree, its error swallowed,
# once left that repository in the user's content directory through a Docker
# Desktop bind mount - after the 6th pack of a validate-all, so the other 20
# reused its temporary commit instead of each getting a fresh one. A second run
# of the same estate removed it every time, so this is a race the mount
# sometimes loses rather than a permanent refusal, and is waited out like HEAD.
TEMPORARY_GIT_REMOVE_ATTEMPTS = 5
TEMPORARY_GIT_REMOVE_DELAY_SECONDS = 0.5
TEMPORARY_GIT_CLEANUP_RULE = "sdk_git_cleanup_failed"
# The file git names when `git add -A` cannot read it.
GIT_UNREADABLE_FILE_PATTERN = re.compile(
    r"""open\("(?P<open>[^"]+)"\): Permission denied|unable to index file '(?P<index>[^']+)'"""
)

# demisto-sdk colours its finding lines even into a pipe, and the escapes
# landed in --json as `"\x1b[31mPacks/..."` paths, so they are stripped before
# parsing. Its own switch, DEMISTO_SDK_LOG_NO_COLORS, is no fix: in 1.39.5 it
# prints the logger's markup literally instead, `<red>Packs/...`.
ANSI_ESCAPE_PATTERN = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

# google-api-core (2.28.0 on) warns at import time once Google's support for the
# running Python ends within a year - for the image's 3.11 that began on
# 2026-10-24 - and demisto-sdk imports it on every run (tools.py imports
# google.cloud.secretmanager), so each validate and upload printed four lines a
# content author cannot act on: the Python is the image's. Worse, the SDK logs
# to stdout, so on an exit that logged its reason there the warning's echo was
# the last line of stderr, and describe_sdk_failure named
# "warnings.warn(message, FutureWarning)" as the cause.
#
# The module is the one that calls warnings.warn, not google.api_core or the
# client library being imported; PYTHONWARNINGS matches it literally and
# exactly. No message or line number, because both change on 2027-10-31 and
# 2027-11-01. Put ahead of any inherited value, which is applied after it and so
# wins: PYTHONWARNINGS=default brings the warning back.
SDK_WARNING_FILTERS = "ignore::FutureWarning:google.api_core._python_version_support"

# The stages validate_pack runs, as named in validate --json's failed_stages.
STAGE_PYTHON_LINT = "python-lint"
STAGE_UNIT_TESTS = "unit-tests"
STAGE_SDK = "demisto-sdk"
# How the closing "<stages> failed for <pack>" line names each stage.
STAGE_LABELS = {
    STAGE_PYTHON_LINT: "Python lint",
    STAGE_UNIT_TESTS: "unit tests",
    STAGE_SDK: "demisto-sdk",
}


def failed_stages_line(
    pack_name: str, stages: list[str], sdk_codes: list[str] | None = None,
    not_run: list[str] | None = None,
) -> str:
    """The stage line a failed pack ends on, naming every stage that failed.

    A stage line, not the pack's verdict, which the caller gives: so it
    names the stages rather than saying "Validation failed" a second time.

    Args:
        sdk_codes: The codes demisto-sdk failed on, when its own summary
            named none (a BA102): carried here rather than on a line of
            their own, which said the same thing as this one.
        not_run: Stages that did not run rather than failed, such as unit
            tests pytest stopped before running: "failed" said the
            opposite of the finding above it.
    """
    not_run = [stage for stage in dict.fromkeys(not_run or []) if stage in stages]

    def join(names: list[str]) -> str:
        labels = [STAGE_LABELS[stage] for stage in names]
        return labels[0] if len(labels) == 1 else f"{', '.join(labels[:-1])} and {labels[-1]}"

    failed = [stage for stage in dict.fromkeys(stages) if stage not in not_run]
    parts = []
    if failed:
        parts.append(f"{join(failed)} failed")
    if not_run:
        parts.append(f"{join(not_run)} did not run")
    named = " and ".join(parts)
    # A sentence starts with a capital; demisto-sdk is spelt as it is.
    if not named.startswith("demisto-sdk"):
        named = named[0].upper() + named[1:]
    line = f"{named} for {pack_name}"
    if sdk_codes and STAGE_SDK in failed:
        codes = ", ".join(sdk_codes)
        line += f" on: {codes}" if failed == [STAGE_SDK] and not not_run else f" (demisto-sdk on: {codes})"
    return line


def config_flag(config) -> str:
    """" -c <config>" for a configuration other than the default, else "".

    For a command a hint prints: without it, the command copied as printed
    read the default spellbook.yaml and failed with "Configuration file not
    found".
    """
    config = str(config)
    default = Path("spellbook.yaml")
    if config == "spellbook.yaml" or Path(config).resolve() == default.resolve():
        return ""
    return f" -c {shlex.quote(config)}"


def unit_tests_did_not_run(issues: list[ValidationIssue]) -> bool:
    """True when the unit-tests stage's findings say no test ran, and none failed."""
    rules = {issue.rule_name for issue in issues}
    return "unit_tests_not_run" in rules and not rules & {"unit_tests_failed", "unit_tests_timed_out"}


def parse_sdk_findings(output: str, packs_dirname: str = "Packs") -> list[ValidationIssue]:
    """Return demisto-sdk's own finding lines as findings.

    Text output already carries them in the SDK's shape, which the SDK prints
    itself; this is for validate --json, which otherwise reported
    failed_stages ["demisto-sdk"] with nothing in `issues` to say why. The
    SDK's code is the rule_name, being the stable identifier it already is.

    Args:
        output: The SDK's combined stdout and stderr.
        packs_dirname: The packs directory name, stripped from paths so they
            read like every other finding's (<Pack>/...).

    Returns:
        One finding per SDK finding line, in the order printed.
    """
    findings = []
    output = ANSI_ESCAPE_PATTERN.sub("", output)
    for match in SDK_FINDING_LINE_PATTERN.finditer(output):
        parts = Path(match.group("path")).parts
        if len(parts) > 1 and parts[0] == packs_dirname:
            parts = parts[1:]
        findings.append(ValidationIssue(
            rule_name=match.group("code"),
            severity="error",
            file_path=str(Path(*parts)),
            message=match.group("message").strip(),
            consequence=(
                "demisto-sdk's gate fails the pack on it, as the official "
                "content pipeline does"
            ),
            remediation=(
                "the message states what the validator requires; fix the named "
                "file and re-run. The rule_name is the demisto-sdk code to "
                "look up"
                if len(parts) > 1 else
                "the message states what the validator requires of the pack; "
                "fix it and re-run. The rule_name is the demisto-sdk code to "
                "look up"
            ),
        ))
    return findings


def sdk_stage_findings(
    output: str, packs_dirname: str, pack_path: Path,
) -> tuple[list[ValidationIssue], list[ValidationIssue]]:
    """Return the SDK's findings: those it printed in full, and those restated.

    Most finding lines say all there is, so they are only collected for
    --json. Two say less than spellbook can, and are replaced by a finding
    that is also shown: a BA102 "please refer to the error above", by one
    finding per item the SDK could not parse (describe_unparsed_items), and
    PA128, which names its three files only as a group, by one naming the
    files that are missing.

    Returns:
        (findings to collect, findings to show and collect).
    """
    collected, restated = [], []
    unparsed = describe_unparsed_items(output, packs_dirname)
    for finding in parse_sdk_findings(output, packs_dirname):
        if finding.rule_name == "BA102" and SDK_PARSE_ERROR_ABOVE in finding.message and unparsed:
            continue
        if finding.rule_name == "PA128":
            missing = [name for name in SDK_PA128_FILES if not (pack_path / name).is_file()]
            if missing:
                listed = ", ".join(missing)
                finding.message = f"missing {listed} (PA128: {finding.message})"
                finding.remediation = (
                    f"create {'them' if len(missing) > 1 else 'it'} in "
                    f"{pack_path.name}/; an empty file is enough for PA128"
                )
                restated.append(finding)
                continue
        collected.append(finding)
    return collected, restated + unparsed


def describe_unparsed_items(output: str, packs_dirname: str = "Packs") -> list[ValidationIssue]:
    """Return a BA102 finding for each item demisto-sdk could not parse.

    Each names the item's file, and the parser's error and line when the
    SDK logged them, where the SDK's own BA102 named only the pack.

    Args:
        output: The SDK's combined stdout and stderr.
        packs_dirname: The packs directory name, stripped from paths.

    Returns:
        One finding per item, in the order logged.
    """
    lines = ANSI_ESCAPE_PATTERN.sub("", output).splitlines()
    structure: dict[str, tuple[str, list[str]]] = {}
    items: dict[str, str] = {}
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        issue = SDK_STRUCTURE_ISSUE_PATTERN.match(line)
        if issue:
            detail = []
            while index < len(lines) and lines[index].strip() and not (
                lines[index].startswith(SDK_PARSE_LOG_STARTS)
                or SDK_STRUCTURE_ISSUE_PATTERN.match(lines[index])
                or SDK_FINDING_LINE_PATTERN.match(lines[index])
                or any(p.match(lines[index]) for p in SDK_UNPARSED_ITEM_PATTERNS)
            ):
                detail.append(lines[index])
                index += 1
            structure[issue.group("path")] = (issue.group("type"), detail)
            continue
        for pattern in SDK_UNPARSED_ITEM_PATTERNS:
            item = pattern.match(line)
            if item:
                cause = item.groupdict().get("cause") or ""
                if cause.strip() in ("", "None"):
                    cause = items.get(item.group("path"), "")
                items[item.group("path")] = cause.strip()
                break

    def shown(path: str) -> str:
        parts = Path(path).parts
        return str(Path(*parts[1:])) if len(parts) > 1 and parts[0] == packs_dirname else path

    findings = []
    for item, cause in items.items():
        broken = next(
            ((path, found) for path, found in structure.items()
             if path == item or path.startswith(item.rstrip("/") + "/")),
            None,
        )
        line_number = None
        if broken is not None:
            path, (file_type, detail) = broken
            name = Path(path).name
            said = "; ".join(
                text.strip() for text in detail if not text.strip().startswith("in \"")
            )
            positions = SDK_PARSE_POSITION.findall("\n".join(detail))
            where = ""
            if positions:
                line_number = int(positions[-1][0])
                where = f" (line {positions[-1][0]}, column {positions[-1][1]})"
            kind = SDK_PARSE_FILE_TYPES.get(file_type.lower(), file_type)
            file_path = shown(path)
            message = f"is not valid {kind}, so demisto-sdk cannot parse the item: {said}{where}"
            remediation = (
                f"correct {name}" + (f" at line {positions[-1][0]}" if positions else "")
                + ", and re-run"
            )
        elif cause:
            file_path = shown(item)
            message = f"demisto-sdk cannot parse this item: {cause}"
            remediation = "the message names what the item lacks; correct it and re-run"
        else:
            file_path = shown(item)
            message = "demisto-sdk cannot parse this item, and gives no reason"
            remediation = (
                "check its YAML has every key its content type requires - a "
                "script needs `type`, for one - and re-run"
            )
        findings.append(ValidationIssue(
            rule_name="BA102",
            severity="error",
            file_path=file_path,
            line_number=line_number,
            message=message,
            consequence=(
                "demisto-sdk stops at an item it cannot parse, so it checked "
                "nothing else in the pack; the store's CI fails it the same "
                "way (BA102)"
            ),
            remediation=remediation,
        ))
    return findings


def _fatal_traceback(output: str) -> tuple[str, str, list[str]]:
    """Return the exception that stopped the run, and the validator it was in.

    The LAST traceback is the fatal one - a chained exception prints several,
    and the first was handled. A traceback Python printed as "Exception ignored
    in ..." (an atexit hook, a destructor) was survived, so it is skipped. An
    exception group's lines carry a `|` prefix, which is removed so its
    structure reads like any other traceback's.

    The validator is named only from a frame of the fatal traceback that is
    not import-time (`in <module>`): demisto-sdk imports every validator module
    at start-up whatever is selected, so a module that fails to load has not
    been run against any item. And only a selected validator is named, since
    a frame in an unselected one is a helper it lent, not the check that ran.

    A pydantic ValidationError names nothing but the model on its own line,
    so the field locations and messages after it are kept with it.

    Returns:
        (exception line, validator code, the last part of each pydantic
        error's location); the strings may be "" and the list empty.
    """
    lines = output.splitlines()
    headers = []
    for number, line in enumerate(lines):
        bare = line.strip().lstrip("+ ")
        is_group = bare.startswith(SDK_EXCEPTION_GROUP_HEADER)
        if not (line.startswith(SDK_TRACEBACK_HEADER) or is_group):
            continue
        previous = next(
            (lines[k].strip() for k in range(number - 1, -1, -1) if lines[k].strip()),
            "",
        )
        if previous.startswith("Exception ignored"):
            continue
        headers.append((number, is_group))
    if not headers:
        return "", "", []

    start, is_group = headers[-1]
    block = lines[start + 1:]
    if is_group:
        block = [SDK_EXCEPTION_GROUP_PREFIX.sub("", line) for line in block]

    exception = ""
    frames = []
    fields = []
    for index, line in enumerate(block):
        if not line.strip():
            continue
        if line[0].isspace():
            frames.append(line)
            continue
        # loguru's backtrace marks a frame with an unindented `> File ...`,
        # and a group draws its separators with `+`; neither is the exception.
        if line.startswith((">", "+")):
            continue
        exception = line.strip()
        if PYDANTIC_VALIDATION_ERROR.search(exception):
            errors = _pydantic_errors(block[index + 1:])
            if errors:
                exception += ": " + "; ".join(f"{where} - {what}" for where, what in errors)
                fields = [where.split(" -> ")[-1] for where, _ in errors]
        break

    validator = ""
    for frame in frames:
        if frame.rstrip().endswith("in <module>"):
            continue
        match = SDK_VALIDATOR_FRAME_PATTERN.search(frame)
        if match and match.group(1) in SDK_SELECTED_VALIDATIONS:
            validator = match.group(1)
    return exception, validator, fields


def _pydantic_errors(lines: list[str]) -> list[tuple[str, str]]:
    """Read pydantic's (location, message) pairs from the lines after its header."""
    errors = []
    location = None
    for line in lines:
        if not line.strip():
            break
        if not line[0].isspace():
            if location is not None:
                break
            location = line.strip()
            continue
        if location is None:
            break
        errors.append((location, PYDANTIC_ERROR_TYPE.sub("", line.strip())))
        location = None
    return errors


def describe_sdk_failure(
    pack_name: str, returncode: int, output: str, pack_path: Path | None = None,
) -> ValidationIssue | None:
    """Return a finding for a demisto-sdk run that failed without reporting one.

    A non-zero exit that printed at least one `[XX000]` finding is an ordinary
    failure, and the SDK's own lines already name the file and the code. A
    non-zero exit that printed none is the SDK failing to finish. That used to
    surface as a raw traceback and "Validation failed for <pack>", with no
    tagged line and nothing in --json - so an agent fixed whatever else was
    listed, re-ran, hit the same wall, and had nothing to key on.

    Args:
        pack_name: The pack being validated.
        returncode: The SDK's exit status.
        output: Its stdout and stderr, combined.
        pack_path: The pack's directory. When a pydantic error names a field
            spellbook's own checks also report on, the fix points at that
            finding: the SDK crashing on it is the content's fault, not the
            SDK's.

    Returns:
        The finding, or None when the run passed or reported findings of its own.
    """
    output = ANSI_ESCAPE_PATTERN.sub("", output)
    if returncode == 0 or SDK_FINDING_LINE_PATTERN.search(output):
        return None

    def clip(text: str) -> str:
        if len(text) <= SDK_CRASH_DETAIL_LIMIT:
            return text
        return text[:SDK_CRASH_DETAIL_LIMIT] + "..."

    lines = output.splitlines()
    # A killed run is described as killed even when an earlier, handled
    # traceback is in the output: that traceback did not stop it.
    exception, validator, fields = ("", "", []) if returncode < 0 else _fatal_traceback(output)
    related = _findings_naming(pack_path, fields) if fields and pack_path else []

    consequence = (
        "none of demisto-sdk's checks reported, so the pack is unvalidated "
        "rather than failed on a finding; fixing unrelated issues will not "
        "clear this unless the exception names one of their files"
    )
    do_not_route_around = "Do not edit valid content to route around it."

    if exception and related:
        where = f" in {validator}" if validator else ""
        message = f"demisto-sdk crashed{where} before reporting any finding: {clip(exception)}"
        # Every one of them: which of several the SDK tripped on first, its
        # location (an index into the pack's items) does not say.
        rules = " and ".join(dict.fromkeys(issue.rule_name for issue in related))
        files = " and ".join(dict.fromkeys(issue.file_path for issue in related))
        several = len(related) > 1
        consequence = (
            "none of demisto-sdk's checks reported, so the pack is unvalidated "
            f"rather than failed on a finding; it clears once the {rules} "
            f"finding{'s are' if several else ' is'} fixed"
        )
        remediation = (
            f"spellbook's own {rules} finding{'s' if several else ''} on "
            f"{files} name{'' if several else 's'} the same field and how to "
            f"fix it; fix {'them' if several else 'that'} and re-run. The "
            f"pack's content is at fault here, not demisto-sdk"
        )
    elif exception:
        where = f" in {validator}" if validator else ""
        message = f"demisto-sdk crashed{where} before reporting any finding: {clip(exception)}"
        remediation = "the exception names the cause. "
        if validator:
            remediation += (
                f"It was raised inside {validator}, so an item {validator} "
                f"checks triggered it. "
            )
        remediation += (
            "If it points at a file in this pack, check that file is "
            "well-formed; otherwise it is a fault in demisto-sdk or its "
            "environment - re-run once, and if it repeats, report it with the "
            f"output above. {do_not_route_around}"
        )
    elif returncode < 0:
        message = (
            f"demisto-sdk was killed by signal {-returncode} before reporting "
            f"any finding"
        )
        # No exception here, so the crash wording about one does not fit.
        consequence = (
            "demisto-sdk was stopped before it checked anything, so the pack "
            "is unvalidated rather than failed"
        )
        remediation = (
            "most often the container ran out of memory; raise Docker's "
            "memory limit (Docker Desktop: Settings > Resources, or docker "
            "run's --memory) and re-run"
        )
    else:
        last = next((line.strip() for line in reversed(lines) if line.strip()), "")
        message = f"demisto-sdk exited with code {returncode} without reporting any finding"
        if last:
            message += f": {clip(last)}"
        remediation = (
            "demisto-sdk printed no traceback, so its output above is all the "
            "detail there is; re-run once, and if it repeats, report it with "
            f"that output. {do_not_route_around}"
        )

    return ValidationIssue(
        rule_name=SDK_CRASH_RULE,
        severity="error",
        file_path=pack_name,
        message=message,
        consequence=consequence,
        remediation=remediation,
    )


# demisto-sdk's summary line when it names no failing code. A pass prints it so
# too, and validate drops it then (SDK_VALIDATE_PASS_PATTERNS); a failure that
# prints it - a BA102 for a file the SDK cannot parse - leaves the reader with
# a summary that names nothing, so the codes are named after it.
SDK_SUMMARY_WITHOUT_CODES = re.compile(
    r"^The following errors were thrown as a part of this pr: \.$", re.M
)

# The keys holding an item's version range, as demisto-sdk's parsers read them
# from a YAML and a JSON item. BA118, in the default selection, reads both of
# every item as a version (packaging's Version), and one it cannot parse raises
# inside the validator: the run dies before any finding, with a traceback
# naming no file. Read first, so the file is named instead. An empty
# toversion is not read - the SDK puts its default in its place - and nor is an
# empty fromversion on an XSIAM item, which ContentItemXSIAM's validator
# replaces with its minimum version. An empty fromversion on any other item is
# read, and crashes the SDK.
ITEM_VERSION_KEYS = {
    ".yml": ("fromversion", "toversion"),
    ".yaml": ("fromversion", "toversion"),
    ".json": ("fromVersion", "toVersion"),
}
# The folders of demisto-sdk's ContentItemXSIAM items (content_graph/objects).
XSIAM_ITEM_FOLDERS = {
    "AssetsModelingRules", "CaseLayoutRules", "CorrelationRules", "LayoutRules",
    "ModelingRules", "ParsingRules", "Triggers", "XDRCTemplates",
    "XSIAMDashboards", "XSIAMReports",
}
# Folders inside a content folder that hold no content items.
NON_ITEM_FOLDERS = {"test_data", "doc_files", "doc_imgs"}
UNPARSEABLE_VERSION_RULE = "unparseable_item_version"


def codes_unnamed_by_summary(output: str) -> list[str]:
    """Return the codes a failed run reported, when its summary names none."""
    output = ANSI_ESCAPE_PATTERN.sub("", output)
    if not SDK_SUMMARY_WITHOUT_CODES.search(output):
        return []
    codes = []
    for match in SDK_FINDING_LINE_PATTERN.finditer(output):
        if match.group("code") not in codes:
            codes.append(match.group("code"))
    return codes


def unparseable_item_versions(pack_path: Path) -> list[ValidationIssue]:
    """Return a finding for each item version demisto-sdk could not parse.

    Only content items are read: a file directly in a content folder, or in an
    item's own folder beside it - not pack_metadata.json, release notes or
    test data. A file that does not parse is left to demisto-sdk, which names
    it itself.
    """
    issues = []
    candidates = sorted(pack_path.glob("*/*")) + sorted(pack_path.glob("*/*/*"))
    for path in candidates:
        relative = path.relative_to(pack_path)
        if not path.is_file() or path.suffix not in ITEM_VERSION_KEYS:
            continue
        if any(part.startswith(".") or part in NON_ITEM_FOLDERS for part in relative.parts):
            continue
        try:
            text = path.read_text(encoding="utf-8")
            data = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
        except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError):
            continue
        if not isinstance(data, dict):
            continue
        defaulted_when_empty = (
            ("toversion", "toVersion", "fromversion", "fromVersion")
            if relative.parts[0] in XSIAM_ITEM_FOLDERS
            else ("toversion", "toVersion")
        )
        for key in ITEM_VERSION_KEYS[path.suffix]:
            value = data.get(key)
            if not isinstance(value, str) or (key in defaulted_when_empty and not value):
                continue
            try:
                Version(value)
            except InvalidVersion:
                issues.append(ValidationIssue(
                    rule_name=UNPARSEABLE_VERSION_RULE,
                    severity="error",
                    file_path=f"{pack_path.name}/{relative.as_posix()}",
                    message=f"{key} {value!r} is not a version",
                    consequence=(
                        "demisto-sdk reads it as a version and stops with a "
                        "traceback naming no file, so none of its checks run "
                        "on the pack"
                    ),
                    remediation=(
                        f"set {key} to a version of the form X.Y.Z, for "
                        "example 8.4.0"
                        if key.startswith("from")
                        else f"remove {key}, which leaves no upper bound, or "
                        "set it to a version of the form X.Y.Z"
                    ),
                ))
    return issues


def describe_unread_pack(
    pack_name: str, output: str, pack_path: Path | None = None,
) -> ValidationIssue | None:
    """Return a finding when demisto-sdk could not read the pack at all.

    It says so in one logged line and then reports "All validations passed."
    with exit code 0, so the run looked like a pass: a pack_metadata.json
    saved with a byte-order mark, as Windows PowerShell 5.1 writes it,
    validated and built clean while the SDK had checked nothing in it.

    Args:
        pack_name: The pack being validated.
        output: demisto-sdk's stdout and stderr, combined.
        pack_path: The pack's directory. Its pack_metadata.json is the usual
            cause, and spellbook's own finding on it is what the fix names.

    Returns:
        The finding, or None when the SDK read the pack.
    """
    match = SDK_INVALID_CONTENT_PATH_PATTERN.search(
        ANSI_ESCAPE_PATTERN.sub("", output)
    )
    if match is None:
        return None
    metadata_issues = (
        XSIAMValidator(pack_path.parent)._check_pack_metadata_readable(pack_path)
        if pack_path is not None else []
    )
    if metadata_issues:
        cause = metadata_issues[0]
        remediation = (
            f"correct pack_metadata.json as its {cause.rule_name} finding says "
            f"({cause.message}), and re-run"
        )
    else:
        remediation = (
            "demisto-sdk's lines above name the file it could not read; "
            "correct it and re-run"
        )
    return ValidationIssue(
        rule_name=SDK_PACK_UNREAD_RULE,
        severity="error",
        file_path=pack_name,
        message=(
            f"demisto-sdk could not read {match.group('path')} as a pack, so "
            f"it checked nothing in it"
        ),
        consequence=(
            "demisto-sdk still prints \"All validations passed.\" and exits 0, "
            "so the pack is unvalidated rather than passed, and build "
            "refuses it"
        ),
        remediation=remediation,
    )


def _findings_naming(pack_path: Path, fields: list[str]) -> list[ValidationIssue]:
    """Return spellbook's own error findings on the pack that name one of fields.

    A field matches a finding whose file is named after it or whose message
    opens with it, ignoring case: `contributors` is CONTRIBUTORS.json, and
    supported_modules_invalid's message opens with `supportedModules`.
    """
    wanted = [field.lower() for field in fields if field and not field.isdigit()]
    return [
        issue
        for issue in XSIAMValidator(pack_path.parent).validate_pack(pack_path.name)
        if issue.severity == "error" and any(
            Path(issue.file_path).stem.lower() == field
            or issue.message.lower().startswith(field)
            for field in wanted
        )
    ]


def unreachable_gitdir(content_root: Path) -> tuple[str, str] | None:
    """Return the git directory content_root/.git names, when it is not there.

    Reads the gitfile only; runs no git, so it is safe before anything else
    touches the repository. A .git directory, no .git and a gitdir that exists
    return None, as do an unreadable file and one with no gitdir line, which
    unusable_gitfile judges instead.

    Returns:
        (gitdir as written, kind), kind being "worktree" for an absolute
        `<repository>/worktrees/<name>`, "relative-worktree" for one written
        relative to the worktree (git worktree add --relative-paths),
        "windows-worktree" for a worktree git for Windows recorded by drive
        letter, "windows" for any other drive-letter path (a clone made with
        --separate-git-dir, say), and "other" for anything else, such as a
        submodule's `../.git/modules/<name>`. None when there is nothing to
        report.
    """
    dotgit = content_root / ".git"
    if not dotgit.is_file():
        return None
    try:
        lines = dotgit.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    first = lines[0].strip() if lines else ""
    if not first.startswith("gitdir:"):
        return None
    gitdir = first[len("gitdir:"):].strip()
    if not gitdir:
        return None
    # Relative to the directory holding the gitfile, as git resolves it.
    target = Path(gitdir)
    if not target.is_absolute():
        target = content_root / gitdir
    if target.exists():
        return None

    parts = gitdir.replace("\\", "/").rstrip("/").split("/")
    # By shape first, then by path style: a relative-paths worktree is still a
    # worktree, a submodule's gitdir is never under worktrees/, and a drive
    # letter says where the git directory is, not what the checkout is.
    is_worktree = len(parts) >= 3 and parts[-2] == "worktrees"
    if WINDOWS_DRIVE_PATH.match(gitdir):
        return gitdir, "windows-worktree" if is_worktree else "windows"
    if is_worktree and gitdir.startswith("/"):
        return gitdir, "worktree"
    if is_worktree and parts[0] == "..":
        return gitdir, "relative-worktree"
    return gitdir, "other"


def unusable_gitfile(content_root: Path) -> tuple[str, str] | None:
    """Return why content_root/.git is a file git cannot follow, or None.

    git follows a .git file only when it can read it and it starts with
    exactly `gitdir: ` and a path; otherwise git stops ("invalid gitfile
    format", "error opening"), and so does every command after it. These are
    the files unreachable_gitdir has no gitdir to judge. Committing, the
    advice for a repository whose HEAD does not resolve, cannot help until
    the file is repaired, so they are named by what the file holds rather
    than by git's error. Reads the file only, as unreachable_gitdir does.

    Returns:
        ("unreadable", the operating system's reason) or ("malformed", what
        is wrong with its content). None for a .git directory, no .git, or a
        gitfile git can follow, reachable or not.
    """
    dotgit = content_root / ".git"
    if not dotgit.is_file():
        return None
    try:
        raw = dotgit.read_bytes()
    except OSError as error:
        return "unreadable", error.strerror or str(error)
    prefix = b"gitdir: "
    if not raw.strip():
        return "malformed", "it is empty"
    if not raw.startswith(prefix):
        return "malformed", "it does not start with `gitdir: `"
    if not raw[len(prefix):].strip():
        return "malformed", "it names no path after `gitdir: `"
    return None


def gitdir_unreachable_issue(
    content_root: Path, file_path: str, consequence: str, writable: bool = False
) -> ValidationIssue | None:
    """Return the finding for a .git that names a git directory not there.

    Or one git cannot follow at all (unusable_gitfile), checked first: git
    reads nothing else in it, whatever its first line names.

    Args:
        content_root: The directory holding the .git.
        file_path: Where the finding is reported (the pack, or the .git).
        consequence: What the caller cannot do because of it.
        writable: The caller commits and tags, so a read-only mount is not
            enough.

    Returns:
        The sdk_gitdir_unreachable finding, or None when the .git is neither
        a gitfile naming a missing directory nor one git cannot follow.
    """
    unusable = unusable_gitfile(content_root)
    if unusable is not None:
        problem, detail = unusable
        repaired = (
            "Committing cannot help: git reaches the repository through this "
            "file, so it cannot commit either"
        )
        if problem == "unreadable":
            message = f"the content directory's .git is a file git cannot read: {detail}"
            remediation = (
                "give the user spellbook runs as read access to .git - in "
                "Docker, the container's user - or restore it from the "
                f"checkout it came from. {repaired}"
            )
        else:
            message = (
                f"the content directory's .git is a file git cannot follow: "
                f"{detail}, and git reads one only as `gitdir: <path to the "
                f"git directory>`"
            )
            remediation = (
                "restore .git from the checkout it came from - for a worktree, "
                "running `git worktree repair` with no path in the main repository "
                f"rewrites it - or re-clone the repository. {repaired}"
            )
        return ValidationIssue(
            rule_name=GITDIR_UNREACHABLE_RULE,
            severity="error",
            file_path=file_path,
            message=message,
            consequence=consequence,
            remediation=remediation,
        )

    found = unreachable_gitdir(content_root)
    if found is None:
        return None
    gitdir, kind = found

    ups = 0
    for part in gitdir.replace("\\", "/").split("/"):
        if part != "..":
            break
        ups += 1
    levels = "one level" if ups == 1 else f"{ups} levels"
    # A clause about the host, not this run: read bare, "Outside Docker, it
    # was moved or deleted" sounded like a statement of what had happened.
    moved = (
        "If the path is missing on the host too, the git directory was moved "
        "or deleted"
    )

    if kind == "worktree":
        repository = gitdir.rstrip("/").rsplit("/", 2)[0]
        # Only this mount is extra and can be read-only; the others below
        # replace the content mount, which build and upload write into. The
        # note travels with it, so the --tag run does not repeat the validate
        # run's read-only mount and then fail to write.
        if writable:
            mount = (
                f"-v \"{repository}:{repository}\" (read-write: --tag commits "
                f"and tags in it)"
            )
        else:
            mount = (
                f"-v \"{repository}:{repository}:ro\" (drop :ro for bump-version "
                f"or set-version --tag, which commit and tag in it)"
            )
        message = (
            f"the content directory is a git worktree whose repository is not "
            f"reachable here: .git points to {gitdir}, which does not exist"
        )
        remediation = (
            f"add the main repository's .git at the same absolute path, "
            f"{mount}, or run "
            f"spellbook outside Docker. Mounting the main checkout in place of "
            f"this worktree would use the main checkout's files, not this "
            f"worktree's. {moved}: `git worktree repair` in the main repository "
            f"relinks a moved worktree"
        )
    elif kind == "relative-worktree":
        message = (
            f"the content directory is a git worktree whose repository is not "
            f"reachable here: .git points to {gitdir}, relative to the "
            f"worktree, which does not exist"
        )
        remediation = (
            f"the repository is {levels} above the worktree, outside the "
            f"mount: mount the directory that holds both rather than the "
            f"worktree alone, and set -w to the worktree inside it, e.g. "
            f"-v \"<that directory>:/work\" -w \"/work/<the worktree's path in "
            f"it>\". {moved}: `git worktree repair` in the "
            f"main repository relinks a moved worktree"
        )
    elif kind == "windows-worktree":
        message = (
            f"the content directory is a git worktree made by git for Windows: "
            f".git points to {gitdir}, a Windows path that does not exist here"
        )
        remediation = (
            "a Linux container cannot mount a drive-letter path where git "
            "looks for it, so no -v fixes this: run spellbook outside Docker, "
            "from source, or run it on a checkout that is not a worktree, such "
            f"as a clone of the repository. {moved}: `git worktree repair` in "
            "the main repository relinks a moved worktree"
        )
    elif kind == "windows":
        # Not a worktree, so `git worktree repair` does nothing and "use a
        # clone" may already be true: its git directory is kept outside it,
        # by a Windows path, as `git clone --separate-git-dir` leaves it.
        message = (
            f"the content directory's .git points to {gitdir}, a Windows path "
            f"that does not exist here: its git directory is kept outside the "
            f"checkout"
        )
        remediation = (
            "a Linux container cannot mount a drive-letter path where git "
            "looks for it, so no -v fixes this: run spellbook outside Docker, "
            "from source, or run it on a checkout whose git directory is "
            "inside it, such as a clone made without --separate-git-dir. "
            f"{moved}"
        )
    else:
        message = (
            f"the content directory's .git points to {gitdir}, which does not "
            f"exist here"
        )
        if ups:
            remediation = (
                f"the path is relative and leads {levels} above this directory, "
                f"outside the mount: mount the repository this directory belongs to (for a "
                f"submodule, the superproject) and set -w to this directory "
                f"inside it, e.g. -v \"<that repository>:/work\" "
                f"-w \"/work/<this directory's path in it>\", or run "
                f"spellbook outside Docker. {moved}"
            )
        elif gitdir.startswith("/"):
            # Not the git directory alone: a submodule's names its working
            # tree relative to itself (core.worktree), which must exist too.
            remediation = (
                f"mount the repository this directory belongs to (for a "
                f"submodule, the superproject) at its own absolute path and set "
                f"-w to this directory inside it, so that path exists, or run "
                f"spellbook outside Docker. {moved}"
            )
        else:
            remediation = (
                "the path is inside this directory, so no mount is missing: "
                "the git directory was moved or deleted. Restore it, or work "
                "from a fresh clone"
            )

    return ValidationIssue(
        rule_name=GITDIR_UNREACHABLE_RULE,
        severity="error",
        file_path=file_path,
        message=message,
        consequence=consequence,
        remediation=remediation,
    )


def _make_writable_and_retry(func, path, exc) -> None:
    """rmtree error handler: clear a read-only bit and repeat the failed removal.

    Git writes its object files read-only. Linux and macOS unlink them anyway,
    but Windows - a source install - refuses, so the file is made writable and
    the call repeated. A removal that still fails propagates, and
    remove_temporary_git_dir waits and starts again.

    `exc` is the exception under onexc (3.12+) and an exc_info tuple under
    onerror, which 3.11 - the image's Python - still requires.
    """
    error = exc[1] if isinstance(exc, tuple) else exc
    if isinstance(error, FileNotFoundError):
        # Gone already - whatever the removal was racing got there first.
        return
    # Only the removals are worth repeating. rmtree reports its os.open and
    # os.scandir failures here too, and calling those again removes nothing.
    if func not in (os.unlink, os.remove, os.rmdir):
        raise error
    try:
        os.chmod(path, os.lstat(path).st_mode | stat.S_IWUSR)
    except OSError:
        raise error
    func(path)


def remove_temporary_git_dir(git_dir: Path) -> ValidationIssue | None:
    """Remove the .git spellbook created for demisto-sdk, or name it if it stays.

    This was one rmtree with every error swallowed. When it failed, the
    repository stayed in the user's content directory with nothing said, and
    from then on spellbook took it for the user's own: it set up no fresh one
    and validated against the leftover commit. Retrying covers the transient
    failure; the finding covers the rest, because a leftover only the user can
    delete must at least be named.

    Args:
        git_dir: The .git directory spellbook initialised.

    Returns:
        None once it is gone, else a warning naming it.
    """
    handler = "onexc" if sys.version_info >= (3, 12) else "onerror"
    error: OSError | None = None
    for attempt in range(TEMPORARY_GIT_REMOVE_ATTEMPTS):
        if attempt:
            time.sleep(TEMPORARY_GIT_REMOVE_DELAY_SECONDS)
        try:
            shutil.rmtree(git_dir, **{handler: _make_writable_and_retry})
        except OSError as e:
            error = e
        if not os.path.lexists(git_dir):
            return None

    # Named relative to where spellbook ran: in the image that is the content
    # directory, and /content/... is a path only the container has.
    shown = display_path(git_dir)
    place = (
        f".git in your content directory ({git_dir} as spellbook saw it)"
        if shown == ".git" else shown
    )
    content_dir = display_path(git_dir.parent)
    return ValidationIssue(
        rule_name=TEMPORARY_GIT_CLEANUP_RULE,
        severity="warning",
        file_path=shown,
        message=(
            "could not remove the temporary git repository spellbook created "
            f"for demisto-sdk after {TEMPORARY_GIT_REMOVE_ATTEMPTS} attempts"
            + (f": {error}" if error else "")
        ),
        consequence=(
            "until it is deleted, every later validate or upload - including "
            f"the rest of a validate-all - treats "
            f"{'the content directory' if content_dir == '.' else content_dir} as a git "
            "repository instead of creating a fresh temporary one: a complete "
            "leftover is reused, and one the removal emptied part-way fails "
            "every run"
        ),
        remediation=(
            f"delete {place} by hand before the next run; it holds only "
            "spellbook's temporary commit, so nothing of yours is lost"
        ),
    )


# git names the refused repository as `... in repository at '<path>'`.
UNSAFE_REPOSITORY_PATH = re.compile(r"repository at '([^']+)'")


def unsafe_repository_issue(file_path: str, refusal: str) -> ValidationIssue:
    """A finding for git refusing a repository another user owns.

    The fix outside Docker comes first, as git itself gives it. The image
    marks every path safe in its system gitconfig, which a mounted
    ~/.gitconfig adds to rather than replaces, so in the image this means
    that file was not read at all.
    """
    reason = refusal[len("fatal: "):] if refusal.startswith("fatal: ") else refusal
    match = UNSAFE_REPOSITORY_PATH.search(refusal)
    path = match.group(1) if match else "<the repository's path>"
    return ValidationIssue(
        rule_name="sdk_git_unsafe_repository",
        severity="error",
        file_path=file_path,
        message=f"git refused to read the content repository: {reason}",
        consequence=(
            "git will not read a repository another user owns until it is "
            "marked safe, and demisto-sdk reads it next, so the pack cannot "
            "be validated; the repository itself is fine"
        ),
        remediation=(
            f"outside Docker, mark it safe: git config --global --add "
            f"safe.directory {path}. The image already marks every path safe "
            f"in its system gitconfig, so in Docker this means that file was "
            f"not read (GIT_CONFIG_NOSYSTEM or GIT_CONFIG_SYSTEM is set): "
            f"unset it, or pass -e GIT_CONFIG_COUNT=1 -e "
            f"GIT_CONFIG_KEY_0=safe.directory -e GIT_CONFIG_VALUE_0='*'"
        ),
    )


class _NoZip:
    """build's result for a pack built as configured, without a zip.

    packaging.create_zip: false is a documented switch, and build reported
    it as "Build failed", exit 1, after validation had passed; build --all
    counted every pack as failed. This is a success with no file to name,
    so it is true, and None stays the failure it was.
    """

    def __bool__(self) -> bool:
        return True

    def __repr__(self) -> str:
        return "NO_ZIP"


NO_ZIP = _NoZip()


class UnreadablePackMetadata(Exception):
    """A pack_metadata.json exists but cannot be parsed.

    Raised rather than warned, because the caller that swallowed it went on to
    WRITE. read_pack_metadata used to return a synthetic
    {"name": ..., "currentVersion": "1.0.0"} stub on a parse error, and
    update_pack_metadata then applied its changes to that stub and dumped it
    over the real file - deleting description, support, author, categories,
    tags, useCases, keywords, marketplaces and dependencies, and regressing the
    version, while printing [OK] and exiting 0.

    One trailing comma in a hand-edited file was enough. An empty file did it
    with no warning at all, because the emptiness check fell through to the
    same stub silently.

    The invariant this restores: never write a document that was not
    successfully read.
    """


# A HOME for demisto-sdk when the user's own cannot be written; made once a run.
_fallback_home: str | None = None


def sdk_environment(content_root: Path) -> dict[str, str]:
    """Return the environment demisto-sdk runs in.

    The content root, which it otherwise resolves wrongly, and the warning
    filters in SDK_WARNING_FILTERS ahead of any the caller set.

    And a HOME it can write. demisto-sdk creates ~/.demisto-sdk for its log
    before anything else, and README_CICD.md's fix for a runner whose UID is
    not 1000 - docker run --user $(id -u):$(id -g) - gives a user the image
    has no entry for, whose HOME is /. Every validating run then crashed on
    "Permission denied: '/.demisto-sdk'" as an SDK fault. A HOME that cannot
    be written is replaced, for demisto-sdk only, by a temporary directory,
    removed when spellbook exits.
    """
    global _fallback_home
    env = os.environ.copy()
    env["CONTENT_PATH"] = str(content_root)
    env["DEMISTO_SDK_CONTENT_PATH"] = str(content_root)
    inherited = env.get("PYTHONWARNINGS")
    env["PYTHONWARNINGS"] = (
        f"{SDK_WARNING_FILTERS},{inherited}" if inherited else SDK_WARNING_FILTERS
    )
    home = env.get("HOME")
    if home is not None and not os.access(home, os.W_OK):
        if _fallback_home is None or not os.access(_fallback_home, os.W_OK):
            _fallback_home = tempfile.mkdtemp(prefix="spellbook-home-")
            atexit.register(shutil.rmtree, _fallback_home, ignore_errors=True)
        env["HOME"] = _fallback_home
    return env


class PackBuilder:
    """Builds and packages Cortex Platform content packs."""

    def __init__(self, config_path: str = "spellbook.yaml"):
        """
        Initialise the pack builder.

        Args:
            config_path: Path to the spellbook configuration file.
        """
        self.config_path = Path(config_path)
        self.base_dir = self.config_path.parent if self.config_path.parent != Path(".") else Path(".")
        self.config = self._load_config(config_path)
        # What the most recent validate_pack call found, and which of its
        # stages failed. The boolean it returns cannot carry either, and a
        # --json caller needs them as data rather than as prose on stderr.
        self.last_stage_issues: list[ValidationIssue] = []
        self.last_failed_stages: list[str] = []
        # The stages it did not run because spellbook.yaml switched them off.
        self.last_skipped_stages: list[str] = []
        self._config_warned = False

        repo_root = self.base_dir.resolve()

        self.packs_dir = directory_inside(
            config_path, repo_root, "packs_directory",
            self.config.get("packs_directory", "Packs"),
        )
        self.artifacts_dir = directory_inside(
            config_path, repo_root, "artifacts_directory",
            self.config.get("artifacts_directory", "artifacts"),
        )

        self.version_manager = VersionManager(
            self.config.get("version_tag_pattern", "{pack_name}-v{version}")
        )

    def _load_config(self, config_path: str) -> dict:
        """Load configuration from YAML file; raises InvalidConfig."""
        return load_config(config_path)
    
    def check_config_exists(self) -> bool:
        """Check if the configuration file exists."""
        return self.config_path.exists()
    
    def check_packs_dir_exists(self) -> bool:
        """Check if the Packs directory exists."""
        return self.packs_dir.exists()

    def discover_packs(self) -> list[str]:
        """
        Discover all content packs in the packs directory.

        Returns:
            List of pack names found.
        """
        if not self.packs_dir.exists():
            return []

        packs = []
        exclude = self.config.get("exclude_packs", [])
        exclude_set = set(exclude + EXCLUDED_PACKS)

        for item in self.packs_dir.iterdir():
            if item.is_dir() and item.name not in exclude_set:
                metadata_file = item / "pack_metadata.json"
                if metadata_file.exists():
                    packs.append(item.name)

        return sorted(packs)

    def get_pack_path(self, pack_name: str) -> Path:
        """Get the full path to a pack directory.

        Raises:
            ValueError: If pack_name traverses outside the packs directory.
        """
        candidate = (self.packs_dir / pack_name).resolve()
        try:
            candidate.relative_to(self.packs_dir.resolve())
        except ValueError:
            raise ValueError(
                f"Invalid pack name '{pack_name}': it points outside "
                f"{self.packs_dir.name}/"
            )
        return candidate

    def pack_exists(self, pack_name: str) -> bool:
        """
        Check if a pack exists and has valid metadata.

        Args:
            pack_name: Name of the pack to check.

        Returns:
            True if pack exists with pack_metadata.json, False otherwise.
        """
        pack_path = self.get_pack_path(pack_name)
        metadata_path = pack_path / "pack_metadata.json"
        return pack_path.exists() and metadata_path.exists()

    def validate_pack_exists(self, pack_name: str) -> None:
        """
        Validate that a pack exists, raising a friendly error if not.

        Args:
            pack_name: Name of the pack to validate.

        Raises:
            SystemExit: If pack does not exist or pack_name is invalid.
        """
        try:
            exists = self.pack_exists(pack_name)
        except ValueError as exc:
            click.echo(f"[ERROR] {exc}. Give the pack's folder name, for example MyPack.")
            raise SystemExit(1)
        if not exists:
            pack_path = self.get_pack_path(pack_name)
            # Named as the configured packs_directory, not always "Packs/".
            packs_dir = self.config.get("packs_directory", "Packs").rstrip("/")
            if pack_path.is_dir():
                # A folder is there: "not found" hid that it lacks its metadata.
                click.echo(
                    f"[ERROR] {packs_dir}/{pack_name} has no pack_metadata.json, "
                    f"so it is not a pack"
                )
                # The files create writes over, whatever they hold, of those
                # that are there. It keeps an existing .pack-ignore,
                # .secrets-ignore and CONTRIBUTORS.json, so only the README
                # is lost.
                replaced = [
                    name for name in ("README.md",)
                    if (pack_path / name).exists()
                ]
                listed = (
                    ", ".join(replaced[:-1]) + " and " + replaced[-1]
                    if len(replaced) > 1 else "".join(replaced)
                )
                click.echo(
                    f"  Restore pack_metadata.json, or run spellbook create "
                    f"{pack_name}{config_flag(self.config_path)} to scaffold it again"
                    + (f" (that writes over its {listed})" if replaced else "")
                )
                raise SystemExit(1)
            # Every pack this accepts by name, the sample packs that discovery
            # leaves out included: SamplePack is a pack, so "No packs found"
            # was untrue while it was there.
            available = sorted(
                entry.name for entry in self.packs_dir.iterdir()
                if entry.is_dir() and (entry / "pack_metadata.json").exists()
            ) if self.packs_dir.is_dir() else []
            click.echo(f"[ERROR] Pack '{pack_name}' not found")
            if available:
                click.echo(f"Available packs: {', '.join(available)}")
            else:
                click.echo(f"No packs found in {packs_dir}/")
            raise SystemExit(1)

    # Organisation-level facts that should be identical in every pack. Each is
    # already sourced from spellbook.yaml at creation time; this carries the same
    # values into packs that were created before the value was configured.
    #
    # Deliberately excludes categories (a per-pack decision, and an empty one is
    # already an error), and author/tags/useCases/keywords/support/marketplaces,
    # any of which a pack could legitimately want to differ on.
    SYNCABLE_METADATA_FIELDS = ("url", "email", "githubUser")

    def sync_pack_defaults(self, pack_name: str, apply: bool = False) -> list[dict]:
        """Carry configured identity values into a pack that predates them.

        Fills only what is EMPTY. A pack holding a different value keeps it and
        the difference is reported instead, because the alternative - making
        config the single source of truth - would silently discard a deliberate
        per-pack choice with no way to opt out.

        Args:
            pack_name: Name of the pack.
            apply: Write the changes. False reports what would change and
                touches nothing.

        Returns:
            One record per field considered, each with an action of "fill",
            "differs" or "set".
        """
        pack_path = self.get_pack_path(pack_name)
        metadata = self.read_pack_metadata(pack_name)
        changes: list[dict] = []
        updates: dict = {}

        for field in self.SYNCABLE_METADATA_FIELDS:
            configured = self.config.get("defaults", {}).get(field)
            if configured in (None, "", []):
                continue

            current = metadata.get(field)
            if current in (None, "", []):
                action = "fill"
                updates[field] = configured
            elif current != configured:
                action = "differs"
            else:
                action = "set"

            changes.append({
                "pack": pack_name,
                "field": field,
                "action": action,
                "current": current,
                "configured": configured,
            })

        # CONTRIBUTORS.json is a sibling file rather than a metadata field.
        # spellbook.yaml holds no contributors setting, so only a missing or
        # empty file is filled, with the scaffold's default credit; a filled
        # one is the author's and is never compared with that default.
        contributors_path = pack_path / "CONTRIBUTORS.json"
        current_contributors = None
        if contributors_path.is_file():
            # A file that is there but does not parse is the author's, with a
            # typo in it: refused like an unreadable pack_metadata.json, so
            # the pack is skipped and nothing is written. Reading it as empty
            # replaced the author's credit with the default one.
            try:
                text = contributors_path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as error:
                raise UnreadablePackMetadata(
                    f"{contributors_path}: could not be read ({error})"
                ) from error
            try:
                current_contributors = json.loads(text) if text.strip() else None
            except json.JSONDecodeError as error:
                raise UnreadablePackMetadata(
                    f"{contributors_path}: is not valid JSON ({error})"
                ) from error

        default_contributors = list(DEFAULT_CONTRIBUTORS)
        if not current_contributors:
            contributors_action = "fill"
        else:
            contributors_action = "set"

        changes.append({
            "pack": pack_name,
            "field": "CONTRIBUTORS.json",
            "action": contributors_action,
            "current": current_contributors,
            "configured": default_contributors,
        })

        if apply:
            if updates:
                self.update_pack_metadata(pack_name, updates)
            if contributors_action == "fill":
                with open(contributors_path, "w", encoding="utf-8") as handle:
                    json.dump(default_contributors, handle, indent=4)
                    handle.write("\n")

        return changes

    def read_pack_metadata(self, pack_name: str) -> dict:
        """
        Read pack metadata from pack_metadata.json.

        Args:
            pack_name: Name of the pack.

        Returns:
            Dictionary containing pack metadata.
        """
        metadata_path = self.get_pack_path(pack_name) / "pack_metadata.json"

        if not metadata_path.exists():
            # A genuinely absent file has nothing to lose, so a stub is safe
            # and lets `create`-adjacent paths proceed.
            return {"name": pack_name, "currentVersion": "1.0.0"}

        try:
            with open(metadata_path, "r", encoding="utf-8-sig") as f:
                content = f.read()
        except (OSError, UnicodeDecodeError) as error:
            raise UnreadablePackMetadata(
                f"{metadata_path}: could not be read ({error})"
            ) from error

        if not content.strip():
            raise UnreadablePackMetadata(f"{metadata_path}: is empty")

        try:
            metadata = json.loads(content)
        except json.JSONDecodeError as error:
            raise UnreadablePackMetadata(
                f"{metadata_path}: is not valid JSON ({error})"
            ) from error
        # Valid JSON that is not an object - [] or "x" - has no fields to
        # read, and every caller's .get() crashed on it with a traceback.
        if not isinstance(metadata, dict):
            kind = {list: "an array", str: "a string", bool: "a boolean",
                    type(None): "null"}.get(type(metadata), "a number")
            raise UnreadablePackMetadata(
                f"{metadata_path}: must be a JSON object, not {kind}"
            )
        return metadata

    def update_pack_metadata(
        self,
        pack_name: str,
        updates: dict
    ) -> None:
        """
        Update pack metadata file.

        Args:
            pack_name: Name of the pack.
            updates: Dictionary of fields to update.
        """
        metadata_path = self.get_pack_path(pack_name) / "pack_metadata.json"
        metadata = self.read_pack_metadata(pack_name)
        
        if "name" not in metadata or not metadata["name"]:
            metadata["name"] = pack_name
            
        metadata.update(updates)

        with open(metadata_path, "w", encoding="utf-8") as f:
            json.dump(metadata, f, indent=2)
            f.write("\n")

    def update_pack_version(
        self,
        pack_name: str,
        version: str | None = None
    ) -> str:
        """
        Update pack version based on Git tags or specified version.

        Args:
            pack_name: Name of the pack.
            version: Specific version to set, or None for auto-detection.

        Returns:
            The version that was set.
        """
        if version is None:
            version = self.version_manager.get_latest_version(pack_name)

        self.update_pack_metadata(pack_name, {"currentVersion": version})
        return version

    def validate_pack(self, pack_name: str, quiet: bool = False, verbose: bool = False) -> bool:
        """
        Validate a pack using demisto-sdk.

        Args:
            pack_name: Name of the pack to validate.
            quiet: Send human-readable output to stderr instead of stdout, so
                a caller emitting JSON on stdout produces a parseable document.
            verbose: Show what is otherwise left out: the temporary repository
                being set up, and demisto-sdk's pull-request summary on a pass.

        Returns:
            True if validation passed, False otherwise. Every failure is
            also left as a finding in self.last_stage_issues, and the stages
            that failed in self.last_failed_stages.
        """
        # Reset before any early return, so a caller never reads a previous
        # pack's findings as this one's.
        self.last_stage_issues = []
        self.last_failed_stages = []
        self.last_skipped_stages = []
        # The temporary repository, when one is made, is removed here and
        # only here, around the whole run: the removal used to start at the
        # demisto-sdk call, so a Ctrl-C during `git add` or `git commit` left
        # the repository behind, and every later run took it for the user's
        # own. A leftover is a warning, not a failure: the run itself was
        # sound, but the next one would quietly reuse what it left behind.
        temporary_git: list[Path] = []
        cancelled = False
        try:
            return self._validate_pack(pack_name, quiet, verbose, temporary_git)
        except KeyboardInterrupt:
            # Ctrl-C, or docker stop through spellbook's SIGTERM handler.
            # Left to click, it ended on a bare "Aborted!" that said nothing
            # of the repository this run had made.
            cancelled = True
        finally:
            removed = bool(temporary_git)
            for git_dir in temporary_git:
                leftover = remove_temporary_git_dir(git_dir)
                if leftover:
                    removed = False
                    self._emit(leftover, quiet)
            if cancelled:
                click.echo("", err=quiet)
                click.echo(
                    "[INFO] Cancelled; the temporary git repository was removed"
                    if removed else "[INFO] Cancelled",
                    err=quiet,
                )
        # Only a cancelled run gets here. 130 is the shell's code for an
        # interrupted command.
        raise SystemExit(130)

    def _validate_pack(
        self, pack_name: str, quiet: bool, verbose: bool, temporary_git: list[Path]
    ) -> bool:
        """The body of validate_pack, which removes what this adds to temporary_git.

        A temporary .git is added before `git init` runs, not after it
        succeeds: an init stopped half-way, by a Ctrl-C or a failure, can
        leave one too.
        """
        validation_config = self.config.get("validation", {})
        self._warn_about_ignored_validation_options(validation_config, quiet)
        if not validation_config.get("enabled", True):
            # Said, and recorded, so no caller reports a pass for stages
            # that never ran; spellbook's own checks still run.
            click.echo(
                f"[WARN] {pack_name}: validation.enabled is false in "
                f"{self.config_path.name}; demisto-sdk, lint and unit tests "
                f"did not run", err=quiet,
            )
            self.last_skipped_stages = [STAGE_PYTHON_LINT, STAGE_UNIT_TESTS, STAGE_SDK]
            return True

        pack_path = self.get_pack_path(pack_name)

        # Lint Python content with the store pipeline's ruff configuration.
        # demisto-sdk validate does not run ruff, so without this a pack can
        # build clean locally and then fail official store submission.
        ruff_passed = run_ruff_check(pack_path, issues=self.last_stage_issues)
        if not ruff_passed:
            self.last_failed_stages.append(STAGE_PYTHON_LINT)
        unparsed = [] if ruff_passed else unparsable_files(pack_path)

        # Run the pack's own unit tests the way the pipeline does. Same
        # reasoning as the lint above: validate does not run them, so a pack
        # could pass here and fail the pipeline's test stage. A package
        # whose code ruff could not parse is left out: pytest could not
        # import it, and would report the same syntax error a third time.
        untestable = [
            package for package in find_testable_packages(pack_path)
            if any(package in (pack_path / name).parents for name in unparsed)
        ]
        tests_passed = run_pack_tests(
            pack_path, issues=self.last_stage_issues, skip=untestable
        )
        if not tests_passed:
            self.last_failed_stages.append(STAGE_UNIT_TESTS)
        elif untestable:
            # Left out, not run: --json said neither, though the [INFO] below does.
            self.last_skipped_stages.append(STAGE_UNIT_TESTS)
        if unparsed:
            them = "it" if len(unparsed) == 1 else "them"
            skipped = (
                f" and the unit tests of {', '.join(p.name for p in untestable)} did not run"
                if untestable else ""
            )
            click.echo(
                f"[INFO] {pack_name}: {', '.join(unparsed)} "
                f"{'does' if len(unparsed) == 1 else 'do'} not parse (python_lint above), "
                f"so ruff format did not check {them}{skipped}",
                err=quiet,
            )

        # demisto-sdk crashes on this before it checks anything, with a
        # finding that names no file and says not to edit content; named
        # here, with the file and its fix, and the SDK not run.
        percent = pack_ignore_percent_issue(pack_path)
        if percent is not None:
            self._emit(percent, quiet)
            self.last_failed_stages.append(STAGE_SDK)
            return False

        # demisto-sdk would only crash on these, naming no file, so they are
        # named here and the SDK is not run until they are fixed.
        bad_versions = unparseable_item_versions(pack_path)
        if bad_versions:
            for issue in bad_versions:
                self._emit(issue, quiet)
            # As after a crash: the stand-ins need nothing from the SDK, so
            # their errors are named now rather than on the next run.
            for stand_in in SDK_DEFAULTS_CHECKED_NATIVELY.values():
                for issue in stand_in(pack_path):
                    if issue.severity == "error":
                        self._emit(issue, quiet)
            self.last_failed_stages.append(STAGE_SDK)
            click.echo(failed_stages_line(
                pack_name, self.last_failed_stages, not_run=self._stages_not_run(),
            ), err=quiet)
            return False

        content_root = pack_path.parent.parent.resolve()
        
        git_dir = content_root / ".git"
        if not git_dir.exists():
            # Mechanics, not news: a failure to set it up is reported below.
            if verbose:
                click.echo("Setting up temporary git repository for validation...", err=quiet)
            temporary_git.append(git_dir)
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
                     "commit", "-m", "Temporary commit for validation", "--allow-empty"],
                    cwd=str(content_root),
                    capture_output=True,
                    check=True
                )
                # Not checked: without it the SDK only prints its origin
                # warning again, which is no reason to fail the pack.
                subprocess.run(
                    ["git", "remote", "add", "origin", TEMP_REPO_ORIGIN_URL],
                    cwd=str(content_root),
                    capture_output=True,
                    check=False
                )
            except subprocess.CalledProcessError as e:
                # Continuing here produced a raw GitPython traceback from every
                # pack in the run, naming nothing useful. The git stderr does
                # name the cause, typically one file git cannot read. This is
                # reached only with no .git at all, so a repository with no
                # commit is not among the causes. git's lines are kept in the
                # message, tagged and in --json, not printed after the rule.
                detail = (e.stderr or b"").decode("utf-8", "replace").strip()
                said = "; ".join(line.strip() for line in detail.splitlines()[:5] if line.strip())
                unreadable = GIT_UNREADABLE_FILE_PATTERN.search(detail)
                if unreadable:
                    name = unreadable.group("open") or unreadable.group("index")
                    remediation = (
                        f"make {name} readable by the user spellbook runs as "
                        f"(in Docker, the container's user, uid 1000), or "
                        f"delete it, or list it in .gitignore, and re-run"
                    )
                elif "Read-only file system" in detail:
                    remediation = (
                        "validate makes a temporary .git in the content "
                        "directory, which is mounted read-only: mount it "
                        "read-write, or commit the content to a repository of "
                        "your own first, and re-run"
                    )
                elif not os.access(content_root, os.W_OK):
                    # README_CICD's per-folder mounts, run as the runner's
                    # UID, leave /content the image's own directory, which
                    # that UID cannot write; the advice above blamed a file
                    # or a missing commit.
                    remediation = (
                        "this user cannot write the content directory, "
                        "where the temporary repository goes; run as a user "
                        "who can (in Docker, per-folder mounts leave /content "
                        "as the image's own directory, which belongs to UID "
                        "1000), or mount the whole checkout, .git included, "
                        "so none is needed"
                    )
                else:
                    remediation = "git's error names the cause; fix it and re-run"
                self._emit(ValidationIssue(
                    rule_name="sdk_git_setup_failed",
                    severity="error",
                    file_path=pack_name,
                    message=(
                        "could not prepare the temporary git repository "
                        "demisto-sdk requires" + (f": {said}" if said else "")
                    ),
                    consequence=(
                        "demisto-sdk cannot run without it, so the pack is "
                        "unvalidated; this is a failure rather than a skip"
                    ),
                    remediation=remediation,
                ), quiet)
                # validate_pack removes the repository on the way out. Left
                # behind, a .git with no commit makes every later run skip
                # setup and crash the SDK - so fixing the cause would no
                # longer fix the pack.
                self.last_failed_stages.append(STAGE_SDK)
                return False
        else:
            # Before the HEAD check, which would retry for two seconds a state
            # that cannot settle and then blame a missing commit.
            gitdir_issue = gitdir_unreachable_issue(
                content_root, pack_name,
                consequence=(
                    "git, and demisto-sdk after it, cannot read the repository, "
                    "so the pack cannot be validated; the cause is the .git and "
                    "where it points, not the pack"
                ),
            )
            if gitdir_issue is not None:
                self._emit(gitdir_issue, quiet)
                self.last_failed_stages.append(STAGE_SDK)
                return False

            # A repository demisto-sdk cannot read HEAD from crashes it with
            # "Reference at 'refs/heads/main' does not exist" and no finding.
            # The commonest cause is a `git init` with no commit yet - the
            # state spellbook's own setup instructions pass through - so it is
            # named here, with its fix, rather than reported as an SDK fault.
            head_problem = self._unresolved_head(content_root)
            # git refusing a repository another user owns was reported as
            # "no commit git can resolve", with advice to commit.
            if head_problem is not None and "dubious ownership" in head_problem:
                self._emit(unsafe_repository_issue(pack_name, head_problem), quiet)
                self.last_failed_stages.append(STAGE_SDK)
                return False
            if head_problem is not None:
                self._emit(ValidationIssue(
                    rule_name="sdk_git_head_unresolved",
                    severity="error",
                    file_path=pack_name,
                    message=(
                        "the content repository has no commit git can resolve"
                        + (f": {head_problem}" if head_problem else "")
                    ),
                    consequence=(
                        "demisto-sdk reads the repository and crashes without "
                        "it, so the pack cannot be validated"
                    ),
                    remediation=(
                        "commit the content (git add -A && git commit -m "
                        "\"Initial commit\"). If it is committed and `git log` "
                        "works on the host, re-run: a commit made an instant "
                        "before can be unreadable through a Docker Desktop mount"
                    ),
                ), quiet)
                self.last_failed_stages.append(STAGE_SDK)
                return False
        
        # The input path must be relative to the content root (the process
        # cwd). An absolute -i path makes demisto-sdk resolve its internal
        # CONTENT_PATH to an empty string, which later crashes validators
        # with "is not in the subpath of ''".
        cmd = [
            "demisto-sdk", "validate",
            "-i", str(pack_path.relative_to(content_root)),
            "-sv", ",".join(SDK_SELECTED_VALIDATIONS),
        ]

        env = sdk_environment(content_root)

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                env=env,
                cwd=str(content_root)
            )
            # What is shown, not what is parsed: findings and crashes are read
            # from the whole output below.
            shown = result.stdout or ""
            if not verbose:
                # The chatter upload already drops - "Could not get repository
                # properties" six times per pack in a repository with no
                # origin remote, the README's own first-run state.
                shown = drop_noise(shown, SDK_NOISE_PATTERNS)
            if result.returncode == 0 and not verbose:
                shown = drop_noise(shown, SDK_VALIDATE_PASS_PATTERNS)
            if not verbose:
                shown = drop_noise(shown, SDK_VALIDATE_HINT_PATTERNS)
            click.echo(shown, nl=False, err=quiet)
            if result.stderr:
                click.echo(result.stderr, nl=False, err=True)

            output = f"{result.stdout or ''}\n{result.stderr or ''}"
            # The SDK already printed these; collected, not echoed again -
            # except those spellbook says more about than the SDK's line did.
            collected, restated = sdk_stage_findings(output, self.packs_dir.name, pack_path)
            self.last_stage_issues.extend(collected)
            for issue in restated:
                self._emit(issue, quiet)
            crash = describe_sdk_failure(pack_name, result.returncode, output, pack_path)
            if crash:
                self._emit(crash, quiet)
            # Named on the stage line below, when its summary named none.
            unnamed = codes_unnamed_by_summary(output) if result.returncode else []
            unread = describe_unread_pack(pack_name, output, pack_path)
            if unread:
                self._emit(unread, quiet)

            # Part of this stage, not of the xsiam checks: see
            # SDK_DEFAULTS_CHECKED_NATIVELY. Run even when the SDK crashed,
            # since they need nothing from it.
            stand_in_errors = [
                issue
                for stand_in in SDK_DEFAULTS_CHECKED_NATIVELY.values()
                for issue in stand_in(pack_path)
                if issue.severity == "error"
            ]
            for issue in stand_in_errors:
                self._emit(issue, quiet)

            if result.returncode != 0 or stand_in_errors or unread:
                self.last_failed_stages.append(STAGE_SDK)

            if not self.last_failed_stages:
                # Only these stages passed: spellbook's own checks follow, and
                # can still fail the pack, so this is no verdict on it.
                click.echo(f"demisto-sdk passed for {pack_name}", err=quiet)
                self._check_gitkeep_files(pack_name, quiet)
                return True
            # It named the first failed stage only, and none at all when
            # demisto-sdk failed too; --json's failed_stages had them all.
            click.echo(failed_stages_line(
                pack_name, self.last_failed_stages, sdk_codes=unnamed,
                not_run=self._stages_not_run(),
            ), err=quiet)
            return False
        except FileNotFoundError:
            # Previously a [WARN] and a pass. A missing demisto-sdk is not a
            # clean pack: it is the validation gate absent, and returning the
            # lint/test result alone reported invalid content as valid. The
            # documented source install puts the console script wherever that
            # pip's bin directory is, so this is reachable by following the
            # README rather than by misconfiguration.
            self._emit(ValidationIssue(
                rule_name="sdk_not_found",
                severity="error",
                file_path=pack_name,
                message="demisto-sdk not found on PATH",
                consequence=(
                    "validation cannot run, so this is reported as a failure "
                    "rather than a pass - a missing gate is not a clean pack"
                ),
                remediation=(
                    "install it with pip install 'demisto-sdk==1.39.15', or use "
                    "the Docker image, which bundles it"
                ),
            ), quiet)
            self.last_failed_stages.append(STAGE_SDK)
            return False

    def _warn_about_ignored_validation_options(self, validation_config: dict, quiet: bool) -> None:
        """Name, once per run, a validation option spellbook does not act on.

        skip_checks became --skip-pack-dependencies once per entry, a flag
        demisto-sdk ignores; allow_warnings was never read. Warnings never
        fail validate, so allow_warnings: true is what happens anyway, and
        only false is named.
        """
        if self._config_warned:
            return
        self._config_warned = True
        name = self.config_path.name
        if validation_config.get("skip_checks"):
            click.echo(
                f"[WARN] validation.skip_checks in {name} is not supported and "
                f"was ignored; to suppress a demisto-sdk code for a pack, list "
                f"it in that pack's .pack-ignore", err=quiet,
            )
        if validation_config.get("allow_warnings") is False:
            click.echo(
                f"[WARN] validation.allow_warnings in {name} is not supported "
                f"and was ignored; warnings never fail validate", err=quiet,
            )

    @staticmethod
    def _unresolved_head(content_root: Path) -> str | None:
        """Return why HEAD does not resolve, or None when it does.

        None too when git itself is absent: that surfaces as its own failure
        further on, and is not this one. Retried briefly, because a commit made
        on the host just before a container starts can be unreadable through
        the mount for a moment (HEAD_RESOLVE_ATTEMPTS); waiting it out here
        also means demisto-sdk, which reads the same repository next, sees it
        settled.
        """
        for attempt in range(HEAD_RESOLVE_ATTEMPTS):
            if attempt:
                time.sleep(HEAD_RESOLVE_DELAY_SECONDS)
            try:
                result = subprocess.run(
                    ["git", "rev-parse", "--verify", "HEAD"],
                    cwd=str(content_root),
                    capture_output=True,
                    text=True,
                )
            except FileNotFoundError:
                return None
            if result.returncode == 0:
                return None
            # A repository git refuses for its owner stays refused: there is
            # nothing to wait out.
            if "dubious ownership" in (result.stderr or ""):
                break
        return (result.stderr or "").strip().splitlines()[0] if result.stderr else ""

    def _stages_not_run(self) -> list[str]:
        """The failed stages whose findings say they did not run, not that they failed."""
        if STAGE_UNIT_TESTS in self.last_failed_stages and unit_tests_did_not_run(
            self.last_stage_issues
        ):
            return [STAGE_UNIT_TESTS]
        return []

    def _emit(self, issue: ValidationIssue, quiet: bool) -> None:
        """Print a stage finding in the tagged shape and keep it for --json."""
        self.last_stage_issues.append(issue)
        click.echo("", err=quiet)
        for line in render_issue(issue, "ERROR" if issue.severity == "error" else "WARN"):
            click.echo(line, err=quiet)
        click.echo("", err=quiet)

    def _check_gitkeep_files(self, pack_name: str, quiet: bool = False) -> None:
        """
        Check for .gitkeep files in the pack and warn if found.

        .gitkeep files are used during development to preserve empty
        directories in Git but must be removed before marketplace
        submission.

        One finding for them all: the default template scaffolds sixteen, and
        a line each buried everything after them.

        Args:
            pack_name: Name of the pack to check.
            quiet: Print to stderr, as validate_pack does.
        """
        pack_path = self.get_pack_path(pack_name)
        folders = sorted(
            str(f.parent.relative_to(pack_path)).replace(os.sep, "/")
            for f in pack_path.rglob(".gitkeep")
        )
        if not folders:
            return

        count = len(folders)
        # Kept for --json, as every other stage finding is: printed directly,
        # it never reached --json, which reported a clean pack. Printed
        # without _emit's closing blank line: it is the last thing the stages
        # print, and validate adds its own blank line after it.
        issue = ValidationIssue(
            rule_name="gitkeep_present",
            severity="warning",
            file_path=pack_name,
            message=(
                f".gitkeep found in {count} folder{'s' if count != 1 else ''}: "
                f"{', '.join(folders)}"
            ),
            consequence=(
                "a .gitkeep only holds an empty folder in git, and empty "
                "folders are to be removed before marketplace submission"
            ),
            remediation=(
                "delete each .gitkeep once its folder holds content, and the "
                "folders that stay empty"
            ),
        )
        self.last_stage_issues.append(issue)
        click.echo("", err=quiet)
        for line in render_issue(issue, "WARN"):
            click.echo(line, err=quiet)

    def package_pack(
        self,
        pack_name: str,
        output_dir: Path | None = None
    ) -> Path | None:
        """
        Package a pack into a zip file.

        Creates a zip archive containing all files and directories in the pack,
        matching the format expected by demisto-sdk upload.

        Args:
            pack_name: Name of the pack to package.
            output_dir: Directory for output zip file.

        Returns:
            Path to created zip file, or None if packaging failed.
        """
        packaging_config = self.config.get("packaging", {})
        if not packaging_config.get("create_zip", True):
            click.echo(f"[INFO] {pack_name}: no zip created (packaging.create_zip is false)")
            return NO_ZIP

        pack_path = self.get_pack_path(pack_name)
        if not pack_path.exists():
            click.echo(f"[FAIL] Build failed for {pack_name}: pack not found")
            return None

        if output_dir is None:
            output_dir = self.artifacts_dir

        if output_dir is None:
            click.echo(f"[FAIL] Build failed for {pack_name}: no output directory configured")
            return None

        output_dir.mkdir(parents=True, exist_ok=True)

        metadata = self.read_pack_metadata(pack_name)
        version = metadata.get("currentVersion", "1.0.0")

        zip_name = f"{pack_name}-v{version}.zip"
        zip_path = output_dir / zip_name

        # Symlinks stay out of the zip. A linked folder was dropped without a
        # word, and a linked file got a [WARN] that named no pack.
        left_out: list[str] = []
        try:
            with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
                for root, dirs, files in os.walk(pack_path, followlinks=False):
                    linked = [d for d in dirs if os.path.islink(os.path.join(root, d))]
                    left_out += sorted(
                        Path(os.path.relpath(os.path.join(root, d), pack_path)).as_posix() + "/"
                        for d in linked
                    )
                    dirs[:] = [d for d in dirs if d not in linked]
                    for file in files:
                        file_path = os.path.join(root, file)
                        if os.path.islink(file_path):
                            left_out.append(Path(os.path.relpath(file_path, pack_path)).as_posix())
                            continue
                        arcname = os.path.relpath(file_path, pack_path)
                        zipf.write(file_path, arcname)

            if left_out:
                issue = ValidationIssue(
                    rule_name="symlink_left_out",
                    severity="warning",
                    file_path=pack_name,
                    message=f"symlinks left out of the zip: {', '.join(sorted(left_out))}",
                    consequence=(
                        "the zip holds only the pack's own files, so what the "
                        "links point at reaches neither the tenant nor the store"
                    ),
                    remediation=(
                        "replace each link with a copy of what it points at, "
                        "or delete it if the pack does not need it"
                    ),
                )
                for line in render_issue(issue, "WARN"):
                    click.echo(line)
            click.echo(f"Created package: {display_path(zip_path)}")
            return zip_path

        except Exception as e:
            click.echo(f"[FAIL] Build failed for {pack_name}: could not write the zip: {e}")
            if zip_path.exists():
                zip_path.unlink()
            return None

    def build_pack(
        self,
        pack_name: str,
        validate: bool = True,
        verbose: bool = False,
        pack_checks=None,
    ) -> Path | None:
        """
        Build a complete pack (validate and package).

        Args:
            pack_name: Name of the pack to build.
            validate: Whether to run validation.
            verbose: Show what validation otherwise leaves out.
            pack_checks: Run with the pack's name under its banner, when
                validating: checks that print their findings and do not
                block the build. Returns a line to end the pack on once it
                is built, or None.

        Returns:
            Path to created zip file, or None if build failed.
        """
        click.echo(f"\n{'='*60}")
        click.echo(f"Building pack: {pack_name}")
        click.echo(f"{'='*60}")

        despite = pack_checks(pack_name) if validate and pack_checks else None

        try:
            metadata = self.read_pack_metadata(pack_name)
        except UnreadablePackMetadata as error:
            # A failure of this pack, not of the run: build --all stopped
            # here and never built or named the packs after it. The refusal
            # it printed was written for commands that write the file, and
            # the xsiam checks, when they ran, have named the problem above.
            reason = (
                "cannot be read (see above)" if validate and pack_checks
                else str(error).split(": ", 1)[-1]
            )
            click.echo(f"[FAIL] Build failed for {pack_name}: pack_metadata.json {reason}")
            return None
        version = metadata.get("currentVersion", "1.0.0")
        click.echo(f"Version: {version}")

        if validate:
            if not self.validate_pack(pack_name, verbose=verbose):
                click.echo(f"[FAIL] Build failed for {pack_name}: validation errors")
                return None

        if not self.config.get("packaging", {}).get("create_zip", True):
            validated = validate and self.config.get("validation", {}).get("enabled", True)
            click.echo(
                f"[INFO] {pack_name}: {'validated; ' if validated else ''}no zip created "
                f"(packaging.create_zip is false)"
            )
            result = NO_ZIP
        else:
            result = self.package_pack(pack_name)
        if result and despite:
            click.echo(despite)
        return result

    def build_all_packs(
        self,
        validate: bool = True,
        verbose: bool = False,
        pack_checks=None,
    ) -> dict[str, Path | None]:
        """
        Build all discovered packs.

        Args:
            validate: Whether to run validation.
            verbose: Show what validation otherwise leaves out.
            pack_checks: As build_pack takes it, run for each pack.

        Returns:
            Dictionary mapping pack names to their zip file paths.
        """
        packs = self.discover_packs()
        results = {}

        for pack_name in packs:
            results[pack_name] = self.build_pack(
                pack_name,
                validate=validate,
                verbose=verbose,
                pack_checks=pack_checks,
            )

        return results

    def check_content_naming(self, pack_name: str) -> list[str]:
        """
        Check if content items have mismatched naming.

        Only CorrelationRules are checked. Modelling and parsing rules are
        conventionally named after their dataset, not the pack (this is the
        demisto/content convention and what `summon datamodel` produces), so
        flagging them against the pack name would be a false positive.

        Args:
            pack_name: Name of the pack to check.

        Returns:
            List of mismatched content item paths.
        """
        pack_path = self.get_pack_path(pack_name)
        if not pack_path.exists():
            return []

        mismatched = []
        content_types = ["CorrelationRules"]

        for content_type in content_types:
            content_dir = pack_path / content_type
            if not content_dir.exists():
                continue

            for item in content_dir.iterdir():
                if item.is_dir():
                    if not item.name.startswith(pack_name):
                        mismatched.append(str(item.relative_to(pack_path)))
                elif item.is_file() and item.suffix in [".yml", ".yaml"]:
                    if not item.stem.startswith(pack_name):
                        mismatched.append(str(item.relative_to(pack_path)))

        return mismatched


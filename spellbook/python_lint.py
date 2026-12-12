# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: GoCortexIO
"""
Python Lint Module

Runs ruff over a pack's Python content using the same configuration the
official demisto/content store pipeline applies, so a pack that builds
clean here does not then fail store submission on lint findings.

The store pipeline runs ruff through `demisto-sdk pre-commit`. That command
cannot be wrapped here: it resolves its CONTENT_PATH at import time, so a
path passed by a calling process arrives too late and the command aborts.
Spellbook therefore invokes ruff directly, with a vendored copy of the
pipeline's configuration in assets/ruff_parity.toml. The ruff version is
pinned in pyproject.toml to match the pipeline's own pin.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import click

from .xsiam_validator import ValidationIssue, render_issue


RUFF_CONFIG = Path(__file__).parent / "assets" / "ruff_parity.toml"

# ruff exit codes: 0 clean, 1 violations found, 2 aborted before checking.
# 1 is a statement about the pack; 2 is a statement about the environment, and
# reporting them the same way makes a real finding unrecoverable.
RUFF_ABORTED = 2

# How ruff names a file it cannot parse, on stderr, before it exits 2 having
# formatted or checked every other file: "error: Failed to parse
# Scripts/X/X.py:5:10: Expected ...". Such an exit is not ruff failing to
# run, and reporting it as one blamed the environment for the file.
RUFF_PARSE_FAILURE = re.compile(r"^error: Failed to parse (.+?):\d+:\d+: ", re.MULTILINE)


def unparseable_files(output: str) -> list[str]:
    """Return the files ruff's output says it could not parse, in order."""
    return list(dict.fromkeys(RUFF_PARSE_FAILURE.findall(output)))


def _which_files(files: list[str]) -> str:
    return files[0] if len(files) == 1 else ", ".join(files)


# Generated demisto-sdk support files. They are gitignored in content
# instances and never reach the store pipeline, so linting them would only
# produce findings the pipeline cannot see.
EXCLUDED_FILENAMES = {
    "demistomock.py",
    "CommonServerPython.py",
    "CommonServerUserPython.py",
}


def find_python_files(pack_path: Path) -> list[Path]:
    """Return the pack's lintable Python files, sorted for stable output."""
    return sorted(
        path
        for path in pack_path.rglob("*.py")
        if path.is_file()
        and not path.is_symlink()
        and path.name not in EXCLUDED_FILENAMES
    )


def run_ruff_check(pack_path: Path, issues: list | None = None) -> bool:
    """Lint the pack's Python files with the store parity configuration.

    Packs without Python content pass immediately. A missing ruff binary
    fails the stage, as a missing demisto-sdk does: a missing gate is not a
    clean pack. It was a [WARN] and a pass, so a source install without
    ruff passed Python the store would reject.

    Args:
        pack_path: Path to the pack directory.
        issues: When given, each failure is appended to it as a finding, so a
            caller emitting JSON can carry it rather than leave only prose.

    Returns:
        True if there were no findings (or nothing to lint), False otherwise.
    """
    python_files = find_python_files(pack_path)
    if not python_files:
        return True

    if shutil.which("ruff") is None:
        _report(ValidationIssue(
            rule_name="python_lint_not_run",
            severity="error",
            file_path=pack_path.name,
            message="ruff not found, so the pack's Python was not linted",
            consequence=(
                "a missing gate is not a clean pack, so this is a failure "
                "rather than a pass"
            ),
            remediation=(
                "install it with pip install 'ruff==0.8.0', the version the "
                "store pipeline pins, or use the Docker image, which bundles it"
            ),
        ), issues)
        return False

    relative = [str(path.relative_to(pack_path)) for path in python_files]

    # The pipeline runs two ruff hooks: the linter and the formatter. The
    # formatter matters as much as the linter, because the contribution gate
    # fails whenever a hook modifies a file, so a purely cosmetic difference
    # is a hard CI failure.
    passed = _run_ruff(
        pack_path,
        ["check", "--no-fix", *relative],
        ValidationIssue(
            rule_name="python_lint",
            severity="error",
            file_path=pack_path.name,
            message=(
                f"ruff found issues in Python content (paths above are "
                f"relative to {pack_path.parent.name}/{pack_path.name})"
            ),
            consequence=(
                "the official content pipeline runs the same ruff check and "
                "fails the submission on any finding"
            ),
            remediation=(
                "fix each finding ruff printed above by hand; every one names "
                "the file, the line and the rule code. spellbook format "
                "applies the formatter, not ruff's --fix"
            ),
        ),
        issues,
    )
    # --json carried that one finding, with no file or line, pointing at
    # output that went to stderr: one finding per ruff finding instead.
    if (not passed and issues and issues[-1].rule_name == "python_lint"
            and issues[-1].line_number is None):
        itemised = _lint_findings(pack_path, relative, issues[-1].consequence)
        if itemised:
            issues[-1:] = itemised

    # One syntax error was three findings: this check's SyntaxError, the
    # formatter stopping at the same file ("could NOT RUN"), and pytest
    # failing to import it. The check reports it; the formatter checks the
    # rest, and validate skips the tests that import it (unparsable_files).
    broken = _unparsable(pack_path, relative) if not passed else []
    relative = [name for name in relative if Path(name).as_posix() not in broken]
    if not relative:
        return False

    formatted = _run_ruff(
        pack_path,
        ["format", "--check", *relative],
        ValidationIssue(
            rule_name="python_format",
            severity="error",
            file_path=pack_path.name,
            message="Python content is not formatted as the pipeline expects",
            consequence=(
                "the pipeline's formatter hook rewrites the files, and the "
                "contribution gate fails whenever a hook modifies one"
            ),
            remediation=(
                f"run `spellbook format {pack_path.name}`; not plain `ruff "
                f"format`, whose default line length differs from the "
                f"pipeline's and leaves the pack further from passing"
            ),
        ),
        issues,
    )

    return passed and formatted


def unparsable_files(pack_path: Path) -> list[str]:
    """The pack's Python files ruff cannot parse, relative to the pack."""
    python_files = find_python_files(pack_path)
    if not python_files or shutil.which("ruff") is None:
        return []
    return _unparsable(pack_path, [str(path.relative_to(pack_path)) for path in python_files])


def _unparsable(pack_path: Path, relative: list[str]) -> list[str]:
    """The files ruff cannot parse, relative to the pack, in posix form.

    ruff reports a file it cannot parse as a finding with no rule code
    whose message begins "SyntaxError". Asked for JSON so the shown output
    above stays ruff's own.
    """
    try:
        result = subprocess.run(
            [
                "ruff", "check", "--config", str(RUFF_CONFIG), "--force-exclude",
                "--no-cache", "--exit-zero", "--output-format", "json", *relative,
            ],
            capture_output=True,
            text=True,
            cwd=str(pack_path),
        )
        diagnostics = json.loads(result.stdout or "[]")
    except (OSError, ValueError, TypeError):
        return []
    root = pack_path.resolve()
    broken = set()
    for diagnostic in diagnostics if isinstance(diagnostics, list) else []:
        if diagnostic.get("code") is not None:
            continue
        if not str(diagnostic.get("message", "")).startswith("SyntaxError"):
            continue
        try:
            broken.add(Path(diagnostic["filename"]).resolve().relative_to(root).as_posix())
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(broken)


def run_ruff_format(pack_path: Path) -> bool:
    """Rewrite the pack's Python with the formatting the pipeline expects.

    The counterpart to the formatter check above. Without this the check
    reports a problem the author has no working way to fix: plain
    `ruff format` uses its own default line length of 88 where this
    configuration uses 130, so following that advice reformats files the
    check had already accepted and makes them fail.

    It changes only the formatting of the pack's Python, and runs only
    when asked for by name. It applies the formatter alone; lint findings are
    left for the author, since fixing those is a judgement call.

    Args:
        pack_path: Path to the pack directory.

    Returns:
        True if the formatter ran, False if it could not.
    """
    python_files = find_python_files(pack_path)
    if not python_files:
        click.echo(f"[OK] {pack_path.name}: no Python content to format")
        return True

    if shutil.which("ruff") is None:
        click.echo("[ERROR] ruff not found, cannot format")
        return False

    relative = [str(path.relative_to(pack_path)) for path in python_files]

    result = subprocess.run(
        [
            "ruff",
            "format",
            "--config",
            str(RUFF_CONFIG),
            "--force-exclude",
            "--no-cache",
            *relative,
        ],
        capture_output=True,
        text=True,
        cwd=str(pack_path),
    )

    if result.stdout:
        click.echo(result.stdout, nl=False)
    if result.stderr:
        click.echo(result.stderr, nl=False)

    if result.returncode != 0:
        broken = unparseable_files(f"{result.stdout}\n{result.stderr}")
        if broken:
            # ruff formatted every other file before it exited, so "exited
            # before formatting anything" was false: git showed them changed.
            those = "that file was" if len(broken) == 1 else "those files were"
            others = (
                "; the other files were" if len(broken) < len(python_files) else ""
            )
            click.echo(
                f"[ERROR] {pack_path.name}: ruff could not parse "
                f"{_which_files(broken)}, so {those} not formatted{others}"
            )
            return False
        click.echo(
            f"[ERROR] {pack_path.name}: ruff could NOT RUN (format) - it "
            f"exited before formatting anything"
        )
        return False

    click.echo(f"[OK] {pack_path.name}: formatted for the content pipeline")
    return True


def _lint_findings(pack_path: Path, relative: list[str], consequence: str) -> list[ValidationIssue]:
    """Return ruff check's findings one by one, from its JSON output.

    Run again for this, as ruff's text is what a reader sees. An empty list
    when the JSON cannot be had, and the caller keeps its one finding.
    """
    try:
        result = subprocess.run(
            [
                "ruff", "check", "--config", str(RUFF_CONFIG), "--force-exclude",
                "--no-cache", "--no-fix", "--output-format", "json", *relative,
            ],
            capture_output=True,
            text=True,
            cwd=str(pack_path),
        )
        entries = json.loads(result.stdout or "[]")
    except (OSError, ValueError):
        return []
    findings = []
    for entry in entries if isinstance(entries, list) else []:
        filename = Path(entry.get("filename") or "")
        try:
            filename = filename.resolve().relative_to(pack_path.resolve())
        except (OSError, ValueError):
            pass
        code = entry.get("code")
        fix = (entry.get("fix") or {}).get("message")
        url = entry.get("url")
        findings.append(ValidationIssue(
            rule_name="python_lint",
            severity="error",
            file_path=f"{pack_path.name}/{filename.as_posix()}",
            line_number=(entry.get("location") or {}).get("row"),
            message=f"{code} {entry.get('message', '')}" if code else entry.get("message", ""),
            consequence=consequence,
            remediation=(
                (f"{fix}, by hand" if fix else "fix it by hand")
                + "; spellbook format applies the formatter, not ruff's --fix"
                + (f" ({url})" if url else "")
            ),
        ))
    return findings


def _report(issue: ValidationIssue, issues: list | None) -> None:
    """Print a finding in the tagged shape, and collect it when asked to."""
    for line in render_issue(issue, "ERROR"):
        click.echo(line)
    if issues is not None:
        issues.append(issue)


def _run_ruff(
    pack_path: Path,
    args: list[str],
    failure: ValidationIssue,
    issues: list | None = None,
) -> bool:
    """Run one ruff subcommand against the pack, returning True if it passed.

    Runs from the pack directory with relative paths: ruff anchors the
    config's relative per-file-ignores globs in a way that never matches
    absolute paths from outside the config's own tree, so absolute paths
    would silently lose the pipeline's exemptions.
    """
    # --force-exclude makes ruff honour the config's extend-exclude for
    # paths passed explicitly on the command line; without it the pipeline's
    # exemptions (test_data, conftest.py, demistomock.py, CommonServerPython)
    # are silently ignored. The upstream ruff pre-commit hook sets it for the
    # same reason.
    #
    # --no-cache because ruff otherwise writes .ruff_cache into the directory
    # it runs in, which is the user's pack. On a read-only mount it cannot,
    # and it aborts without linting anything; in CI that failed five packs on
    # every push with a message about formatting. The cache is an
    # optimisation, and not writing into a user's content is the same rule
    # the test sandbox follows.
    result = subprocess.run(
        [
            "ruff",
            args[0],
            "--config",
            str(RUFF_CONFIG),
            "--force-exclude",
            "--no-cache",
            *args[1:],
        ],
        capture_output=True,
        text=True,
        cwd=str(pack_path),
    )

    if result.returncode == 0:
        return True

    if result.stdout:
        click.echo(result.stdout, nl=False)
    if result.stderr:
        click.echo(result.stderr, nl=False)

    broken = unparseable_files(f"{result.stdout}\n{result.stderr}")
    if result.returncode == RUFF_ABORTED and broken:
        # It ran: it checked every file but these, and said which.
        checked = "formatting" if args[0] == "format" else "lint"
        those = "that file" if len(broken) == 1 else "those files"
        files = [arg for arg in args[1:] if not arg.startswith("-")]
        others = "; the other files were" if len(broken) < len(files) else ""
        _report(ValidationIssue(
            rule_name="python_unparseable",
            severity="error",
            file_path=pack_path.name,
            message=(
                f"ruff could not parse {_which_files(broken)}, so the {checked} "
                f"of {those} was not checked{others}"
            ),
            consequence=(
                "the pipeline's ruff hooks fail on a file Python cannot parse"
            ),
            remediation="fix the syntax error ruff names above, then re-run",
        ), issues)
        return False

    if result.returncode == RUFF_ABORTED:
        _report(ValidationIssue(
            rule_name="python_lint_not_run",
            severity="error",
            file_path=pack_path.name,
            message=(
                f"ruff could NOT RUN ({args[0]}) - it exited before checking "
                f"anything, so this says nothing about the pack's Python"
            ),
            consequence=(
                "the lint gate did not run, so this is a failure rather than a "
                "pass"
            ),
            remediation=(
                "ruff's own error above names the cause, most often a file it "
                "cannot parse; fix that file and re-run"
            ),
        ), issues)
        return False

    _report(failure, issues)
    return False

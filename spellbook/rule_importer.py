# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: GoCortexIO
"""
Shared Rule Importer Base

Behaviour common to the parsing and modelling rule importers: writing files
into a pack without letting a crafted name escape it, and turning a dataset
or user-supplied name into a package stem.

Both rule types are file sets bound by filename stem, so the two importers
differ only in which files they emit, which header they read, and which
suffix the SDK requires. Everything else lives here so a fix to the path
handling reaches both.
"""

import re
from pathlib import Path


# The headers that open each kind of rule. Here rather than in each importer
# so that each can name the other kind when it is given the wrong one.
MODEL_HEADER_PATTERN = re.compile(r"\[\s*MODEL\s*:", re.IGNORECASE)
INGEST_HEADER_PATTERN = re.compile(r"\[\s*INGEST\s*:", re.IGNORECASE)

# A comment runs from // to the end of its line; a string literal is
# double-quoted with backslash escapes. Both are found in one left-to-right
# pass, so whichever opens first wins: the // of "https://..." belongs to the
# string, and a quote inside a comment to the comment. Removing comments first
# read a URL's // as one, cut the line there and paired the string's closing
# quote with the next quote in the rule, so the columns between were lost and a
# word of a string was taken for a column.
COMMENT_OR_STRING_PATTERN = re.compile(r'//[^\n]*|"(?:[^"\\]|\\.)*"')

# XQL spells assignment and equality alike. A token scan that can tell them
# apart: a stage boundary (| or ;), a bracket, or an identifier with the single
# '=' after it when there is one (not ==, !=, <=, >= or =~).
STAGE_TOKEN_PATTERN = re.compile(
    r"([|;])|([()\[\]{}])|([A-Za-z_][A-Za-z0-9_.]*)(\s*=(?![=~]))?"
)

# Stages whose top-level `name = value` is a condition, not an assignment.
# filter takes a condition and nothing else, so `filter event_category = "x"`
# READS event_category.
CONDITION_STAGES = {"filter"}


def blank_comments_and_strings(text: str) -> str:
    """Blank every comment and string literal, keeping length and line breaks.

    Keeping the length keeps every position and line number, so a caller can
    find something in the blanked text and read it from the original.
    """
    return COMMENT_OR_STRING_PATTERN.sub(
        lambda match: re.sub(r"[^\n]", " ", match.group()), text
    )


def assigned_names(body: str) -> set[str]:
    """Return the names a rule body assigns, as opposed to the ones it reads.

    The body must have its comments, string literals and [...] headers
    removed. Only a `name =` at bracket depth zero assigns, and only in a
    stage that is not a condition: inside a call it is a comparison
    (`if(fg_status = "success", ...)` reads fg_status), and so it is in a
    filter stage. A stage starts at the start of the body and after a `|` or
    `;` at depth zero, and its first word is the stage command.
    """
    assigned = set()
    depth = 0
    stage = None
    at_stage_start = True
    for match in STAGE_TOKEN_PATTERN.finditer(body):
        boundary, bracket, name, equals = match.groups()
        if boundary:
            if depth == 0:
                at_stage_start = True
            continue
        if bracket:
            depth = max(0, depth + (1 if bracket in "([{" else -1))
            continue
        if at_stage_start and depth == 0:
            stage = name.lower()
            at_stage_start = False
            if not equals:
                continue
        if equals and depth == 0 and stage not in CONDITION_STAGES:
            assigned.add(name)
    return assigned


def symlink_refusal(where: str, kind: str = "folder") -> str:
    """One wording for every refusal to write through a symlink.

    It was worded three ways for one situation, depending on where the link
    pointed; one gave container paths and never said "symlink", and none
    said what to do.

    Args:
        where: The link, relative to the pack, as ModelingRules/AcmeWidgetModelingRule.
        kind: What the link stands in for: folder or file.
    """
    return (
        f"{where} is a symlink; summon does not write through one. Replace the "
        f"link with the {kind} and run again."
    )


class RuleImporterBase:
    """Common file-writing and naming behaviour for rule importers."""

    def __init__(self, packs_dir: Path):
        """
        Initialise the importer.

        Args:
            packs_dir: Path to the Packs directory.
        """
        self.packs_dir = packs_dir

    def _validate_stem(self, stem: str, required_suffix: str, validator: str) -> None:
        """Reject a stem that is unsafe as a path segment or fails the SDK.

        Args:
            stem: Candidate package stem.
            required_suffix: Suffix the content type's id must carry.
            validator: demisto-sdk validator id, for the error message.
        """
        if not stem:
            raise ValueError("Package stem is empty")
        if stem in (".", ".."):
            raise ValueError(f"Package stem is a path traversal segment: {stem!r}")
        if "/" in stem or "\\" in stem:
            raise ValueError(f"Package stem contains a path separator: {stem!r}")
        if Path(stem).is_absolute():
            raise ValueError(f"Package stem is an absolute path: {stem!r}")
        if not stem.endswith(required_suffix):
            raise ValueError(
                f"Package stem '{stem}' must end with '{required_suffix}' "
                f"(demisto-sdk validator {validator})"
            )

    def _assert_within(self, candidate: Path, root: Path) -> None:
        """Raise if a resolved path escapes the pack directory."""
        try:
            candidate.resolve().relative_to(root.resolve())
        except ValueError:
            raise ValueError(
                f"Path '{candidate}' resolves outside the pack directory "
                f"'{root}'; refusing to write"
            )

    def _write(self, package_dir: Path, filename: str, content: str, pack_path: Path) -> dict:
        """Write one package file, guarding against symlink and path escape."""
        file_path = package_dir / filename
        if file_path.is_symlink():
            raise ValueError(symlink_refusal(str(file_path.relative_to(pack_path)), "file"))
        self._assert_within(file_path, pack_path)
        overwritten = file_path.exists()
        file_path.write_text(content, encoding="utf-8")
        return {
            "filename": filename,
            "path": str(file_path),
            "overwritten": overwritten,
        }

    def _explicit_names(
        self, name: str, base: str, id_suffix: str, name_suffix: str
    ) -> tuple[str, str]:
        """Return (stem, display name) for an explicit --name, keeping its casing.

        Tokenising lowers every token, so an acronym given in --name was lost
        (CiscoIOSXR became Cisco Iosxr). base is the name with any rule suffix
        already removed. A name that leaves no base is refused rather than
        replaced: falling back to the dataset or the pack wrote a rule under a
        name nobody gave, and a name with no ASCII letter or digit made the
        id the bare suffix, which every such name shares.
        """
        base = base.strip()
        if not base:
            raise ValueError(
                f"--name {name!r} is only the '{name_suffix}' suffix, which is "
                f"added anyway, so it leaves no base name; give one such as "
                f"--name AcmeFirewall"
            )
        stem_base = re.sub(r"[^A-Za-z0-9]", "", base)
        if not stem_base:
            raise ValueError(
                f"--name {name!r} holds no ASCII letter or digit, so the rule id "
                f"would be the bare '{id_suffix}'; give a base name such as "
                f"--name AcmeFirewall"
            )
        return stem_base + id_suffix, f"{base} {name_suffix}"

    def _tokenise(self, value: str) -> list[str]:
        """Split a name into lowercase word tokens.

        Breaks on non-alphanumeric separators and on camelCase boundaries, so
        both ``cloudflare_account_audit`` and ``CloudflareAccountAudit`` yield
        ``["cloudflare", "account", "audit"]``.
        """
        tokens = []
        for chunk in re.split(r"[^A-Za-z0-9]+", value):
            if not chunk:
                continue
            for part in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z0-9]+|[0-9]+", chunk):
                tokens.append(part.lower())
        return tokens

    def _strip_raw(self, dataset: str) -> str:
        """Drop a trailing ``_raw`` suffix from a dataset name."""
        return dataset[:-4] if dataset.endswith("_raw") else dataset

    def _normalise_line_endings(self, value: str) -> str:
        """Normalise CRLF and CR to LF.

        Console paste frequently carries Windows line endings.
        """
        return value.replace("\r\n", "\n").replace("\r", "\n")

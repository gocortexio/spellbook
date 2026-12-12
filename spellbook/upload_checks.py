# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: GoCortexIO
"""
Upload pre-flight checks: what a pack lacks, or will lose, on its way up.

Neither is a validation finding. Both are about the upload itself, so upload
runs them whether or not --skip-validation is given, and validate does not.
An error among them refuses the upload before the tenant is contacted.
"""

import json
from pathlib import Path

import yaml

from .xsiam_validator import (
    SDK_PACK_DEFAULT_MARKETPLACES,
    ValidationIssue,
    XSIAMValidator,
    _root_key_line,
    _sdk_bool,
)

# The files demisto-sdk's PA128 requires in every pack (PA128_validate_pack_files
# find_related_files: the pack's README, .secrets-ignore and .pack-ignore), in
# the pack's own directory.
PACK_REQUIRED_FILES = ("README.md", ".pack-ignore", ".secrets-ignore")
# The one of them an upload cannot do without: demisto-sdk copies the README
# into the pack it zips and fails the upload when there is none, so upload
# refuses the pack before it contacts the tenant. The other two are read, not
# uploaded, and stay a warning.
PACK_README = "README.md"
MISSING_PACK_README_RULE = "missing_pack_readme"
MISSING_PACK_FILES_RULE = "missing_pack_files"

# Pack folders that hold no content item demisto-sdk uploads. Test playbooks
# are left out of every upload (CONTENT_TYPES_EXCLUDED_FROM_UPLOAD).
NOT_UPLOADED_DIRS = {"ReleaseNotes", "doc_files", "doc_imgs", "test_data", "TestPlaybooks"}

ITEM_SUFFIXES = (".yml", ".json")


def check_pack_files(pack_path: Path) -> list[ValidationIssue]:
    """Check the pack holds the files PA128 requires.

    A pack made by `spellbook create` has all three, so a missing one means it
    was made or copied some other way. validate and build fail it through
    PA128, but upload with --skip-validation, or after neither, meets it only
    as demisto-sdk's "Could not find pack-ignore file" or as a failed dump.

    A missing README.md is an error, and upload refuses the pack on it: the
    upload cannot succeed without one (PACK_README). A missing .pack-ignore or
    .secrets-ignore is a warning, since the upload goes through without them.

    Args:
        pack_path: The pack directory.

    Returns:
        An error for a missing README.md, then one warning naming the other
        missing files; nothing when all three are there.
    """
    missing = [name for name in PACK_REQUIRED_FILES if not (pack_path / name).exists()]
    issues = []
    if PACK_README in missing:
        issues.append(ValidationIssue(
            rule_name=MISSING_PACK_README_RULE,
            severity="error",
            file_path=pack_path.name,
            message=f"missing {PACK_README}",
            consequence=(
                "demisto-sdk copies README.md into the pack it uploads and fails "
                "the upload without it, so upload refuses the pack before it "
                "contacts the tenant; validate and build fail it too (PA128)"
            ),
            remediation=f"create {pack_path.name}/{PACK_README}; an empty file is enough",
        ))
    others = [name for name in missing if name != PACK_README]
    if others:
        issues.append(ValidationIssue(
            rule_name=MISSING_PACK_FILES_RULE,
            severity="warning",
            file_path=pack_path.name,
            message=f"missing {', '.join(others)}",
            consequence=(
                "validate and build fail the pack (PA128) until "
                f"{'it exists' if len(others) == 1 else 'they exist'}; "
                "the upload itself goes through without "
                f"{'it' if len(others) == 1 else 'them'}"
            ),
            remediation=(
                f"create {'it' if len(others) == 1 else 'them'} in "
                f"{pack_path.name}/; an empty file is enough, and .pack-ignore and "
                f".secrets-ignore are read by demisto-sdk, not uploaded"
            ),
        ))
    return issues


def check_pack_metadata(pack_path: Path) -> list[ValidationIssue]:
    """Check pack_metadata.json can be read, as validate does.

    demisto-sdk cannot dump a pack whose metadata does not parse: it used to
    reach the SDK, after the tenant had been contacted, and end in a long
    traceback. upload refuses the pack before that, on the same
    pack_metadata_unreadable finding validate gives, as it refuses a missing
    README.md.

    Args:
        pack_path: The pack directory.

    Returns:
        One error when the file is missing, unreadable, empty, not JSON or
        not a JSON object; nothing when it can be read.
    """
    return XSIAMValidator(pack_path.parent)._check_pack_metadata_readable(pack_path)


def _package_descriptor(package: Path) -> Path | None:
    """Return the file demisto-sdk reads a package directory's item from.

    The YAML named after the directory, else the first YAML, and the same
    for JSON when there is no YAML (a list's <name>.json beside its data).
    """
    for suffix in ITEM_SUFFIXES:
        files = sorted(p for p in package.iterdir() if p.suffix == suffix and p.is_file())
        if not files:
            continue
        preferred = package / f"{package.name}{suffix}"
        return preferred if preferred in files else files[0]
    return None


def upload_items(pack_path: Path) -> list[Path]:
    """Return the files demisto-sdk reads the pack's uploadable items from.

    Every .yml or .json directly in a content folder is an item, and so is a
    package directory there, read from its descriptor.

    Args:
        pack_path: The pack directory.

    Returns:
        The item files, sorted.
    """
    items = []
    for folder in sorted(pack_path.iterdir()):
        if (not folder.is_dir() or folder.name.startswith(".")
                or folder.name in NOT_UPLOADED_DIRS):
            continue
        for child in sorted(folder.iterdir()):
            if child.name.startswith(".") or child.name == "test_data":
                continue
            if child.is_file() and child.suffix in ITEM_SUFFIXES:
                items.append(child)
            elif child.is_dir():
                descriptor = _package_descriptor(child)
                if descriptor is not None:
                    items.append(descriptor)
    return items


def _pack_marketplaces(pack_path: Path) -> tuple[list[str], bool] | None:
    """Return the marketplaces the pack's items inherit, as demisto-sdk reads them.

    Returns:
        (marketplaces, whether they are demisto-sdk's default because
        pack_metadata.json names none), or None when pack_metadata.json
        cannot be read; upload's pack-level check reports that.
    """
    try:
        text = (pack_path / "pack_metadata.json").read_text(encoding="utf-8-sig")
        metadata = json.loads(text or "{}")
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(metadata, dict):
        return None
    raw = metadata.get("marketplaces")
    if isinstance(raw, list) and raw:
        return [str(m) for m in raw], False
    return list(SDK_PACK_DEFAULT_MARKETPLACES), True


def check_marketplace_drops(
    pack_path: Path, target: str, strict: bool = False, flag_name: str | None = None
) -> list[ValidationIssue]:
    """Name each item an upload to target will leave out.

    demisto-sdk dumps a pack item by item and skips any item whose effective
    marketplaces lack the target - its own non-empty `marketplaces` list,
    otherwise the pack's - logging that only at DEBUG. Its marketplace
    mismatch table covers single items uploaded on their own, never the items
    of a pack, so the upload reports success and the item is simply absent
    from the tenant.

    Items that inherit the pack's marketplaces share one finding, since one
    edit to pack_metadata.json fixes them all; it is made whenever the pack's
    marketplaces lack the target, even with no item to inherit them, and is
    the only report of that. An item with a list of its own gets its own. The SDK also intersects that list with what each content
    type supports; that per-type table is not mirrored, so an item dropped
    only by its type (a Job under --xsiam) is not named here.

    Args:
        pack_path: The pack directory.
        target: The marketplace being uploaded to, platform or marketplacev2.
        strict: Report errors rather than warnings (--strict-marketplace).
        flag_name: The upload flag that chose target, named in the pack-level
            finding; None leaves it out.

    Returns:
        The findings, in item order.
    """
    inherited = _pack_marketplaces(pack_path)
    if inherited is None:
        return []
    pack_marketplaces, defaulted = inherited
    severity = "error" if strict else "warning"
    consequence = (
        "demisto-sdk leaves out of the upload every item whose marketplaces do "
        "not include the target, and says nothing; the upload reports success "
        "and the rest of the pack installs without it"
    )
    issues, inheriting = [], []
    for item in upload_items(pack_path):
        try:
            text = item.read_text(encoding="utf-8")
            data = json.loads(text) if item.suffix == ".json" else yaml.safe_load(text)
        except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError):
            # An unreadable item is demisto-sdk's to report.
            continue
        if not isinstance(data, dict):
            continue
        own = data.get("marketplaces")
        shown = str(item.relative_to(pack_path.parent))
        if own is None or own == []:
            if target not in pack_marketplaces:
                inheriting.append(shown)
            continue
        if not isinstance(own, list) or target in [str(m) for m in own]:
            continue
        if target == "marketplacev2" and _sdk_bool(data.get("isllm")):
            fix = (
                "upload with --platform: demisto-sdk expects a prompt-backed "
                "script (isllm) to have only the 'platform' marketplace (AG101), "
                "so it never reaches a legacy XSIAM tenant"
            )
        elif target == "marketplacev2":
            fix = (
                "upload with --platform, or add 'marketplacev2' to its "
                "marketplaces if the item belongs on a legacy XSIAM tenant"
            )
        elif target not in pack_marketplaces:
            # Inheriting the pack's list would not include it either.
            fix = f"add '{target}' to its marketplaces"
        else:
            fix = (
                f"add '{target}' to its marketplaces, or remove the list so it "
                f"inherits the pack's"
            )
        issues.append(ValidationIssue(
            rule_name="marketplace_drops_item",
            severity=severity,
            file_path=shown,
            line_number=_root_key_line(text, "marketplaces") if item.suffix == ".yml" else None,
            message=(
                f"will not be uploaded to '{target}': its marketplaces are "
                f"[{', '.join(str(m) for m in own)}]"
            ),
            consequence=consequence,
            remediation=fix,
        ))
    if target not in pack_marketplaces:
        listed = ", ".join(pack_marketplaces)
        required = f" (required by {flag_name})" if flag_name else ""
        if defaulted:
            message = (
                f"names no marketplaces, and demisto-sdk's default, [{listed}], "
                f"does not include '{target}'{required}"
            )
            fix = f"give pack_metadata.json a marketplaces array that includes '{target}'"
        else:
            message = f"marketplaces [{listed}] do not include '{target}'{required}"
            fix = f"add '{target}' to the marketplaces array in pack_metadata.json"
        if inheriting:
            count = len(inheriting)
            message += (
                f", so {count} item{'' if count == 1 else 's'} will not be "
                f"uploaded: {', '.join(inheriting)}"
            )
            fix += ", or give each item a marketplaces list of its own that names it"
        issues.insert(0, ValidationIssue(
            rule_name="marketplace_drops_item",
            severity=severity,
            file_path=f"{pack_path.name}/pack_metadata.json",
            message=message,
            consequence=consequence if inheriting else (
                "demisto-sdk leaves out of the upload every item that inherits "
                "the pack's marketplaces, and says nothing"
            ),
            remediation=fix,
        ))
    return issues

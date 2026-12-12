# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: GoCortexIO
"""
Parsing Rule Importer

Turns raw XIF text into a complete parsing rule package, the way
modeling_importer does for data model rules.

A parsing rule is a file set, not a file: the YAML descriptor is the content
item demisto-sdk enumerates, and the XIF is found by stem. Creating the pair
by hand is easy to get half right, and a lone XIF is invisible to every tool
in the chain, so the pack uploads and installs while the rule never deploys.
Emitting both together removes that failure.

Unlike the modelling importer, there is nothing in demisto-sdk to mirror
here: the SDK never reads the `[INGEST: ...]` header, treating the XIF as
opaque and binding it purely by filename stem. The header is parsed only to
name the package after its target dataset.
"""

import re

import yaml

from . import HOUSE_FROM_VERSION

from spellbook.rule_importer import (
    INGEST_HEADER_PATTERN,
    MODEL_HEADER_PATTERN,
    RuleImporterBase,
    assigned_names,
    blank_comments_and_strings,
    symlink_refusal,
)
from spellbook.xsiam_validator import XSIAMValidator


# The INGEST header names the dataset the rule writes into. Quotes are
# optional in XIF, and both forms appear in tenant exports.
TARGET_DATASET_PATTERN = re.compile(
    r'target_dataset\s*=\s*"?([a-zA-Z_0-9]+)"?', re.IGNORECASE
)

# The expression validate's invalid_ingest_content_id rule fails a parsing rule
# on, taken from that rule so the warning at import and the error at validate
# cannot disagree.
INGEST_CONTENT_ID_PATTERN = re.compile(
    next(
        rule.pattern for rule in XSIAMValidator.RULES
        if rule.name == "invalid_ingest_content_id"
    ),
    re.MULTILINE,
)

# Validator PR101 requires the id to end with 'ParsingRule' and the name to
# end with 'Parsing Rule'.
PARSING_RULE_ID_SUFFIX = "ParsingRule"
PARSING_RULE_NAME_SUFFIX = "Parsing Rule"

DEFAULT_FROM_VERSION = HOUSE_FROM_VERSION


class ParsingRuleImporter(RuleImporterBase):
    """Creates parsing rule packages from XIF text."""

    def import_from_xif(
        self,
        xif_content: str,
        pack_name: str,
        name: str | None = None,
    ) -> dict:
        """Import a parsing rule from XIF text.

        Args:
            xif_content: Raw XIF rule text.
            pack_name: Target pack name.
            name: Base name for the rule, or None to derive one from the
                target dataset. The 'ParsingRule' suffix is appended
                automatically.

        Returns:
            Result dictionary describing the package that was written.

        Raises:
            ValueError: If the input is not a usable parsing rule, or the
                target pack is missing or unsafe to write to.
        """
        xif = self._normalise_line_endings(xif_content)

        if not xif.strip():
            raise ValueError("No XIF content provided")

        if not INGEST_HEADER_PATTERN.search(xif):
            if MODEL_HEADER_PATTERN.search(xif):
                # The header is there; the rule is the other kind, so copying
                # the header again would not help.
                raise ValueError(
                    "Input is a data model rule (it has a [MODEL: ...] header), "
                    "not a parsing rule. Pipe it to spellbook summon datamodel "
                    f"{pack_name} instead."
                )
            raise ValueError(
                "Input does not look like a parsing rule: no [INGEST: ...] header "
                "found. Copy the rule text from the tenant rule editor, including "
                "its header line."
            )

        datasets = self.extract_target_datasets(xif)
        if not datasets:
            raise ValueError(
                "No target_dataset found in the [INGEST:] header. Expected a header "
                'of the form [INGEST:vendor="acme", product="widget", '
                'target_dataset="acme_widget_raw", no_hit=drop].'
            )

        pack_path = self.packs_dir / pack_name
        if not pack_path.exists():
            raise ValueError(f"Pack not found: {pack_name}")

        rules_dir = pack_path / "ParsingRules"
        if rules_dir.is_symlink():
            raise ValueError(symlink_refusal("ParsingRules"))

        resolved_stem, display_name = self._derive_names(pack_name, datasets, name)
        self._validate_stem(resolved_stem, PARSING_RULE_ID_SUFFIX, "PR101")

        package_dir = rules_dir / resolved_stem
        # Named as a symlink before the escape check, which gave container
        # paths and never said why.
        if package_dir.is_symlink():
            raise ValueError(symlink_refusal(f"ParsingRules/{resolved_stem}"))
        self._assert_within(package_dir, pack_path)

        package_dir.mkdir(parents=True, exist_ok=True)

        files = [
            self._write(
                package_dir,
                f"{resolved_stem}.yml",
                self._build_yaml(resolved_stem, display_name),
                pack_path,
            ),
            self._write(
                package_dir, f"{resolved_stem}.xif", self._build_xif(xif), pack_path
            ),
        ]

        warnings = []
        if len(datasets) > 1:
            warnings.append(
                f"XIF declares {len(datasets)} target datasets "
                f"({', '.join(datasets)}); the package is named after the first"
            )
        if not self.assigns_time(xif):
            warnings.append(
                "rule never assigns _time - events will carry their ingestion "
                "time, so confirm the source has no event timestamp to parse"
            )
        if INGEST_CONTENT_ID_PATTERN.search(xif):
            warnings.append(
                "the [INGEST:] header carries content_id, which the platform "
                "rejects - validation will fail until it is removed"
            )

        return {
            "stem": resolved_stem,
            "package_dir": str(package_dir),
            "datasets": datasets,
            "files": files,
            "warnings": warnings,
        }

    def assigns_time(self, xif: str) -> bool:
        """Whether the rule assigns _time, as opposed to merely mentioning it.

        A substring test passed a rule that assigns only event_timestamp, and
        one that names _time in a comment or a string. Read like the modelling
        importer reads a rule: comments, strings and [...] headers removed,
        and only a top-level `_time =` outside a filter stage counts.
        """
        body = re.sub(r"\[[^\]]*\]", " ", blank_comments_and_strings(xif))
        return any(name.lower() == "_time" for name in assigned_names(body))

    def extract_target_datasets(self, xif: str) -> list[str]:
        """Return the target datasets declared in the XIF, ordered and deduped."""
        seen = []
        for match in TARGET_DATASET_PATTERN.finditer(xif):
            dataset = match.group(1).strip('"')
            if dataset and dataset not in seen:
                seen.append(dataset)
        return seen

    def _derive_names(
        self, pack_name: str, datasets: list[str], name: str | None
    ) -> tuple[str, str]:
        """Derive the package stem and the display name for the rule.

        Named after the target dataset by default, so a pack can carry a
        parsing rule per source without collision, matching how the modelling
        importer names its packages. The pack name is only a fallback.

        An explicit name keeps the casing it was given, as in the modelling
        importer: tokenising lowered CiscoIOSXR to "Cisco Iosxr". One that
        leaves no base is refused there and here alike, where it used to fall
        back to the pack name (the modelling importer fell back to the dataset).
        """
        if name:
            return self._explicit_names(
                name,
                self._strip_rule_suffix(name),
                PARSING_RULE_ID_SUFFIX,
                PARSING_RULE_NAME_SUFFIX,
            )

        tokens = self._tokenise(self._strip_raw(datasets[0]))

        if not tokens:
            tokens = self._tokenise(pack_name)
        if not tokens:
            tokens = ["dataset"]

        capitalised = [t[:1].upper() + t[1:] for t in tokens]
        stem = "".join(capitalised) + PARSING_RULE_ID_SUFFIX
        display_name = " ".join(capitalised) + f" {PARSING_RULE_NAME_SUFFIX}"
        return stem, display_name

    def _strip_rule_suffix(self, name: str) -> str:
        """Drop a trailing ParsingRule / Parsing Rule suffix if the user
        included one, so it is not doubled when the suffix is re-appended."""
        collapsed = re.sub(r"[^a-z0-9]", "", name.lower())
        if collapsed.endswith("parsingrule") or collapsed.endswith("parsingrules"):
            return re.sub(
                r"[\s_-]*parsing[\s_-]*rules?\s*$", "", name, flags=re.IGNORECASE
            )
        return name

    def _build_yaml(self, stem: str, display_name: str) -> str:
        """Build the rule YAML.

        The rules and samples keys must be empty strings; the XIF is located
        by filename stem, not by these values. tags is a list for parsing
        rules, unlike modelling rules where it is a string.
        """
        data = {
            "id": stem,
            "name": display_name,
            "fromversion": DEFAULT_FROM_VERSION,
            "tags": [],
            "rules": "",
            "samples": "",
        }
        return yaml.dump(
            data, default_flow_style=False, allow_unicode=True, sort_keys=False
        )

    def _build_xif(self, xif: str) -> str:
        """Return the rule text with a single trailing newline."""
        return xif.rstrip("\n") + "\n"

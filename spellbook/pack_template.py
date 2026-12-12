# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: GoCortexIO
"""
Pack Template Module

Creates new content pack scaffolding from templates.
"""

import json
import os
import shutil
import uuid
from pathlib import Path

import click
import yaml

from . import HOUSE_FROM_VERSION
from .config import directory_inside, load_config
from .sdk_console import display_path


# The author image is bundled inside the package so it ships in both the
# container (COPY spellbook/) and the wheel. demisto-sdk auto-detects an
# author image at the pack root named Author_image.png.
AUTHOR_IMAGE_FILENAME = "Author_image.png"
AUTHOR_IMAGE_SOURCE = Path(__file__).parent / "assets" / AUTHOR_IMAGE_FILENAME


# The contributor credit a newly scaffolded pack carries.
#
# Deliberately a fixed value rather than the pack author. Those are two
# different things: `author` names the organisation publishing the pack
# (GoCortexIO), while this names the person accountable for the content, and a
# pack routinely wants both. Deriving this from --author made it impossible to
# set them differently, which is the shape the estate actually needs and which
# its release gate pins.
#
# It is this project's own attribution by decision of the repository owner:
# an unedited pack credits the maintainer, and anyone who wants different
# credit edits one line. The address is a role account, not a personal one.
DEFAULT_CONTRIBUTORS = ["Simon Sigre (packs@gocortex.io)"]

# Characters git refuses in a ref name (git check-ref-format), and so in the
# pack's version tag, <name>-vX.Y.Z, besides the slash and whitespace that
# pack_name_problem names on their own.
GIT_REF_FORBIDDEN = set("~^:?*[\\")


def pack_name_problem(pack_name: str) -> str | None:
    """Return why pack_name cannot name a pack, or None when it can.

    create accepted "" (scaffolding into Packs/ itself), "Outer/Inner" (a
    nested pack no bulk command finds) and "My Pack" (whose version tag is
    not a valid git ref), and reported [OK] for each.
    """
    if pack_name in ("", "."):
        return "give the pack a name, such as MyPack"
    if "/" in pack_name or "\\" in pack_name or any(c.isspace() for c in pack_name):
        return (
            "a pack name is a single folder name with no slash or space "
            "(its version tag, <name>-vX.Y.Z, must be a valid git tag)"
        )
    if pack_name == "..":
        return None  # refused by create_pack as pointing outside Packs/
    if (
        any(c in GIT_REF_FORBIDDEN or ord(c) < 32 or ord(c) == 127 for c in pack_name)
        or ".." in pack_name or "@{" in pack_name or pack_name.startswith(".")
    ):
        return (
            f"its version tag, {pack_name}-vX.Y.Z, would not be a valid git "
            f"tag; use letters, digits, hyphens and underscores, such as MyPack"
        )
    return None


class PackAlreadyExists(Exception):
    """Raised when `create` is asked to scaffold over an existing pack.

    Scaffolding is not idempotent: it rewrites pack_metadata.json and README.md
    from the template. Doing that to a pack under development silently discards
    a hand-written README and regresses currentVersion to 1.0.0, leaving a
    ReleaseNotes directory that disagrees with the metadata.
    """


class PackTemplate:
    """Creates new pack structures from templates."""

    CONTENT_DIRECTORIES = [
        "Integrations",
        "Scripts",
        "Playbooks",
        "IncidentTypes",
        "IncidentFields",
        "Layouts",
        "Classifiers",
        "CorrelationRules",
        "ParsingRules",
        "ModelingRules",
        "XSIAMDashboards",
        "XSIAMReports",
        "Triggers",
        "Jobs",
        "XDRCTemplates",
        "ReleaseNotes",
    ]

    XSIAM_DIRECTORIES = [
        "CorrelationRules",
        "ParsingRules",
        "ModelingRules",
        "XSIAMDashboards",
        "XSIAMReports",
        "Triggers",
        "Jobs",
        "XDRCTemplates",
    ]

    def __init__(self, config_path: str = "spellbook.yaml"):
        """
        Initialise the pack template generator.

        Args:
            config_path: Path to the spellbook configuration file.
        """
        self.config = self._load_config(config_path)
        self._repo_root = Path(config_path).resolve().parent
        self.packs_dir = directory_inside(
            config_path, self._repo_root, "packs_directory",
            self.config.get("packs_directory", "Packs"),
        )
        self.defaults = self.config.get("defaults", {})

    def _load_config(self, config_path: str) -> dict:
        """Load configuration from YAML file; raises InvalidConfig."""
        return load_config(config_path)

    def create_pack(
        self,
        pack_name: str,
        description: str = "",
        author: str | None = None,
        categories: list[str] | None = None,
        create_directories: list[str] | None = None,
        include_author_image: bool = True,
        force: bool = False,
    ) -> Path:
        """
        Create a new pack with standard structure.

        Args:
            pack_name: Name of the pack (no spaces).
            description: Short description of the pack.
            author: Author name (uses default if not provided).
            categories: List of categories.
            create_directories: Content directories to create. None creates
                CONTENT_DIRECTORIES; an empty list creates none.
            include_author_image: Scaffold the bundled author image at the
                pack root.
            force: Scaffold over a pack that already exists.

        Returns:
            Path to the created pack directory.

        Raises:
            PackAlreadyExists: If the pack is already there and force is False.
        """
        problem = pack_name_problem(pack_name)
        if problem:
            raise ValueError(f"Invalid pack name: '{pack_name}' - {problem}")
        pack_path = (self.packs_dir / pack_name).resolve()
        try:
            pack_path.relative_to(self.packs_dir)
        except ValueError:
            raise ValueError(
                f"Invalid pack name '{pack_name}': it points outside "
                f"{self.packs_dir.name}/. Give the pack's folder name, for "
                f"example MyPack."
            )
        if pack_path == self.packs_dir:
            raise ValueError(
                f"Invalid pack name: '{pack_name}' - give the pack a name, such as MyPack"
            )
        # Refuse an existing pack rather than scaffolding over it. This used
        # to overwrite pack_metadata.json and README.md unconditionally, so a
        # re-run of a scaffolding step - the natural move for an agent unsure
        # whether a pack exists - replaced a hand-written README, reset the
        # version to 1.0.0 while ReleaseNotes/ still held the old one, and
        # reported success.
        if not force and (pack_path / "pack_metadata.json").exists():
            raise PackAlreadyExists(
                f"{pack_name} already exists at {display_path(pack_path)}"
            )

        pack_path.mkdir(parents=True, exist_ok=True)

        self._create_metadata(
            pack_path,
            pack_name,
            description,
            author,
            categories
        )

        self._create_readme(pack_path, pack_name, description)

        # --force replaces the metadata and README only. The ignore files and
        # the credit are the author's: replacing them dropped ignore entries,
        # emptied the secrets allow-list and restored the default credit,
        # under a plain [OK].
        if not (pack_path / ".pack-ignore").exists():
            self._create_pack_ignore(pack_path)

        if not (pack_path / ".secrets-ignore").exists():
            self._create_secrets_ignore(pack_path)

        if not (pack_path / "CONTRIBUTORS.json").exists():
            self._create_contributors(pack_path)

        if include_author_image:
            self._create_author_image(pack_path)

        # An empty list means no content folders, so test for None rather
        # than truthiness: `[] or CONTENT_DIRECTORIES` gave the minimal
        # template all sixteen, each a .gitkeep validate then warns about.
        directories = (
            self.CONTENT_DIRECTORIES
            if create_directories is None
            else create_directories
        )
        for directory in directories:
            dir_path = pack_path / directory
            dir_path.mkdir(exist_ok=True)
            gitkeep = dir_path / ".gitkeep"
            gitkeep.touch()

        return pack_path

    def _create_author_image(self, pack_path: Path) -> None:
        """Copy the bundled author image to the pack root as Author_image.png.

        Skips silently if the bundled asset is missing, and does not overwrite
        an existing author image.
        """
        if not AUTHOR_IMAGE_SOURCE.exists():
            return
        target = pack_path / AUTHOR_IMAGE_FILENAME
        if target.exists():
            return
        shutil.copyfile(AUTHOR_IMAGE_SOURCE, target)

    def _create_metadata(
        self,
        pack_path: Path,
        pack_name: str,
        description: str,
        author: str | None,
        categories: list[str] | None
    ) -> None:
        """Create pack_metadata.json file."""
        metadata = {
            "name": pack_name,
            "description": description or f"{pack_name} content pack",
            "support": self.defaults.get("support", "community"),
            "currentVersion": "1.0.0",
            "author": author or self.defaults.get("author", ""),
            "url": self.defaults.get("url", ""),
            "email": self.defaults.get("email", ""),
            "categories": categories or self.defaults.get("categories", []),
            "tags": self.defaults.get("tags", []),
            "useCases": self.defaults.get("useCases", []),
            "keywords": self.defaults.get("keywords", []),
            "marketplaces": self.defaults.get(
                "marketplaces",
                ["xsoar", "marketplacev2", "platform"]
            ),
            # Read from config like every other identity field. It was
            # hardcoded empty, so no amount of configuration could populate it
            # and a marketplace reviewer asked for it on a submitted pack.
            "githubUser": self.defaults.get("githubUser", [])
        }

        metadata_path = pack_path / "pack_metadata.json"
        with open(metadata_path, "w", encoding="utf-8") as f:
            json.dump(metadata, f, indent=2)
            f.write("\n")

    def _create_readme(
        self,
        pack_path: Path,
        pack_name: str,
        description: str
    ) -> None:
        """Create README.md file."""
        readme_content = f"""# {pack_name}

{description or f'{pack_name} content pack'}

## Overview

This pack contains content for use with Cortex Platform.

## Content Items

### Parsing Rules

Rules for parsing raw log data into structured fields.

### Modelling Rules

Rules for mapping parsed data to the XDM (Cross Data Model) schema.

### Correlation Rules

Detection rules that identify security events and generate alerts.

### XSIAM Dashboards

Visual dashboards for monitoring and analysis.

### XSIAM Reports

Report templates for scheduled reporting.

### Integrations

(List integrations here)

### Scripts

(List scripts here)

### Playbooks

(List playbooks here)

### Triggers

Automation triggers for event-driven workflows.

### Jobs

Scheduled jobs for recurring tasks.

## Installation

Upload the pack zip file to your Cortex Platform instance.

## Requirements

- Cortex Platform {HOUSE_FROM_VERSION} or later

## Support

For support, please refer to the pack metadata for contact information.

## Version History (Managed by GoCortex Spellbook)

<!-- spellbook:version-history:start -->
### 1.0.0

- Initial release.

<!-- spellbook:version-history:end -->
"""
        readme_path = pack_path / "README.md"
        with open(readme_path, "w", encoding="utf-8") as f:
            f.write(readme_content)

    def _create_contributors(self, pack_path: Path) -> None:
        """Write CONTRIBUTORS.json with the default contributor credit.

        demisto-sdk reads this file as a flat list of contributor names and
        renders them into the pack README, so the format is an array of
        strings and nothing else. Validation requires it, so scaffolding it
        keeps a freshly created pack passing; edit it to credit whoever
        actually maintains the content.

        NOT derived from --author. That flag names the publishing organisation
        and belongs in pack_metadata.json; this names the person accountable
        for the content. A pack commonly wants both, and while one input drove
        both fields it was impossible to set them differently - `create -a
        GoCortexIO` produced ["GoCortexIO"] here, which the content estate's
        release gate then refused, on a file the author had never opened.

        Because the value is fixed there is no longer an unset case: the file
        is always written, and a freshly created pack always passes the
        contributor checks.
        """
        path = pack_path / "CONTRIBUTORS.json"
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(list(DEFAULT_CONTRIBUTORS), handle, indent=4)
            handle.write("\n")

    def _create_pack_ignore(self, pack_path: Path) -> None:
        """Create .pack-ignore file."""
        content = """# Pack ignore file
# Use this file to ignore specific linter errors or tests

# Ignore a specific test
# [file:playbook-Test.yml]
# ignore=auto-test

# Ignore linter errors
# [file:integration.yml]
# ignore=IN126,PA116

# Require network for tests
# [tests_require_network]
# integration-id
"""
        ignore_path = pack_path / ".pack-ignore"
        with open(ignore_path, "w", encoding="utf-8") as f:
            f.write(content)

    def _create_secrets_ignore(self, pack_path: Path) -> None:
        """Create an empty .secrets-ignore file.

        Empty, as demisto-sdk init writes it. The file has no comment syntax:
        demisto-sdk's secrets scanner takes every line as a literal allow-list
        entry, so the commented template this used to write allow-listed its
        own prose, and every pack shipped it to review unchanged.
        """
        (pack_path / ".secrets-ignore").write_text("", encoding="utf-8")

    def _create_correlation_rule(self, pack_path: Path, pack_name: str) -> None:
        """Create sample correlation rule for Cortex Platform.
        
        Follows the demisto-sdk correlationrule.yml schema with all required
        fields. Based on working examples from demisto/content repository.
        """
        rules_dir = pack_path / "CorrelationRules"
        rules_dir.mkdir(exist_ok=True)

        rule_name = f"{pack_name} - Multiple Failed Login Attempts"
        vendor = pack_name.lower()
        dataset = f"{vendor}_raw"
        global_id = str(uuid.uuid4())

        rule_yml = f"""alert_category: CREDENTIAL_ACCESS
alert_description: Multiple failed login attempts detected from $xdm.source.ipv4 targeting $xdm.target.user.username which may indicate a brute force attack.
alert_fields:
  actor_effective_username: xdm.source.user.username
  agent_hostname: xdm.source.host.hostname
alert_name: {pack_name} - Brute Force Attack Detected
dataset: alerts
description: Detects multiple failed authentication attempts from a single source within a short time window indicating a potential brute force attack.
drilldown_query_timeframe: ALERT
execution_mode: REAL_TIME
fromversion: {HOUSE_FROM_VERSION}
global_rule_id: {global_id}
investigation_query_link: dataset = {dataset} | filter user = $xdm.target.user.username
mapping_strategy: CUSTOM
mitre_defs:
  TA0006 - Credential Access:
  - T1110 - Brute Force
name: {rule_name}
severity: SEV_030_MEDIUM
suppression_duration: 1 hours
suppression_enabled: true
suppression_fields: xdm.source.ipv4|xdm.target.user.username
xql_query: |
  datamodel dataset = {dataset}
  | filter xdm.event.type = "AUTHENTICATION" and xdm.event.outcome = "FAILED"
  | fields xdm.event.type, xdm.event.outcome, xdm.source.ipv4, xdm.source.host.hostname, xdm.target.user.username, xdm.source.user.username
"""

        rule_filename = rule_name.replace(" ", "_").replace("-", "_")
        rule_path = rules_dir / f"{rule_filename}.yml"
        with open(rule_path, "w", encoding="utf-8") as f:
            f.write(rule_yml)

        self._create_scheduled_correlation_rule(rules_dir, pack_name, dataset)

    def _create_scheduled_correlation_rule(self, rules_dir: Path, pack_name: str, dataset: str) -> None:
        """Create sample scheduled correlation rule for Cortex Platform.
        
        Demonstrates how to configure a CRON-based scheduled correlation rule
        instead of real-time execution. Requires crontab, execution_mode, and
        search_window fields.
        """
        rule_name = f"{pack_name} - Multiple Failed Login Attempts-Scheduled"
        global_id = str(uuid.uuid4())

        rule_yml = f"""alert_category: CREDENTIAL_ACCESS
alert_description: Multiple failed login attempts detected from $xdm.source.ipv4 targeting $xdm.target.user.username which may indicate a brute force attack.
alert_fields:
  actor_effective_username: xdm.source.user.username
  agent_hostname: xdm.source.host.hostname
alert_name: {pack_name} - Brute Force Attack Detected-Scheduled
crontab: '*/10 * * * *'
dataset: alerts
description: Detects multiple failed authentication attempts from a single source using scheduled execution. Runs every 10 minutes with a 15 minute search window.
drilldown_query_timeframe: ALERT
execution_mode: SCHEDULED
fromversion: {HOUSE_FROM_VERSION}
global_rule_id: {global_id}
investigation_query_link: dataset = {dataset} | filter user = $xdm.target.user.username
mapping_strategy: CUSTOM
mitre_defs:
  TA0006 - Credential Access:
  - T1110 - Brute Force
name: {rule_name}
search_window: 15 minutes
severity: SEV_030_MEDIUM
suppression_duration: 1 hours
suppression_enabled: true
suppression_fields: xdm.source.ipv4|xdm.target.user.username
xql_query: |
  datamodel dataset = {dataset}
  | filter xdm.event.type = "AUTHENTICATION" and xdm.event.outcome = "FAILED"
  | fields xdm.event.type, xdm.event.outcome, xdm.source.ipv4, xdm.source.host.hostname, xdm.target.user.username, xdm.source.user.username
"""

        rule_filename = rule_name.replace(" ", "_").replace("-", "_")
        rule_path = rules_dir / f"{rule_filename}.yml"
        with open(rule_path, "w", encoding="utf-8") as f:
            f.write(rule_yml)

    def _create_parsing_rule(self, pack_path: Path, pack_name: str) -> None:
        """Create sample parsing rule for Cortex Platform.
        
        Follows the demisto-sdk parsingrule.yml schema. The rules and samples
        fields are empty strings as the SDK unifies them automatically.
        Based on working examples from demisto/content repository.
        """
        rules_dir = pack_path / "ParsingRules" / f"{pack_name}ParsingRules"
        rules_dir.mkdir(parents=True, exist_ok=True)

        # Validator PR101 requires the id to end with 'ParsingRule' and the
        # name to end with 'Parsing Rule'.
        rule_id = f"{pack_name}ParsingRule"
        rule_file_base = f"{pack_name}ParsingRules"
        vendor = pack_name.lower()
        dataset = f"{vendor}_raw"

        rule_yml = f"""id: {rule_id}
name: {pack_name} Parsing Rule
fromversion: {HOUSE_FROM_VERSION}
tags: []
rules: ''
samples: ''
"""

        xif_content = f"""[INGEST:vendor="{pack_name}", product="{pack_name}", target_dataset="{dataset}", no_hit=keep]
filter _raw_log ~= "\\d{{4}}-\\d{{2}}-\\d{{2}}T\\d{{2}}:\\d{{2}}:\\d{{2}}"
| alter
    tmp_timestamp = arrayindex(regextract(_raw_log, "(\\d{{4}}-\\d{{2}}-\\d{{2}}T\\d{{2}}:\\d{{2}}:\\d{{2}}[Z\\d\\.]*)"), 0),
    hostname = arrayindex(regextract(_raw_log, "\\d{{4}}-\\d{{2}}-\\d{{2}}T\\d{{2}}:\\d{{2}}:\\d{{2}}[Z\\d\\.]*\\s+(\\S+)"), 0),
    process_name = arrayindex(regextract(_raw_log, "\\d{{4}}-\\d{{2}}-\\d{{2}}T\\d{{2}}:\\d{{2}}:\\d{{2}}[Z\\d\\.]*\\s+\\S+\\s+(\\w+)"), 0),
    message = arrayindex(regextract(_raw_log, "\\d{{4}}-\\d{{2}}-\\d{{2}}T\\d{{2}}:\\d{{2}}:\\d{{2}}[Z\\d\\.]*\\s+\\S+\\s+\\w+[:\\s]+(.*)$"), 0)
| alter
    _time = if(tmp_timestamp ~= "\\.", parse_timestamp("%Y-%m-%dT%H:%M:%E3SZ", tmp_timestamp), parse_timestamp("%Y-%m-%dT%H:%M:%SZ", tmp_timestamp))
| fields -tmp_timestamp;
"""

        with open(rules_dir / f"{rule_file_base}.yml", "w", encoding="utf-8") as f:
            f.write(rule_yml)

        with open(rules_dir / f"{rule_file_base}.xif", "w", encoding="utf-8") as f:
            f.write(xif_content)

    def _create_modeling_rule(self, pack_path: Path, pack_name: str) -> None:
        """Create sample modelling rule for Cortex Platform.
        
        Follows the demisto-sdk modelingrule.yml schema. The rules and schema
        fields are empty strings as the SDK unifies them automatically.
        Based on working VMwareESXi example from demisto/content repository.
        """
        rules_dir = pack_path / "ModelingRules" / f"{pack_name}ModelingRules"
        rules_dir.mkdir(parents=True, exist_ok=True)

        rule_file_base = f"{pack_name}ModelingRules"
        vendor = pack_name.lower()
        dataset = f"{vendor}_raw"

        # Validator MR108 requires the id to end with 'ModelingRule' and the
        # name to end with 'Modeling Rule'.
        rule_yml = f"""fromversion: {HOUSE_FROM_VERSION}
id: {pack_name}ModelingRule
name: {pack_name} Modeling Rule
rules: ''
schema: ''
tags: {pack_name}
"""

        # Two conventions in the XQL below, both taken from official
        # demisto/content modelling rules: the MODEL header leaves the dataset
        # unquoted, and xdm.source.port is integer-typed so it takes
        # to_integer() rather than to_number(), which yields a float.
        xif_content = f"""[MODEL: dataset={dataset}]
alter
    event_type = arrayindex(regextract(_raw_log, "\\d{{4}}-\\d{{2}}-\\d{{2}}T\\d{{2}}:\\d{{2}}:\\d{{2}}[Z\\d\\.]*\\s+\\S+\\s+(\\w+)"), 0),
    username = arrayindex(regextract(_raw_log, "user[=:\\s]+(\\S+)"), 0),
    source_ip = arrayindex(regextract(_raw_log, "from\\s+(\\d+\\.\\d+\\.\\d+\\.\\d+)"), 0),
    source_port = arrayindex(regextract(_raw_log, "port\\s+(\\d+)"), 0),
    message = arrayindex(regextract(_raw_log, "\\d{{4}}-\\d{{2}}-\\d{{2}}T\\d{{2}}:\\d{{2}}:\\d{{2}}[Z\\d\\.]*\\s+\\S+\\s+\\w+[:\\s]+(.*)$"), 0)
| alter
    xdm.event.type = event_type,
    xdm.source.user.username = username,
    xdm.source.ipv4 = source_ip,
    xdm.source.port = to_integer(source_port),
    xdm.event.description = message;
"""

        schema_json = f"""{{
  "{dataset}": {{
    "_raw_log": {{
      "type": "string",
      "is_array": false
    }}
  }}
}}
"""

        with open(rules_dir / f"{rule_file_base}.yml", "w", encoding="utf-8") as f:
            f.write(rule_yml)

        with open(rules_dir / f"{rule_file_base}.xif", "w", encoding="utf-8") as f:
            f.write(xif_content)

        with open(rules_dir / f"{rule_file_base}_schema.json", "w", encoding="utf-8") as f:
            f.write(schema_json)

    def _create_release_notes(self, pack_path: Path, pack_name: str) -> None:
        """Create ReleaseNotes folder with initial version file.
        
        Creates a 1_0_0.md file documenting the initial release.
        """
        notes_dir = pack_path / "ReleaseNotes"
        notes_dir.mkdir(exist_ok=True)

        release_content = f"""#### Parsing Rules

##### {pack_name} Parsing Rule

- Initial release of {pack_name} parsing rules.

#### Modeling Rules

##### {pack_name} Modeling Rule

- Initial release of {pack_name} modelling rules for XDM mapping.

#### Correlation Rules

##### {pack_name} - Multiple Failed Login Attempts

- Initial release of brute force detection correlation rule.

#### XSIAM Dashboards

##### {pack_name} Example

- Initial release of example dashboard.

#### XSIAM Reports

##### {pack_name} Example

- Initial release of example report.
"""

        with open(notes_dir / "1_0_0.md", "w", encoding="utf-8") as f:
            f.write(release_content)

    def _create_xsiam_dashboard(self, pack_path: Path, pack_name: str) -> None:
        """Create sample XSIAM dashboard for Cortex Platform.
        
        Creates an example dashboard JSON file that can be uploaded to XSIAM.
        The dashboard includes a header and sample widgets.
        Structure matches the format exported from XSIAM Dashboard Manager.
        """
        dashboards_dir = pack_path / "XSIAMDashboards"
        dashboards_dir.mkdir(exist_ok=True)
        
        dashboard_id = f"{pack_name.lower()}_example_dashboard"
        dashboard_name = f"{pack_name} Example"
        
        dashboard_data = {
            "dashboards_data": [
                {
                    "name": dashboard_name,
                    "description": f"An example dashboard for {pack_name}",
                    "status": "ENABLED",
                    "layout": [
                        {
                            "id": "row-header",
                            "data": [
                                {
                                    "key": "header",
                                    "data": {
                                        "name": dashboard_name,
                                        "type": "",
                                        "width": 100,
                                        "height": 250,
                                        "description": f"An example dashboard for {pack_name}"
                                    }
                                }
                            ]
                        }
                    ],
                    "global_id": dashboard_id,
                    "metadata": {"params": []}
                }
            ],
            "widgets_data": [],
            "id": dashboard_id,
            "name": dashboard_name
        }
        
        # The store rejects depth-one XSIAM filenames that do not start with
        # "<PackFolder>_" (demisto-sdk XSIAM_DEPTH_1_CHECKS).
        dashboard_path = dashboards_dir / f"{pack_name}_ExampleDashboard.json"
        with open(dashboard_path, "w", encoding="utf-8") as f:
            json.dump(dashboard_data, f, indent=2)
            f.write("\n")
    
    def _create_xsiam_report(self, pack_path: Path, pack_name: str) -> None:
        """Create sample XSIAM report for Cortex Platform.
        
        Creates an example report JSON file that can be uploaded to XSIAM.
        The report includes a header and sample layout.
        Structure matches the format exported from XSIAM Report Templates.
        """
        reports_dir = pack_path / "XSIAMReports"
        reports_dir.mkdir(exist_ok=True)
        
        report_id = f"{pack_name.lower()}_example_report"
        report_name = f"{pack_name} Example"
        
        report_data = {
            "templates_data": [
                {
                    "report_name": report_name,
                    "report_description": f"An example report for {pack_name}",
                    "layout": [
                        {
                            "id": "row-header",
                            "data": [
                                {
                                    "key": "header",
                                    "data": {
                                        "name": report_name,
                                        "type": "",
                                        "width": 100,
                                        "height": 250,
                                        "description": f"An example report for {pack_name}"
                                    }
                                }
                            ]
                        }
                    ],
                    "default_template_id": None,
                    "time_frame": {"relativeTime": 86400000},
                    "global_id": report_id,
                    "time_offset": 0,
                    "metadata": "{\"params\": []}"
                }
            ],
            "widgets_data": [],
            "id": report_id,
            "name": report_name
        }
        
        # See the dashboard note above: the "<PackFolder>_" prefix is required.
        report_path = reports_dir / f"{pack_name}_ExampleReport.json"
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report_data, f, indent=2)
            f.write("\n")

    def create_xsiam_content(self, pack_path: Path, pack_name: str) -> None:
        """Create Cortex Platform content structure.
        
        Creates complete XSIAM content including ParsingRules, ModelingRules,
        CorrelationRules, XSIAMDashboards, XSIAMReports, and ReleaseNotes.

        No Trigger is written. A trigger binds an issue to a playbook by
        the playbook's id, and this sample ships no playbook, so any
        trigger here would bind to nothing. The scaffold used to emit one
        carrying a PLAYBOOK_ID_HERE placeholder, which validation now
        rejects.
        All templates follow the official demisto-sdk schemas and are based
        on working examples from the demisto/content repository.
        """
        self._create_parsing_rule(pack_path, pack_name)
        self._create_modeling_rule(pack_path, pack_name)
        self._create_correlation_rule(pack_path, pack_name)
        self._create_xsiam_dashboard(pack_path, pack_name)
        self._create_xsiam_report(pack_path, pack_name)
        self._create_release_notes(pack_path, pack_name)

    def list_templates(self) -> list[str]:
        """List available pack templates."""
        return ["default", "integration", "playbook", "minimal"]

    def create_from_template(
        self,
        template_name: str,
        pack_name: str,
        description: str = "",
        author: str | None = None,
        include_author_image: bool = True,
        force: bool = False,
    ) -> Path:
        """
        Create a pack from a predefined template.

        Args:
            template_name: Name of the template to use.
            pack_name: Name of the pack.
            description: Pack description.
            author: Pack author (uses the configured default if not provided).
            include_author_image: Scaffold the bundled author image at the
                pack root.

        Returns:
            Path to the created pack.
        """
        templates = {
            "default": self.CONTENT_DIRECTORIES,
            "integration": ["Integrations", "TestPlaybooks"],
            "playbook": ["Playbooks", "Scripts"],
            "minimal": []
        }

        directories = templates.get(template_name, self.CONTENT_DIRECTORIES)
        return self.create_pack(
            pack_name,
            description,
            author=author,
            create_directories=directories,
            include_author_image=include_author_image,
            force=force,
        )

# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: GoCortexIO
"""
Content Importer Module

Handles importing content exported from the Cortex Platform back into
content packs. Supports converting JSON exports to YAML format with
appropriate field transformations, and placing correlation rules authored
as YAML through the same path.
"""

import json
import re
import uuid
from pathlib import Path
from typing import Any

import yaml

from . import HOUSE_FROM_VERSION
from .rule_importer import symlink_refusal
from .xsiam_validator import _Yaml12BoolLoader

# A fromversion the floor comparison can read: dotted numbers, as 8.4.0.
_DOTTED_VERSION = re.compile(r"\d+(?:\.\d+)*")

# Named in every refusal of an input's shape, so the fix is in the message.
ACCEPTED_CORRELATION_INPUT = (
    "summon correlation reads a JSON array of correlation rules (a tenant "
    "export), one rule as a YAML mapping, or several as a YAML list or as "
    "YAML documents separated by ---"
)


class _DuplicateKey(ValueError):
    """A key given twice in one mapping of a rule, JSON or YAML."""

    def __init__(self, key: Any, position: tuple[int, int] | None = None):
        super().__init__(f"found duplicate key {key!r}")
        self.key = key
        self.position = position

    def refusal(self) -> str:
        """What to say: the key, where it is when known, and what to do."""
        where = (
            f" (line {self.position[0]}, column {self.position[1]})"
            if self.position else ""
        )
        return f"{self.key} is given twice in one rule{where} - keep one and summon again"


def _json_key_position(content: str, key: Any) -> tuple[int, int] | None:
    """Where the second of a key given twice is, if the text says so plainly.

    json.loads tells its object_pairs_hook nothing about position. When the
    key appears exactly twice as a key, the second is the one refused; in an
    export of many rules it appears in each, so no position is guessed.
    """
    if not isinstance(key, str):
        return None
    found = list(re.finditer(re.escape(json.dumps(key)) + r"\s*:", content))
    if len(found) != 2:
        return None
    offset = found[1].start()
    line_start = content.rfind("\n", 0, offset) + 1
    return content.count("\n", 0, offset) + 1, offset - line_start + 1


class _AuthoredRuleLoader(_Yaml12BoolLoader):
    """The content loader, refusing a key given twice in one mapping.

    PyYAML keeps the last of two equal keys without a word; demisto-sdk's
    loader refuses the file. A rule with two xql_query keys would be summoned
    with one of them silently gone, so the input is refused instead, while the
    author is looking at it.
    """

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = self.construct_object(key_node, deep=True)
            try:
                if key in seen:
                    mark = key_node.start_mark
                    raise _DuplicateKey(key, (mark.line + 1, mark.column + 1))
                seen.add(key)
            except TypeError:
                # Unhashable: the base class refuses it with its own message.
                continue
        return super().construct_mapping(node, deep=deep)


def _refuse_duplicate_json_keys(pairs: list) -> dict:
    """object_pairs_hook: the JSON counterpart of _AuthoredRuleLoader."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKey(key)
        result[key] = value
    return result


def _describe(value: Any) -> str:
    """Name what a parsed value is, for a refusal."""
    if value is None:
        return "empty"
    if isinstance(value, bool):
        return f"the boolean {str(value).lower()}"
    if isinstance(value, (int, float)):
        return f"the number {value}"
    if isinstance(value, str):
        return "an empty string" if not value.strip() else "a string"
    if isinstance(value, list):
        return "a list"
    if isinstance(value, dict):
        return "a mapping"
    return f"a {type(value).__name__}"


# What an unclosed opener is called, by the context PyYAML names it in.
_UNCLOSED = {
    "while scanning a quoted scalar": "the quoted value",
    "while parsing a flow sequence": "the [",
    "while parsing a flow mapping": "the {",
}


def _yaml_problem(error: yaml.YAMLError, content: str = "") -> str:
    """One line saying what the YAML parser refused, and where.

    PyYAML's own text for a reader error names a character code, "<unicode
    string>" and an offset; for an unclosed quote or bracket it names the end
    of the input and not where it was opened. Both are said in the author's
    terms instead.
    """
    if isinstance(error, yaml.reader.ReaderError) and isinstance(error.character, int):
        offset = error.position
        line = content.count("\n", 0, offset) + 1
        column = offset - (content.rfind("\n", 0, offset) + 1) + 1
        what = (
            "a control character" if _is_control(chr(error.character))
            else "a character YAML does not allow"
        )
        return f"{what} (0x{error.character:02X}) at line {line}, column {column} - remove it"
    problem = getattr(error, "problem", None)
    mark = getattr(error, "problem_mark", None)
    opened = _UNCLOSED.get(getattr(error, "context", None))
    start = getattr(error, "context_mark", None)
    if (opened and start is not None and problem
            and ("end of stream" in problem or "<stream end>" in problem)):
        return (
            f"{opened} opened at line {start.line + 1}, column {start.column + 1} "
            f"is never closed"
        )
    if problem and mark is not None:
        return f"{problem} at line {mark.line + 1}, column {mark.column + 1}"
    return " ".join(str(error).split())


def _is_control(ch: str) -> bool:
    """A C0 control other than a line break or tab, DEL, or a C1 control.

    Each is written escaped (\\a, \\x7F, \\x9B) on a double-quoted line.
    """
    code = ord(ch)
    return (code < 32 and ch not in "\n\r\t") or 0x7F <= code <= 0x9F


def _yaml_escape(ch: str) -> str:
    """The escape PyYAML writes a control character as, such as \\a."""
    replacement = yaml.emitter.Emitter.ESCAPE_REPLACEMENTS.get(ch)
    if replacement is not None:
        return "\\" + replacement
    return f"\\x{ord(ch):02X}"


def _version_key(version: str, length: int) -> tuple[int, ...]:
    """A dotted version as numbers, padded with zeros: 8.4 compares as 8.4.0."""
    parts = [int(part) for part in version.split(".")]
    return tuple(parts + [0] * (length - len(parts)))


class CorrelationImporter:
    """Import correlation rules from JSON exports, or authored YAML, to YAML files.

    A JSON array is a tenant export (import_from_json); anything else is
    rules authored as YAML (import_from_yaml). Both go through one placement
    (_place_rules): the same cleaning, checks and dump, and the same identity
    lookup against the rules already in the pack, so that summoning a rule
    the pack already holds - a revised authored rule, or a tenant export of
    a rule installed from the pack - updates it rather than installing a
    second copy. xql_query is kept byte for byte on both routes, line
    endings aside (CRLF and CR become LF).

    Only fields that are meaningless outside the exporting tenant are
    removed. Everything else is preserved verbatim, including fields that
    demisto-sdk's strict model does not declare (action, alert_domain,
    alert_type, is_enabled, timezone). The Cortex Platform stores and uses
    those fields, so stripping them would silently discard real behaviour: a
    rule could install disabled, or land in the wrong alert domain.

    demisto/content's CI rejects them (ST110), and a list suppression_fields
    with them. The estate keeps them anyway, because tenant behaviour matters
    more to it than that store requirement (decided 2026-10-22); see
    PLATFORM_CORRELATION_FIELDS in xsiam_validator.
    """

    FIELDS_TO_REMOVE = {
        # Tenant-local identifier, reassigned on install.
        "rule_id",
        # Superseded by crontab/execution_mode/search_window; leaving it in
        # has been observed to fail upload (see the XSIAM validator rule).
        "simple_schedule",
        "lookup_mapping",
    }

    FIELDS_TO_PRESERVE_NULL = {
        "alert_type",
        "user_defined_severity",
        "user_defined_category",
    }

    # Used when a rule name contains no character that survives sanitisation.
    # Without it the stem was empty and the file became ".yml", a dotfile.
    FALLBACK_RULE_STEM = "correlation_rule"

    FIELDS_TO_ADD = {
        "global_rule_id": lambda: str(uuid.uuid4()),
        "fromversion": lambda: HOUSE_FROM_VERSION,
    }

    # A tenant sets `timezone` to wherever its operators are, and the export
    # carries that value out with the rule. It is preserved rather than
    # stripped - see the class docstring; the Platform schedules on it, and
    # deleting it would silently change when a rule fires.
    #
    # But an IANA region/city value states where this estate is, and a pack
    # goes to a public marketplace. A reviewer on a public pull request spotted
    # one before the estate's own release gate did. Import is the last point
    # where the author can still decide, so it is named here rather than
    # deleted here.
    #
    # UTC and the fixed offsets disclose nothing, so they are not flagged.
    TENANT_LOCATION_FIELD = "timezone"
    NON_DISCLOSING_TIMEZONES = {"UTC", "GMT", "Z", "UCT", "Universal", "Zulu"}

    def _check_location_disclosure(self, rule: dict) -> list[str]:
        """Warn when a rule carries a timezone that names a place.

        Returns a list so a future second disclosing field costs one append
        rather than a second call site.
        """
        value = rule.get(self.TENANT_LOCATION_FIELD)
        if not isinstance(value, str):
            return []

        candidate = value.strip()
        if not candidate or candidate in self.NON_DISCLOSING_TIMEZONES:
            return []
        # Fixed offsets ("+10:00", "Etc/GMT-10") name no place.
        if candidate.startswith(("+", "-")) or candidate.startswith("Etc/"):
            return []
        if "/" not in candidate:
            return []

        return [
            f"{self.TENANT_LOCATION_FIELD} is '{candidate}', which names a "
            f"region and says where this tenant is. It is kept because the "
            f"Platform schedules on it, but it ships in the pack - remove or "
            f"replace it before publishing anywhere public"
        ]

    def __init__(self, packs_dir: Path):
        """Initialise the importer.

        Args:
            packs_dir: Path to the Packs directory.
        """
        self.packs_dir = packs_dir

    # Only a leading BOM and whitespace come before the bracket of a JSON array.
    JSON_ARRAY_LEAD = "\ufeff \t\r\n"

    def import_rules(self, content: str, pack_name: str) -> tuple[str, list[dict]]:
        """Import correlation rules from a JSON array export or authored YAML.

        Input that opens with "[" is a JSON array, and goes to
        import_from_json, its parse errors included, so a broken export is
        still named as broken JSON rather than reread as YAML. A flow-style
        YAML list that opens with "[" is therefore read as JSON; block style
        is what authored rules use.
        Anything else is authored YAML (a JSON object is YAML too): one rule
        as a mapping, several as a list, or several documents.

        Args:
            content: The text read from stdin.
            pack_name: Target pack name.

        Returns:
            ("json" or "yaml", the per-rule results).
        """
        if content.lstrip(self.JSON_ARRAY_LEAD).startswith("["):
            return "json", self.import_from_json(content, pack_name)
        return "yaml", self.import_from_yaml(content, pack_name)

    @staticmethod
    def _as_on_disk(path: Path) -> Path:
        """Return `path` with its last part named as the directory holds it.

        On a case-insensitive filesystem - a macOS or Windows folder mounted
        into the container, as `docker run -v "$PWD":/content` does - the
        pack typed as okta opens the folder Okta. validate compares a rule
        file's prefix with the folder's own name, so a file named from the
        name as typed (okta_Admin.yml) is still flagged. The entry of that
        exact name is used when there is one, else the only entry matching
        it case-insensitively; with neither, `path` is returned unchanged.
        """
        wanted = path.name
        try:
            names = [entry.name for entry in path.parent.iterdir()]
        except OSError:
            return path
        if wanted in names:
            return path
        matches = [name for name in names if name.lower() == wanted.lower()]
        if len(matches) == 1:
            return path.parent / matches[0]
        return path

    def _correlation_dir(self, pack_name: str) -> Path:
        """Return the pack's CorrelationRules directory, creating it if needed.

        The pack folder is named as it is on disk (_as_on_disk), whatever
        case `pack_name` was typed in, as a new file's prefix comes from it.
        """
        pack_path = self.packs_dir / pack_name
        if not pack_path.exists():
            raise ValueError(f"Pack not found: {pack_name}")
        pack_path = self._as_on_disk(pack_path)

        correlation_dir = pack_path / "CorrelationRules"
        if correlation_dir.is_symlink():
            raise ValueError(symlink_refusal("CorrelationRules"))
        correlation_dir.mkdir(exist_ok=True)
        return correlation_dir

    def import_from_json(self, json_content: str, pack_name: str) -> list[dict]:
        """Import correlation rules from JSON content.

        Attempts strict JSON parsing first. If the content contains
        unescaped control characters, retries with strict=False and
        flags affected fields per rule.

        Args:
            json_content: JSON string containing an array of correlation rules.
            pack_name: Target pack name.

        Returns:
            List of results with file paths and status.
        """
        # A file saved on Windows starts with a byte-order mark, and `type
        # file | docker run -i` passes it through. json.loads refuses it, so
        # an export that was routed here by its [ was then called invalid.
        json_content = json_content.removeprefix("\ufeff")
        # A key given twice is refused, as the authored route refuses it:
        # json.loads keeps the last value and the first is silently gone.
        try:
            rules = json.loads(json_content, object_pairs_hook=_refuse_duplicate_json_keys)
        except _DuplicateKey as e:
            e.position = _json_key_position(json_content, e.key)
            raise ValueError(e.refusal())
        except json.JSONDecodeError as e:
            if "control character" in str(e).lower() or "invalid control" in str(e).lower():
                try:
                    rules = json.loads(
                        json_content, strict=False,
                        object_pairs_hook=_refuse_duplicate_json_keys,
                    )
                except _DuplicateKey as e2:
                    e2.position = _json_key_position(json_content, e2.key)
                    raise ValueError(e2.refusal())
                except json.JSONDecodeError as e2:
                    raise ValueError(f"Invalid JSON: {e2}")
            else:
                raise ValueError(f"Invalid JSON: {e}")

        if not isinstance(rules, list):
            raise ValueError("JSON must be an array of correlation rules")

        if not rules:
            raise ValueError("JSON array is empty")

        # Refused before anything is written. An item that is not an object
        # used to crash the import with an AttributeError from the handler
        # meant to report it.
        for position, item in enumerate(rules, 1):
            if not isinstance(item, dict):
                what = "null" if item is None else _describe(item)
                raise ValueError(
                    f"Item {position} of the JSON array is {what}, not a "
                    f"correlation rule. {ACCEPTED_CORRELATION_INPUT}"
                )

        # Looked for in every rule, not only after the lenient parse: strict
        # JSON cannot carry a raw control character, but it can carry an
        # escaped one ("\u0007"), which the YAML route already names.
        return self._place_rules(
            rules, pack_name, check_control=True, authored=False, json_syntax=True
        )

    def parse_authored(self, content: str) -> list[dict]:
        """Read authored correlation rules: a mapping, a list, or documents.

        JSON is tried first - a single rule exported as a JSON object, perhaps
        indented with tabs, which YAML does not allow - and YAML after it,
        read with YAML 1.2 booleans as demisto-sdk reads content, so a value
        of yes, no, on or off stays the string it is. A key given twice in
        one mapping is refused, as demisto-sdk refuses it.

        Several documents separated by --- are several rules, so authored
        files can be concatenated; an empty document is skipped. Each
        document is one rule (a mapping) or a list of them.

        Args:
            content: The text read from stdin.

        Returns:
            The rules, in input order.

        Raises:
            ValueError: The input is not one of the accepted shapes, naming
                what it is and what is accepted.
        """
        try:
            documents = [json.loads(
                content.removeprefix("\ufeff"), strict=False,
                object_pairs_hook=_refuse_duplicate_json_keys,
            )]
        except _DuplicateKey as e:
            # Readable JSON: falling back to YAML reported a tab instead.
            e.position = _json_key_position(content, e.key)
            raise ValueError(e.refusal())
        except ValueError:
            try:
                documents = list(yaml.load_all(content, Loader=_AuthoredRuleLoader))
            except _DuplicateKey as e:
                raise ValueError(e.refusal())
            except yaml.YAMLError as e:
                # Input that opens with [ never comes here, so it was never
                # "neither a JSON array nor" YAML.
                raise ValueError(
                    f"The input is not YAML that can be read: "
                    f"{_yaml_problem(e, content)}. {ACCEPTED_CORRELATION_INPUT}"
                )

        documents = [document for document in documents if document is not None]
        rules = []
        for number, document in enumerate(documents, 1):
            where = f"document {number}" if len(documents) > 1 else "the input"
            if isinstance(document, dict):
                rules.append(document)
                continue
            if isinstance(document, list) and document:
                for position, item in enumerate(document, 1):
                    if not isinstance(item, dict):
                        raise ValueError(
                            f"Item {position} of {where} is {_describe(item)}, "
                            f"not a correlation rule. {ACCEPTED_CORRELATION_INPUT}"
                        )
                    rules.append(item)
                continue
            what = "an empty list" if isinstance(document, list) else _describe(document)
            raise ValueError(
                f"{where[0].upper()}{where[1:]} is {what}, not a correlation "
                f"rule. {ACCEPTED_CORRELATION_INPUT}"
            )

        if not rules:
            raise ValueError(
                f"The input holds no correlation rule. {ACCEPTED_CORRELATION_INPUT}"
            )
        return rules

    def import_from_yaml(self, yaml_content: str, pack_name: str) -> list[dict]:
        """Import correlation rules authored as YAML.

        Every rule is placed as an export's are (_place_rules); only the
        parsing differs, and fields an export always carries but an author
        should not (rule_id and the like) are named when they are left out.

        Args:
            yaml_content: One rule as a mapping, several as a list, or several
                YAML documents.
            pack_name: Target pack name.

        Returns:
            List of results with file paths and status.
        """
        rules = self.parse_authored(yaml_content)
        # A single JSON object is authored too; advice quoting a field then
        # quotes it as JSON does.
        json_syntax = yaml_content.lstrip(self.JSON_ARRAY_LEAD).startswith("{")
        return self._place_rules(
            rules, pack_name, check_control=True, authored=True, json_syntax=json_syntax
        )

    def _place_rules(
        self, rules: list[dict], pack_name: str, check_control: bool, authored: bool,
        json_syntax: bool = False,
    ) -> list[dict]:
        """Place rules in the pack, one result per rule, a refusal included.

        Args:
            rules: The rules, each a mapping.
            pack_name: Target pack name.
            check_control: Name the fields holding a control character.
            authored: The rules were authored as YAML, not exported.
            json_syntax: The input was written as JSON.

        Returns:
            List of results with file paths and status.
        """
        correlation_dir = self._correlation_dir(pack_name)
        existing = self._existing_rules(correlation_dir)
        # Every entry already there, not only the rules: a new file never
        # replaces anything. Compared case-insensitively, because on macOS
        # and Windows Foo.yml and foo.yml are one file.
        taken = {entry.name.lower() for entry in correlation_dir.iterdir()}
        # id -> (rule number in the input, the file it took the id from, or
        # None when the rule carried it or was given a new one)
        seen_ids: dict[str, tuple[int, str | None]] = {}
        seen_names: dict[str, int] = {}

        results = []
        for i, rule in enumerate(rules, 1):
            try:
                warnings = self._check_location_disclosure(rule)
                if check_control:
                    warnings.extend(
                        f"{path} holds a control character (written escaped, as "
                        f"{escape}) - remove it unless it is meant"
                        for path, escape in self._check_control_characters(rule)
                    )
                result = self._place_rule(
                    rule, correlation_dir, i, len(rules),
                    existing, taken, seen_ids, seen_names, authored, json_syntax,
                )
                result["warnings"] = warnings + result["warnings"]
                results.append(result)
            except Exception as e:
                name = rule.get("name")
                error = str(e)
                # "[Errno 13] Permission denied: '/content/...'" named neither
                # the cause nor the fix; the caller says that once, after all
                # the rules, from "os_error".
                if isinstance(e, OSError):
                    where = Path(e.filename).name if e.filename else "the file"
                    error = f"cannot write {where}: {e.strerror or e}"
                results.append({
                    "index": i,
                    "total": len(rules),
                    # Its place in the input, not "unknown" for every one.
                    "name": (
                        name if isinstance(name, str) and name.strip()
                        else f"rule {i} of {len(rules)}"
                    ),
                    "success": False,
                    "error": error,
                    "os_error": e if isinstance(e, OSError) else None,
                    "warnings": [],
                    "info": [],
                })

        return results

    def _existing_rules(self, correlation_dir: Path) -> dict[str, dict]:
        """Map each rule file in the directory to the name, id and fromversion it holds.

        A file that cannot be read, or holds no mapping, is listed with
        none of them, so it matches no rule but its file name is still not
        reused.
        """
        existing = {}
        for path in sorted(correlation_dir.glob("*.yml")):
            name = rule_id = fromversion = None
            try:
                data = yaml.load(path.read_text(encoding="utf-8"), Loader=_Yaml12BoolLoader)
            except (OSError, UnicodeDecodeError, yaml.YAMLError):
                data = None
            if isinstance(data, dict):
                if isinstance(data.get("name"), str):
                    name = data["name"]
                if self._is_valid_rule_id(data.get("global_rule_id")):
                    rule_id = data["global_rule_id"]
                fromversion = data.get("fromversion")
            existing[path.name] = {
                "filename": path.name, "name": name, "id": rule_id,
                "fromversion": fromversion,
            }
        return existing

    @staticmethod
    def _is_valid_rule_id(value: Any) -> bool:
        """A content id is a non-empty string; demisto-sdk declares it str."""
        return isinstance(value, str) and bool(value.strip())

    def _place_rule(
        self,
        rule: dict,
        output_dir: Path,
        index: int,
        total: int,
        existing: dict[str, dict],
        taken: set[str],
        seen_ids: dict[str, tuple[int, str | None]],
        seen_names: dict[str, int],
        authored: bool,
        json_syntax: bool = False,
    ) -> dict:
        """Write one rule, resolving its identity against the pack.

        A tenant tells correlation rules apart by global_rule_id. Minting a
        new one for a rule the pack already holds - as the JSON route did for
        an export carrying none - makes the tenant install it twice. A rule
        is summoned again every time it is revised or re-exported, so its
        identity is resolved, never assumed:

        - a rule's global_rule_id, when it carries one, is kept as written,
          and it must be a non-empty string;
        - it updates, in place, the file in the pack that holds that id, so a
          rule that lives in MyPack_Short.yml stays there whatever its name
          sanitises to;
        - a rule without one updates the file holding a rule of the same
          name, and takes that file's id rather than a new one;
        - only a rule matching neither is new: it keeps its id or is given
          one, under a file name made from its name and prefixed with the
          pack's, as validate's xsiam_filename_pack_prefix check wants, and
          never one that an entry of the directory already has.

        Anything ambiguous is refused rather than guessed: an id another file
        of the pack already shares, a name a file holds under a different id
        (one rule under two ids installs twice), and a name or id that repeats
        within the input.

        xql_query and search_query are kept exactly as given, line endings
        aside. PyYAML will not write a line with trailing spaces as a | block,
        so a query that has one, or a tab, is written as a quoted string -
        the same text, less readable, and named in a warning; one without is
        written as a block.

        Args:
            authored: The rule was authored as YAML, so the fields left out
                of it are named; an export always carries rule_id.

        Returns:
            Result dictionary with status, "updated", and "info" and
            "warnings" lists.
        """
        name = rule.get("name")
        if name is None:
            raise ValueError("Rule missing 'name' field")
        if isinstance(name, str) and not name.strip():
            raise ValueError("'name' is blank")
        if not isinstance(name, str):
            raise ValueError(f"'name' must be a string, not {_describe(name)}")

        carried = rule.get("global_rule_id")
        if carried is not None and not self._is_valid_rule_id(carried):
            raise ValueError(
                f"global_rule_id must be a non-empty string, not {_describe(carried)} - "
                f"set it to the rule's id, or remove it to have one assigned"
            )
        if name in seen_names:
            raise ValueError(
                f"rule {seen_names[name]} of this input has the same name - "
                f"one name must not stand for two rules"
            )
        if carried is not None and carried in seen_ids:
            earlier, source = seen_ids[carried]
            how = (
                f"took the same global_rule_id {carried} from {source}, the rule "
                f"of its name"
                if source is not None
                else f"carries the same global_rule_id {carried}"
            )
            raise ValueError(
                f"rule {earlier} of this input {how} - two rules with one id "
                f"replace each other on the tenant"
            )

        info: list[str] = []
        warnings: list[str] = []
        id_source = None
        namesakes = [entry for entry in existing.values() if entry["name"] == name]
        if carried is not None:
            holders = [entry for entry in existing.values() if entry["id"] == carried]
            if len(holders) > 1:
                # Said with the step that resolves it, as the namesakes
                # refusal is: "resolve that duplicate" named none.
                files = [entry["filename"] for entry in holders]
                if len(files) == 2:
                    both, step = "both hold", "give one of them a new global_rule_id or remove it"
                else:
                    both, step = "all hold", "give all but one of them a new global_rule_id or remove them"
                raise ValueError(
                    f"{', '.join(files[:-1])} and {files[-1]} {both} global_rule_id "
                    f"{carried} - {step}, then summon again"
                )
            if holders:
                target = holders[0]
                elsewhere = [entry for entry in namesakes if entry is not target]
                if len(namesakes) > 1:
                    raise ValueError(self._namesakes_refusal(namesakes))
                if elsewhere:
                    other = elsewhere[0]
                    update_holder = (
                        f"to update {target['name']}, name the rule '{target['name']}'"
                        if target["name"] is not None
                        else f"to update {target['filename']}, give this rule a name "
                             f"no other file holds"
                    )
                    update_namesake = (
                        f"to update {name}, set global_rule_id to {other['id']}"
                        if other["id"] is not None
                        else f"to update {name}, remove global_rule_id from this rule"
                    )
                    raise ValueError(
                        f"{target['filename']} holds this rule's global_rule_id "
                        f"but {other['filename']} holds a rule of this name - "
                        f"{update_holder}; {update_namesake}"
                    )
            else:
                # Two files of one name: no id can choose between them, as
                # any id is refused by one of the checks here.
                if len(namesakes) > 1:
                    raise ValueError(self._namesakes_refusal(namesakes))
                differing = [entry for entry in namesakes if entry["id"] is not None]
                if differing:
                    raise ValueError(
                        f"{differing[0]['filename']} already holds a rule of this "
                        f"name with global_rule_id {differing[0]['id']}, and this "
                        f"one carries {carried} - one rule under two ids installs "
                        f"twice on the tenant. Set global_rule_id to "
                        f"{differing[0]['id']} to update that rule, or rename this "
                        f"one if it is a different rule"
                    )
                target = namesakes[0] if namesakes else None
            rule_id = carried
        else:
            if len(namesakes) > 1:
                raise ValueError(self._namesakes_refusal(namesakes))
            target = namesakes[0] if namesakes else None
            if target is not None and target["id"] is not None:
                rule_id = target["id"]
                id_source = target["filename"]
                info.append(
                    f"kept global_rule_id {rule_id} from {target['filename']}, the "
                    f"rule of the same name, so the tenant updates that rule "
                    f"rather than installing a second one"
                )
            else:
                rule_id = self.FIELDS_TO_ADD["global_rule_id"]()
                info.append(f"assigned global_rule_id {rule_id} (the rule carried none)")

        if target is not None:
            filename = target["filename"]
            if target["name"] is not None and target["name"] != name:
                info.append(
                    f"renamed from '{target['name']}' - {filename} keeps its file name"
                )
        else:
            plain = self._generate_filename(name, pack=output_dir.parent.name)
            filename = plain
            suffix = 2
            while filename.lower() in taken:
                filename = f"{plain[:-len('.yml')]}_{suffix}.yml"
                suffix += 1
            if not re.search(r"[A-Za-z0-9]", name):
                # Two non-Latin names do not collide: both fall back to the
                # same stem, so the second was blamed on a collision.
                info.append(
                    f"the name has no letter or digit a file name can use, so "
                    f"the file is {filename}"
                )
            elif filename != plain:
                warnings.append(self._collision_warning(output_dir, existing, plain, filename))
            taken.add(filename.lower())

        file_path = output_dir / filename
        try:
            file_path.resolve().relative_to(output_dir.resolve())
        except ValueError:
            if file_path.is_symlink():
                raise ValueError(symlink_refusal(f"{output_dir.name}/{filename}", "file"))
            raise ValueError(
                f"Generated file path '{file_path}' resolves outside the "
                f"output directory '{output_dir}'; refusing to write"
            )

        prepared = dict(rule)
        # Assigned in place, so a `global_rule_id:` left empty keeps its line.
        prepared["global_rule_id"] = rule_id
        # A tenant export carries no fromversion. Filling in the house floor
        # when it updates a rule the pack holds at a higher one lowered that
        # rule - and, with no serverMinVersion in pack_metadata.json, the
        # pack's minimum version too - so the file's own value is kept.
        kept_fromversion = (
            rule.get("fromversion") is None
            and target is not None
            and target.get("fromversion") is not None
        )
        if kept_fromversion:
            prepared["fromversion"] = target["fromversion"]
        cleaned = self._clean_rule(prepared)

        if kept_fromversion:
            info.append(
                f"kept fromversion {cleaned['fromversion']} from {filename} "
                f"(the rule carried none)"
            )
        elif rule.get("fromversion") is None:
            info.append(f"added fromversion {cleaned['fromversion']} (the rule carried none)")
        else:
            warnings.extend(self._check_fromversion(cleaned["fromversion"], json_syntax))
        warnings.extend(self._unblockable_text(cleaned))
        dropped = [key for key in rule if key not in cleaned]
        if authored and dropped:
            warnings.append(
                f"left out {', '.join(str(key) for key in dropped)}: summon never "
                f"writes rule_id, simple_schedule, lookup_mapping or a null "
                f"value (alert_type aside), nor user_defined_severity or "
                f"user_defined_category unless severity or alert_category is "
                f"'User Defined'"
            )

        file_path.write_text(self._to_yaml(cleaned), encoding="utf-8")

        existing[filename] = {
            "filename": filename, "name": name, "id": rule_id,
            "fromversion": cleaned.get("fromversion"), "written_by": index,
        }
        seen_names[name] = index
        seen_ids[rule_id] = (index, id_source)

        return {
            "index": index,
            "total": total,
            "name": name,
            "filename": filename,
            "path": str(file_path),
            "success": True,
            # Only the rule's own file is ever rewritten: a new file never
            # takes a name already in the directory.
            "updated": target is not None,
            "info": info,
            "warnings": warnings,
        }

    @staticmethod
    def _namesakes_refusal(namesakes: list[dict]) -> str:
        """Refuse a name two or more files hold: only renaming one resolves it.

        "add global_rule_id to say which one this updates" could never work:
        whichever id is given, another check refuses the other file's name.
        """
        files = [entry["filename"] for entry in namesakes]
        if len(files) == 2:
            return (
                f"{files[0]} and {files[1]} both hold a rule of this name - rename "
                f"or remove one of them, then summon again"
            )
        return (
            f"{', '.join(files[:-1])} and {files[-1]} all hold a rule of this name "
            f"- rename or remove all but one of them, then summon again"
        )

    @staticmethod
    def _collision_warning(
        output_dir: Path, existing: dict[str, dict], plain: str, filename: str
    ) -> str:
        """Say what holds the file name a new rule could not take.

        The holder is named as the directory has it - okta_admin.yml, not
        the Okta_Admin.yml the rule's name made - since the names compare
        case-insensitively, and only a file holding a rule is called one.
        """
        holder = next(
            (entry for entry in existing.values()
             if entry["filename"].lower() == plain.lower()),
            None,
        )
        if holder is not None and "written_by" in holder:
            return (
                f"name collides with another rule in this import, so it was "
                f"written as {filename} rather than {plain} - both rules are "
                f"kept, but check the names"
            )
        # A name was read from it, so it is a file holding a rule.
        if holder is not None and holder["name"] is not None:
            return (
                f"{holder['filename']} already holds another rule, so this one "
                f"was written as {filename} - both are kept, but check the names"
            )
        try:
            entry = next(
                (entry.name for entry in output_dir.iterdir()
                 if entry.name.lower() == plain.lower()),
                plain,
            )
        except OSError:
            entry = plain
        return (
            f"an entry named {entry} is already in {output_dir.name}, so this "
            f"rule was written as {filename} - that entry was not replaced, "
            f"but check what it is"
        )

    def _check_fromversion(self, value: Any, json_syntax: bool = False) -> list[str]:
        """Warn when a rule's fromversion is below the house floor.

        Every item spellbook generates declares HOUSE_FROM_VERSION. A rule
        declaring less is kept as it is - it may be meant - but it offers the
        rule to tenants older than that, and demisto-sdk takes a pack's
        serverMinVersion from its lowest item fromversion when
        pack_metadata.json declares none.
        """
        floor = HOUSE_FROM_VERSION
        # An unquoted 8.10 is the number 8.1, in YAML and JSON alike: the
        # author did write dotted numbers, and what is shown is not what they
        # typed, so the fix named is the quotes.
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            quoted = f'"fromversion": "{floor}"' if json_syntax else f"fromversion: '{floor}'"
            return [
                f"fromversion is the number {value}, not a string, so it "
                f"cannot be compared with {floor} and is written as that "
                f"number - quote it, as in {quoted} (unquoted, 8.10 reads as "
                f"the number 8.1)"
            ]
        if not isinstance(value, str) or not _DOTTED_VERSION.fullmatch(value):
            # As the author wrote it: true, not Python's True.
            shown = str(value).lower() if isinstance(value, bool) else repr(value)
            return [
                f"fromversion {shown} is not a version such as {floor}, so "
                f"it cannot be compared with the version spellbook gives the "
                f"items it generates - write it as "
                f"dotted numbers"
            ]
        length = max(value.count("."), floor.count(".")) + 1
        if _version_key(value, length) < _version_key(floor, length):
            return [
                f"fromversion {value} is below {floor}, the version spellbook "
                f"gives the items it generates: it is kept, but it offers "
                f"this rule to tenants older than {floor} - raise it unless "
                f"that is meant"
            ]
        return []

    def _unblockable_text(self, rule: dict) -> list[str]:
        """Name each multi-line field that cannot be written as a | block.

        PyYAML writes a line break inside a string as a | block only when no
        line ends in a space and no tab appears. Otherwise the whole value
        goes on one double-quoted line with \\n escapes - the same text, and
        demisto-sdk reads it, but a query of any length becomes unreviewable.
        The text is kept as given; the author is told which line to fix.
        """
        warnings = []
        for key, value in rule.items():
            if not isinstance(value, str) or "\n" not in value:
                continue
            first_line = self._to_yaml({key: value}).split("\n", 1)[0]
            if re.search(r"\|[0-9+-]*$", first_line):
                continue
            reason, advice = "it holds a character a block cannot", ""
            spaces = "; remove trailing spaces and tabs to keep it readable as a block"
            for number, line in enumerate(value.split("\n"), 1):
                if "\t" in line:
                    reason, advice = f"line {number} holds a tab", spaces
                    break
                if line != line.rstrip(" "):
                    reason, advice = f"line {number} ends in a space", spaces
                    break
                if any(_is_control(ch) for ch in line):
                    # The spaces-and-tabs advice did not fit this cause.
                    reason = f"line {number} holds a control character"
                    advice = f"; remove it to keep {key} readable as a block"
                    break
            warnings.append(
                f"{key} is written as one quoted line, not a | block, because "
                f"{reason} - the text is kept as given{advice}"
            )
        return warnings

    def _check_control_characters(self, value: Any, path: str = "") -> list[tuple[str, str]]:
        """Find the values holding a control character, nested ones included.

        Only top-level strings and C0 controls were looked at, so a BEL in
        alert_fields.agent_hostname, DEL (0x7F) and C1 controls (0x9B) were
        written with no warning.

        Args:
            value: The rule, or a value inside it.
            path: Where `value` is in the rule, as alert_fields.agent_hostname.

        Returns:
            (path, the escape the first control character is written as) for
            each value holding one.
        """
        if isinstance(value, str):
            first = next((ch for ch in value if _is_control(ch)), None)
            return [(path, _yaml_escape(first))] if first is not None else []
        affected = []
        if isinstance(value, dict):
            for key, item in value.items():
                affected += self._check_control_characters(
                    item, f"{path}.{key}" if path else str(key)
                )
        elif isinstance(value, list):
            for position, item in enumerate(value):
                affected += self._check_control_characters(item, f"{path}[{position}]")
        return affected

    def _clean_rule(self, rule: dict) -> dict:
        """Remove platform fields and add required fields.

        Args:
            rule: Original rule dictionary.

        Returns:
            Cleaned rule dictionary.
        """
        cleaned = {}

        for key, value in rule.items():
            if key in self.FIELDS_TO_REMOVE:
                continue
            if value is None and key not in self.FIELDS_TO_PRESERVE_NULL:
                continue
            cleaned[key] = self._normalise_line_endings(value)

        if cleaned.get("severity") != "User Defined":
            cleaned.pop("user_defined_severity", None)
        if cleaned.get("alert_category") != "User Defined":
            cleaned.pop("user_defined_category", None)

        # suppression_fields is left in whatever form the export used. The
        # platform stores it as an array; the SDK's strict model declares a
        # string, and the store's CI enforces that, but the estate keeps the
        # platform's form (see the class docstring).

        for field_name, generator in self.FIELDS_TO_ADD.items():
            if field_name not in cleaned:
                cleaned[field_name] = generator()

        return cleaned

    def _normalise_line_endings(self, value: Any) -> Any:
        """Normalise line endings in string values, and change nothing else.

        CRLF and a lone CR become LF in every string, in dicts and lists too.

        An export's xql_query and search_query were also tidied here - blank
        lines collapsed, trailing spaces and the ends stripped. That removed
        the blank line inside the // PROVENANCE block of four estate rules,
        and a query is the author's text wherever it comes from, so it is now
        kept byte for byte on both routes.

        Args:
            value: Any value from a parsed rule.

        Returns:
            Value with normalised line endings.
        """
        if isinstance(value, str):
            return value.replace("\r\n", "\n").replace("\r", "\n")
        if isinstance(value, dict):
            return {k: self._normalise_line_endings(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._normalise_line_endings(item) for item in value]
        return value

    def _generate_filename(self, name: str, pack: str | None = None) -> str:
        """Generate a valid filename from the rule name.

        Stripping everything outside [A-Za-z0-9_] makes the mapping lossy:
        "Portkey: Key Removed" and "Portkey Key Removed" both reduce to
        Portkey_Key_Removed.yml. The caller allocates a free name from this
        one, so neither replaces the other.

        A name with no ASCII alphanumerics at all - any wholly non-Latin name -
        reduced to the empty string and produced ".yml", a hidden dotfile that
        no later stage sees.

        With `pack`, the name starts with "<pack>_", which validate's
        xsiam_filename_pack_prefix check (and the official store) wants of a
        correlation rule file, unless the rule's name already gives it that.

        Args:
            name: Rule name.
            pack: The pack folder's name.

        Returns:
            Valid filename with .yml extension.
        """
        stem = name.replace(" - ", "___")
        stem = stem.replace(" ", "_")
        # A hyphen becomes an underscore too: the pack prefix and the spaces
        # already put underscores in the name, and validate warns about a
        # file name that mixes the two (filename_mixed_separators).
        stem = stem.replace("-", "_")
        stem = re.sub(r"[^a-zA-Z0-9_]", "", stem)
        # Never a dotfile, never empty.
        stem = stem.lstrip("._")
        if not stem:
            stem = self.FALLBACK_RULE_STEM
        if pack and not stem.startswith(f"{pack}_"):
            stem = f"{pack}_{stem}"
        return f"{stem}.yml"

    def _to_yaml(self, data: dict) -> str:
        """Convert dictionary to YAML string.

        A string holding a line break is written as a | block. Every other
        string stays on its key's line however long it is: PyYAML folds at 80
        columns by default, which rewrote every long description and alert
        text an author had kept on one line.

        Args:
            data: Dictionary to convert.

        Returns:
            YAML string.
        """

        class MultilineDumper(yaml.SafeDumper):
            pass

        def str_representer(dumper, data):
            if "\n" in data:
                return dumper.represent_scalar(
                    "tag:yaml.org,2002:str", data, style="|"
                )
            return dumper.represent_scalar("tag:yaml.org,2002:str", data)

        MultilineDumper.add_representer(str, str_representer)

        return yaml.dump(
            data,
            Dumper=MultilineDumper,
            default_flow_style=False,
            allow_unicode=True,
            sort_keys=False,
            width=float("inf"),
        )

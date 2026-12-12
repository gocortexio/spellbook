# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: GoCortexIO
"""
Prompt Script Importer

Turns prompt text into a prompt-backed (LLM) Script - `isllm: true` - the
way parsing_importer turns XIF into a parsing rule package. The prompt is
copied, never authored: its wording, and the scoring it carries, belong to
whoever wrote it.

Nothing else in spellbook writes this shape, and the generic YAML route gets
the one hard part wrong. A prompt is long, multi-paragraph text, and it has to
stay a readable literal block (`userprompt: |`) that an author can edit.
PyYAML's emitter abandons literal style for the whole value as soon as one line
ends in a space or holds a tab, and writes a double-quoted scalar folded over
many lines with `\\n` escapes instead: still the same text, but no longer a
file anyone can edit. Indenting a 14,000-character block by hand, line by
line, is the other way to get it subtly wrong.

So the block is written by hand, with an explicit indentation indicator, and
the result is parsed back before anything is written: a prompt that would not
read back exactly as given is refused rather than stored altered.

demisto-sdk then changes two things of its own on the way to the tenant, which
no file can prevent: its reader quotes a bare `=` after `simple:`, and its
upload turns "Cortex XSOAR" into "Cortex". The file still holds the prompt as
given, so that is a [WARN] naming the first line it changes, not a refusal.
"""

import json
import re
from pathlib import Path

import yaml
from yaml.reader import Reader

from . import PROMPT_FROM_VERSION
from .rule_importer import RuleImporterBase, symlink_refusal
from .xsiam_validator import FROMVERSION_PATTERN


# demisto-sdk's ModelTier enum (content_graph/strict_objects/script.py): the
# tiers a prompt can request in promptConfig.modelTier. ST110 rejects any other
# value. test_sdk_contract keeps this equal to the pinned SDK's enum.
MODEL_TIERS = ("Flash", "Thinking", "Pro")

# The name becomes the folder, the file stem, commonfields.id and name at once,
# so it has to be safe as all four. BA101 requires id and name to match.
#
# This pattern and the two after it are used with fullmatch(), never match()
# with `$`: `$` also matches before a final newline, which let a value such as
# "TriagePrompt\n" from a wrapper's argv through, and into a folder name.
SCRIPT_NAME_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_]*")

# demisto-sdk's SC100 reads a trailing v<number> as a version and wants it as
# V<number>: `TriagePromptv2` fails it, `TriagePromptV2` does not. Its
# VERSION_NAME_REGEX with `\Z` for `$`, so nothing can follow the number;
# test_sdk_contract keeps it equal to the SDK's otherwise.
SC100_VERSION_SUFFIX = re.compile(r"V([0-9]+)\Z", re.IGNORECASE)

# The prompt refers to its input as ${<name>}, so the name has to read as one
# token there.
INPUT_NAME_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")

VERSION_PATTERN = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")

# The version demisto-sdk gives for the promptConfig format, in the message its
# strict Script model raises when an LLM script has neither promptConfig nor the
# legacy `model` key. It is nowhere enforced as a floor, and no tenant has been
# checked at it; PROMPT_FROM_VERSION is the version that has.
PROMPT_CONFIG_MIN_VERSION = "8.13.0"

# The one input is the issue the prompt triages, and it is required by default:
# a triage prompt run without its issue has nothing to score.
DEFAULT_INPUT_NAME = "issue"
DEFAULT_INPUT_DESCRIPTION = "The whole issue under triage. Map it to the issue."
DEFAULT_INPUT_REQUIRED = True
DEFAULT_OUTPUT_DESCRIPTION = "The prompt's reply."
DEFAULT_OUTPUT_LEAF = "Result"

# A prompt script runs on the platform marketplace only. Written on the item
# rather than inherited, because the pack `create` scaffolds declares xsoar and
# marketplacev2 as well.
PROMPT_MARKETPLACES = ["platform"]

# The block scalar header. The explicit indentation indicator (2) is what lets a
# prompt start with indented text: without it YAML takes the indentation from
# the first non-empty line, so a prompt whose first line - or first line after
# a blank one - is indented either fails to parse or loses that indentation.
# `-` strips the final line break, which is why trailing newlines are dropped.
USERPROMPT_BLOCK_HEADER = "|2-"
USERPROMPT_BLOCK_INDENT = "  "

# Code points YAML reads as a line break. Inside a block scalar one splits the
# line it sits on, so the text after it is read as a new, unindented line: the
# block ends early or does not parse, in PyYAML and in the ruamel parser
# demisto-sdk uses alike. A literal block cannot carry them.
YAML_LINE_BREAKS = {
    "\x85": "U+0085 NEXT LINE",
    "\u2028": "U+2028 LINE SEPARATOR",
    "\u2029": "U+2029 PARAGRAPH SEPARATOR",
}

# demisto-sdk's VALID_SENTENCE_SUFFIX: how DS108, which validate selects, decides
# a comment or description ends a sentence. A description ending in a URL also
# passes it. test_sdk_contract keeps this equal to the pinned SDK's list.
DESCRIPTION_ENDINGS = (".", "!", "?", ".)", ".'", '."', "\n}", "\n]")
DESCRIPTION_ENDS_WITH_URL = re.compile(r"https?://\S+$")

# Pack paths whose files are not content items, so their fromversion is not
# compared with the prompt's.
NON_ITEM_DIRECTORIES = {
    "ReleaseNotes", "TestPlaybooks", "test_data", "doc_files", "doc_imgs",
}

# A file of one of these kinds in Scripts/<name>/ makes it a code script's
# package, which a prompt must not replace.
CODE_SUFFIXES = (".py", ".js", ".ps1")

# What an option value holds in place of a byte that is not UTF-8 when it came
# through `docker run`: Docker decodes the command line as UTF-8 before the
# container starts, so the byte never reaches spellbook to be refused as such,
# and the value would be written with U+FFFD in it. An option value is typed,
# not copied from a file, so it has no other likely source.
DOCKER_REPLACEMENT_CHARACTER = "\ufffd"

# How a prompt script declares itself. Anchored at the start of a line, where
# no line of a prompt can sit: every line of the block is indented.
ISLLM_DECLARATION = re.compile(
    r"^isllm:[ \t]*(?:true|True|TRUE)[ \t]*(?:#.*)?$", re.MULTILINE
)

# demisto-sdk changes two things between this file and the tenant, and a prompt
# is text either can reach. Both are copied from the pinned SDK, and
# test_sdk_contract keeps them equal to it.
#
# get_file (commands/common/tools.py), the reader behind every item it uploads,
# runs this over a YAML file's raw text before parsing it: a bare `=` after
# `simple:` gets quotes round it. In the prompt's literal block the quotes
# become part of the prompt.
SDK_SIMPLE_EQUALS = re.compile(r"(simple: \s*\n*)(=)(\s*\n)")
SDK_SIMPLE_EQUALS_REPLACEMENT = r'\1"\2"\3'

# replace_marketplace_references (content_graph/common.py), which prepares an
# item for upload to platform or marketplacev2: "Cortex XSOAR", and a word
# holding a digit after it, become "Cortex" - unless "https" follows within 20
# characters on the line, or the next word holds a "/".
SDK_XSOAR_REFERENCE = re.compile(
    r"\bCortex XSOAR\b(?![\S]*\/)(?:\s+[\w.]*\d[\w.]*)?(?!(?:.{0,20})https)"
)
SDK_XSOAR_REFERENCE_REPLACEMENT = "Cortex"

# How much of a long line a warning shows either side of a change.
EXCERPT_CONTEXT = 30


class PromptScriptImporter(RuleImporterBase):
    """Creates prompt-backed Scripts from prompt text.

    Shares the rule importers' base for its path handling only: writing into
    a pack without letting a crafted name escape it.
    """

    def import_prompt(
        self,
        prompt_text: str,
        pack_name: str,
        name: str,
        pretty_name: str | None = None,
        comment: str | None = None,
        model_tier: str | None = None,
        max_output_tokens: int | None = None,
        web_search: bool = False,
        input_name: str = DEFAULT_INPUT_NAME,
        input_description: str = DEFAULT_INPUT_DESCRIPTION,
        input_required: bool = DEFAULT_INPUT_REQUIRED,
        output_path: str | None = None,
        output_description: str = DEFAULT_OUTPUT_DESCRIPTION,
        from_version: str = PROMPT_FROM_VERSION,
    ) -> dict:
        """Write Scripts/<name>/<name>.yml holding the prompt.

        Args:
            prompt_text: The prompt, exactly as it should reach the model.
            pack_name: Target pack name.
            name: Script name: the folder, the file stem, commonfields.id and
                name.
            pretty_name: Display name (`prettyname`), or None to leave it out.
            comment: The script's description (`comment`), or None to leave
                it out.
            model_tier: promptConfig.modelTier, or None to leave it to the
                platform's default.
            max_output_tokens: promptConfig.maxOutputTokens, or None to leave
                it out.
            web_search: promptConfig.webSearch. Always written, so promptConfig
                is never empty.
            input_name: Name of the one input (argument).
            input_description: Its description.
            input_required: Whether the input is required (by default it
                is).
            output_path: Context path of the one output, or None for
                <name>.Result.
            output_description: Its description.
            from_version: fromversion the script declares.

        Returns:
            Result dictionary describing the file that was written.

        Raises:
            ValueError: If an option is unusable, the prompt cannot be stored
                exactly as given, the target pack is missing or unsafe to
                write to, or the name would replace a code script or one
                whose name differs from it only in case, or is already
                another script's id.
        """
        prompt = self.normalise_prompt(prompt_text)
        if not prompt.strip():
            raise ValueError("No prompt text provided")
        self.check_characters(prompt, "the prompt", line_numbers=True)

        self._validate_name(name)
        if not INPUT_NAME_PATTERN.fullmatch(input_name or ""):
            raise ValueError(
                f"Input name {input_name!r} must start with a letter or underscore "
                "and hold only letters, digits, underscores and hyphens"
            )
        if model_tier is not None and model_tier not in MODEL_TIERS:
            raise ValueError(
                f"Model tier {model_tier!r} is not one of {', '.join(MODEL_TIERS)}"
            )
        if max_output_tokens is not None and max_output_tokens < 1:
            raise ValueError("Max output tokens must be a positive number")
        if not VERSION_PATTERN.fullmatch(from_version or ""):
            raise ValueError(
                f"fromversion {from_version!r} must be a version of the form X.Y.Z, "
                f"for example {PROMPT_FROM_VERSION}"
            )

        output_path = output_path if output_path is not None else (
            f"{name}.{DEFAULT_OUTPUT_LEAF}"
        )
        if not output_path:
            raise ValueError(
                "Output path is empty; give a context path with no spaces, "
                f"for example {name}.{DEFAULT_OUTPUT_LEAF}"
            )
        if not output_path.strip() or re.search(r"\s", output_path):
            raise ValueError(
                f"Output path {output_path!r} must be a context path with no spaces, "
                f"for example {name}.{DEFAULT_OUTPUT_LEAF}"
            )

        texts = {
            "--pretty-name": pretty_name,
            "--comment": comment,
            "--input-description": input_description,
            "--output-description": output_description,
        }
        for label, value in texts.items():
            if value is not None:
                self.check_characters(value, label)
        for label, value in {**texts, "--output-path": output_path}.items():
            if value is not None and DOCKER_REPLACEMENT_CHARACTER in value:
                raise ValueError(
                    f"{label} holds U+FFFD, the character Docker puts in place "
                    "of a byte that is not UTF-8. Give it as UTF-8."
                )

        pack_path = self.packs_dir / pack_name
        if not pack_path.exists():
            raise ValueError(f"Pack not found: {pack_name}")

        scripts_dir = pack_path / "Scripts"
        if scripts_dir.is_symlink():
            raise ValueError(symlink_refusal("Scripts"))

        package_dir = scripts_dir / name
        if package_dir.is_symlink():
            raise ValueError(symlink_refusal(f"Scripts/{name}"))
        self._assert_within(package_dir, pack_path)
        self._refuse_what_a_prompt_must_not_replace(scripts_dir, name)
        self._refuse_a_taken_id(scripts_dir, name)

        document = self.build_document(
            prompt=prompt,
            name=name,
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
        content = self.emit_yaml(document)
        self.verify_round_trip(content, document)
        read, uploaded = self.sdk_prompt(content)

        filename = f"{name}.yml"
        # Read before writing: the file being replaced is not another item.
        highest = self.highest_other_fromversion(pack_path, package_dir / filename)
        was_required = self.replaced_input_required(package_dir / filename, input_name)

        package_dir.mkdir(parents=True, exist_ok=True)
        file_result = self._write(package_dir, filename, content, pack_path)

        warnings = []
        if was_required is not None and was_required != input_required:
            # The default became "required", so a re-run over a script written
            # before it changes the input unasked; say so, and how to keep it.
            if input_required:
                warnings.append(
                    f"the input {input_name} was optional in the script this "
                    "replaced and is now required; pass --input-optional to keep "
                    "it optional (demisto-sdk's BC111 calls a newly required "
                    "argument a backward compatibility break)"
                )
            else:
                warnings.append(
                    f"the input {input_name} was required in the script this "
                    "replaced and is now optional; pass --input-required to keep "
                    "it required"
                )
        if uploaded is not None and uploaded != prompt:
            warnings.append(_sdk_change_note(prompt, read, uploaded))
        if highest and _version_key(from_version) > _version_key(highest[0]):
            warnings.append(
                f"fromversion {from_version} is higher than any other item in "
                f"{pack_name} declares (the highest is {highest[0]}, in "
                f"{highest[1]}): a tenant older than {from_version} will not get "
                "this prompt, and the rest of the pack is unaffected"
            )
        if _version_key(from_version) < _version_key(PROMPT_CONFIG_MIN_VERSION):
            warnings.append(
                f"fromversion {from_version} is below {PROMPT_CONFIG_MIN_VERSION}, "
                "the version demisto-sdk gives for the promptConfig format this "
                f"script is written in; {PROMPT_FROM_VERSION} is the version a "
                "prompt script has been validated and uploaded at"
            )
        for label, value in texts.items():
            if label == "--pretty-name" or value is None:
                continue
            if not _ends_sentence(value):
                warnings.append(
                    f"{label} does not end with a full stop; demisto-sdk's DS108, "
                    "which validate runs, will fail it"
                )
        others = sorted(
            entry.name for entry in package_dir.iterdir()
            if entry.name != filename and not entry.name.startswith(".")
        )
        if others:
            note = (
                f"Scripts/{name}/ also holds {', '.join(others)}; a prompt "
                "script is its YAML alone"
            )
            if "README.md" in others:
                note += " - demisto-sdk's RM103 fails a prompt script with a README"
            warnings.append(note)

        return {
            "name": name,
            "package_dir": str(package_dir),
            "files": [file_result],
            "characters": len(prompt),
            "lines": prompt.count("\n") + 1,
            "from_version": from_version,
            "warnings": warnings,
        }

    def normalise_prompt(self, prompt_text: str) -> str:
        """Return the prompt as it will be stored.

        Three changes only, none to the wording: a leading byte-order mark is
        dropped (it marks the file's encoding, it is not text); CRLF and CR
        become LF, as console paste often carries Windows line endings; and
        trailing line breaks are dropped, which the block's `-` chomping
        would do anyway. Everything else - leading blank lines, indentation,
        trailing spaces, tabs - is kept.
        """
        prompt = prompt_text[1:] if prompt_text.startswith("\ufeff") else prompt_text
        return self._normalise_line_endings(prompt).rstrip("\n")

    def check_characters(self, text: str, label: str, line_numbers: bool = False) -> None:
        """Refuse a character YAML cannot store as given.

        Three kinds: a byte that is not UTF-8 (which the image's locale
        decodes to a lone surrogate, U+DC80 to U+DCFF, in argv), the code
        points YAML reads as a line break, and the characters a YAML stream
        may not contain at all (control characters such as a terminal escape,
        which text copied from a console can carry). Named with the line they
        sit on, so the author can find them; the round trip would refuse them
        too, but only as a parse error.
        """
        for number, line in enumerate(text.split("\n"), start=1):
            where = f"Line {number} of {label}" if line_numbers else label
            for char in line:
                # A byte that is not UTF-8, decoded with surrogateescape as the
                # image's locale decodes argv and stdin: not a control character.
                if "\udc80" <= char <= "\udcff":
                    raise ValueError(
                        f"{where} is not UTF-8 text: it holds the byte "
                        f"0x{ord(char) - 0xDC00:02X}, which UTF-8 does not allow "
                        "there. Give it as UTF-8."
                    )
                if char in YAML_LINE_BREAKS:
                    raise ValueError(
                        f"{where} contains {YAML_LINE_BREAKS[char]}, which YAML "
                        "reads as a line break, so the text cannot be stored as "
                        "written. Replace it with a newline or remove it."
                    )
            match = Reader.NON_PRINTABLE.search(line)
            if match:
                raise ValueError(
                    f"{where} contains U+{ord(match.group()):04X}, a control "
                    "character YAML cannot hold. Remove it; a terminal colour "
                    "code copied with the text is the usual source."
                )

    def build_document(
        self,
        prompt: str,
        name: str,
        pretty_name: str | None,
        comment: str | None,
        model_tier: str | None,
        max_output_tokens: int | None,
        web_search: bool,
        input_name: str,
        input_description: str,
        input_required: bool,
        output_path: str,
        output_description: str,
        from_version: str,
    ) -> dict:
        """Return the script as data, in the order it is written.

        The shape that was validated and uploaded to a tenant: the prompt
        settings live in promptConfig, never in the legacy top-level `model`
        or `systemprompt` keys, and there is no `script`, `subtype` or
        `dockerimage` - a prompt runs no code. One input and exactly one
        output.
        """
        document: dict = {
            "commonfields": {"id": name, "version": -1},
            "name": name,
        }
        if pretty_name is not None:
            document["prettyname"] = pretty_name
        if comment is not None:
            document["comment"] = comment
        document["type"] = "python"
        document["isllm"] = True
        document["userprompt"] = prompt

        prompt_config: dict = {}
        if model_tier is not None:
            prompt_config["modelTier"] = model_tier
        if max_output_tokens is not None:
            prompt_config["maxOutputTokens"] = max_output_tokens
        prompt_config["webSearch"] = web_search
        document["promptConfig"] = prompt_config

        document["args"] = [{
            "name": input_name,
            "description": input_description,
            "required": input_required,
        }]
        document["outputs"] = [{
            "contextPath": output_path,
            "description": output_description,
            "type": "String",
        }]
        document["fromversion"] = from_version
        document["marketplaces"] = list(PROMPT_MARKETPLACES)
        return document

    def emit_yaml(self, document: dict) -> str:
        """Write the document by hand.

        The prompt goes in a literal block, indented two spaces per line, with
        empty lines left empty. Every other value is a single-line scalar
        quoted by PyYAML, so a name such as `yes` stays a string.
        """
        lines = []
        for key, value in document.items():
            if key == "userprompt":
                lines.append(f"{key}: {USERPROMPT_BLOCK_HEADER}")
                lines.extend(
                    USERPROMPT_BLOCK_INDENT + line if line else ""
                    for line in value.split("\n")
                )
            elif isinstance(value, dict):
                lines.append(f"{key}:")
                lines.extend(
                    f"  {inner}: {_scalar(item)}" for inner, item in value.items()
                )
            elif isinstance(value, list):
                lines.append(f"{key}:")
                for item in value:
                    if isinstance(item, dict):
                        for index, (inner, inner_value) in enumerate(item.items()):
                            prefix = "- " if index == 0 else "  "
                            lines.append(f"{prefix}{inner}: {_scalar(inner_value)}")
                    else:
                        lines.append(f"- {_scalar(item)}")
            else:
                lines.append(f"{key}: {_scalar(value)}")
        return "\n".join(lines) + "\n"

    def verify_round_trip(self, content: str, document: dict) -> None:
        """Refuse to write a file that does not read back as the document.

        The whole document is compared, not only the prompt, so a value that
        changes type on the way back (a name of `yes` read as true) is caught
        as well as a prompt that changes text.
        """
        try:
            loaded = yaml.safe_load(content)
        except yaml.YAMLError as error:
            raise ValueError(
                "The prompt cannot be stored as written: the YAML it produces "
                f"does not parse ({_first_line(error)}). Nothing was written."
            ) from None

        if not isinstance(loaded, dict):
            raise ValueError(
                "The prompt cannot be stored as written: the YAML it produces "
                "does not read back as a script. Nothing was written."
            )

        if loaded.get("userprompt") != document["userprompt"]:
            where = _first_difference(document["userprompt"], loaded.get("userprompt"))
            raise ValueError(
                "The prompt cannot be stored as written: it reads back "
                f"differently from {where}. Nothing was written."
            )

        if loaded != document:
            changed = sorted(
                key for key in set(document) | set(loaded)
                if document.get(key) != loaded.get(key)
            )
            raise ValueError(
                "The script cannot be stored as written: "
                f"{', '.join(changed)} would read back changed. Nothing was written."
            )

    def highest_other_fromversion(
        self, pack_path: Path, exclude: Path
    ) -> tuple[str, str] | None:
        """Return the highest fromversion another item in the pack declares.

        As (version, path relative to the pack), or None when no other item
        declares one. Read from the text with the same pattern the modelling
        rule check uses, so a file midway through an edit still counts.
        """
        highest: tuple[str, str] | None = None
        for path in sorted(pack_path.rglob("*")):
            relative = path.relative_to(pack_path)
            if path == exclude or not path.is_file():
                continue
            if any(part.startswith(".") or part in NON_ITEM_DIRECTORIES
                   for part in relative.parts):
                continue
            version = _declared_fromversion(path)
            if version is None:
                continue
            if highest is None or _version_key(version) > _version_key(highest[0]):
                highest = (version, relative.as_posix())
        return highest

    @staticmethod
    def replaced_input_required(path: Path, input_name: str) -> bool | None:
        """Whether the script about to be replaced marks this input required.

        None when there is no such file, it cannot be read as a script, or it
        has no input of this name: then there is nothing to compare with.
        """
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("args"), list):
            return None
        for arg in data["args"]:
            if isinstance(arg, dict) and arg.get("name") == input_name:
                return arg.get("required") is True
        return None

    def sdk_prompt(self, content: str) -> tuple[str | None, str | None]:
        """Return the prompt as demisto-sdk reads it, and as it uploads it.

        The first is what its file reader makes of this file once its
        `simple: =` pass has run over the text; the second is that after its
        upload's Cortex XSOAR rewrite, which a script's upload applies twice. Both None if the text no longer reads
        as a script after the first pass, which only adds quotes inside the
        block and has not been seen to.
        """
        text = SDK_SIMPLE_EQUALS.sub(SDK_SIMPLE_EQUALS_REPLACEMENT, content)
        try:
            loaded = yaml.safe_load(text)
        except yaml.YAMLError:
            return None, None
        if not isinstance(loaded, dict) or not isinstance(loaded.get("userprompt"), str):
            return None, None
        read = loaded["userprompt"]
        # A script's upload runs the rewrite twice, once in
        # ContentItem.prepare_for_upload and again in
        # IntegrationScript.prepare_for_upload, and the first pass can leave
        # a match for the second.
        uploaded = read
        for _ in range(2):
            uploaded = SDK_XSOAR_REFERENCE.sub(SDK_XSOAR_REFERENCE_REPLACEMENT, uploaded)
        return read, uploaded

    def _refuse_what_a_prompt_must_not_replace(self, scripts_dir: Path, name: str) -> None:
        """Refuse a name whose write would replace more than a prompt.

        Re-running over a prompt script replaces it, as documented. Two other
        cases would corrupt or destroy something instead, so they are refused
        before anything is written:

        - A folder, or a YAML in it, whose name differs from `name` only in
          case. On the case-insensitive mounts Docker Desktop gives macOS and
          Windows the two are one path: the file was rewritten in place with
          the new id while its folder and file kept the old spelling, and the
          one file was then reported as a stray beside itself. Refused on every
          platform, so a pack never holds two that collide there.
        - A code script: a YAML that does not declare `isllm: true`, or a
          folder holding code. Its args, outputs and docker image would give
          way to the prompt's, and its code would be left beside a prompt.
        """
        if not scripts_dir.is_dir():
            return
        for entry in scripts_dir.iterdir():
            if entry.name != name and entry.name.lower() == name.lower():
                raise ValueError(
                    f"Scripts/{entry.name} already exists, and the name {name!r} "
                    "differs from it only in case: on macOS and Windows they are "
                    "one folder, so its script would take the new id while the "
                    f"folder and file keep the old name. Use --name {entry.name} "
                    "for it, or choose a name of its own."
                )

        package_dir = scripts_dir / name
        if not package_dir.exists():
            return
        if not package_dir.is_dir():
            raise ValueError(
                f"Scripts/{name} is a file, not a folder; remove it or choose "
                "another --name."
            )
        filename = f"{name}.yml"
        entries = sorted(package_dir.iterdir())
        for entry in entries:
            if entry.name != filename and entry.name.lower() == filename.lower():
                raise ValueError(
                    f"Scripts/{name}/ holds {entry.name}, which differs from "
                    f"{filename} only in case: on macOS and Windows they are one "
                    "file, and its name would no longer match the id. Rename it "
                    f"to {filename} or remove it first."
                )
        code = [
            entry.name for entry in entries
            if entry.is_file() and entry.suffix.lower() in CODE_SUFFIXES
        ]
        if code:
            raise ValueError(
                f"Scripts/{name}/ holds a code script ({', '.join(code)}); a "
                "prompt would replace its YAML and leave its code beside it. "
                f"Choose another --name, or remove Scripts/{name}/ first."
            )
        existing = package_dir / filename
        if existing.is_file() and not _declares_isllm(existing):
            raise ValueError(
                f"Scripts/{name}/{filename} is not a prompt script: it does not "
                "declare isllm: true, and summon prompt replaces only a prompt "
                f"script. Choose another --name, or remove Scripts/{name}/ first."
            )

    def _refuse_a_taken_id(self, scripts_dir: Path, name: str) -> None:
        """Refuse a name another script in Scripts/ already has as its id.

        The name becomes the new script's id, and the script it would replace,
        Scripts/<name>/<name>.yml, is the only one allowed to hold it already.
        Checking the folder alone missed a flat unified script
        (Scripts/script-<name>.yml) and any script whose folder is named
        differently: the prompt was written beside it with the same id.
        """
        if not scripts_dir.is_dir():
            return
        own = scripts_dir / name / f"{name}.yml"
        candidates = sorted(scripts_dir.glob("*.yml")) + sorted(scripts_dir.glob("*/*.yml"))
        for path in candidates:
            if path == own or not path.is_file():
                continue
            if _declared_script_id(path) != name:
                continue
            kind = "a prompt script" if _declares_isllm(path) else "a code script"
            relative = path.relative_to(scripts_dir).as_posix()
            raise ValueError(
                f"Scripts/{relative} is {kind} whose id is already {name!r}, and "
                "two scripts in a pack cannot share an id. Choose another "
                "--name, or remove that script first."
            )

    def _validate_name(self, name: str) -> None:
        """Reject a script name that is unsafe as a path or fails the SDK."""
        if not name or not SCRIPT_NAME_PATTERN.fullmatch(name):
            raise ValueError(
                f"Script name {name!r} must start with a letter and hold only "
                "letters, digits and underscores: it becomes the folder, the "
                "file name, the id and the name"
            )
        match = SC100_VERSION_SUFFIX.search(name)
        if match and not name.endswith(f"V{match.group(1)}"):
            fixed = name[: match.start()] + f"V{match.group(1)}"
            raise ValueError(
                f"Script name {name!r} ends in a lowercase version; demisto-sdk's "
                f"SC100 wants it as {fixed!r}"
            )


def _scalar(value) -> str:
    """Return a YAML scalar for one value, always on one line.

    PyYAML chooses plain or quoted style. A value holding a line break is
    forced to double quotes, where the break is an escape rather than a
    second line.
    """
    style = '"' if isinstance(value, str) and ("\n" in value or "\r" in value) else None
    text = yaml.safe_dump(
        value, default_style=style, allow_unicode=True, width=float("inf")
    )
    # A plain scalar dumped on its own is followed by a document end marker.
    if text.endswith("\n...\n"):
        text = text[: -len("\n...\n")]
    return text.rstrip("\n")


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _declared_fromversion(path: Path) -> str | None:
    """Return the X.Y.Z fromversion a content file declares, if any."""
    if path.suffix in (".yml", ".yaml"):
        try:
            match = FROMVERSION_PATTERN.search(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            return None
        version = match.group(1) if match else None
    elif path.suffix == ".json" and path.name != "pack_metadata.json":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        version = data.get("fromVersion") or data.get("fromversion")
    else:
        return None
    if isinstance(version, str) and VERSION_PATTERN.fullmatch(version):
        return version
    return None


def _declared_script_id(path: Path) -> str | None:
    """Return the commonfields.id a script YAML declares, or None.

    None for a file that cannot be read or parsed as a script: one midway
    through an edit cannot be compared, and is left to validate.
    """
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("commonfields"), dict):
        return None
    script_id = data["commonfields"].get("id")
    return str(script_id) if script_id is not None else None


def _declares_isllm(path: Path) -> bool:
    """Whether a script YAML declares `isllm: true`, read from its text.

    Read from the text rather than parsed, so a prompt script midway through
    an edit can still be summoned over. An unreadable file does not count.
    """
    try:
        return bool(ISLLM_DECLARATION.search(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError):
        return False


def _sdk_change_note(prompt: str, read: str, uploaded: str) -> str:
    """Name what demisto-sdk will change in the prompt, and its first line."""
    causes = []
    if read != prompt:
        causes.append(
            "its file reader puts quotes round a bare '=' after 'simple:'"
        )
    if uploaded != read:
        causes.append(
            "its upload turns 'Cortex XSOAR', and a version after it, into "
            "'Cortex'"
        )
    number, given, sent = _first_changed_line(prompt, uploaded)
    given, sent = _excerpts(given, sent)
    return (
        "demisto-sdk will not upload the prompt as written: "
        f"{' and '.join(causes)}. The first line it changes is line {number}, "
        f"{given!r}, which it will upload as {sent!r}. The file holds the prompt "
        "as given; reword the line if the change matters"
    )


def _first_changed_line(expected: str, actual: str) -> tuple[int, str, str]:
    """Return the first line that differs, numbered, as given and as changed."""
    expected_lines = expected.split("\n")
    actual_lines = actual.split("\n")
    for number in range(1, max(len(expected_lines), len(actual_lines)) + 1):
        want = expected_lines[number - 1] if number <= len(expected_lines) else ""
        got = actual_lines[number - 1] if number <= len(actual_lines) else ""
        if want != got:
            return number, want, got
    return len(expected_lines), expected_lines[-1], actual_lines[-1]


def _excerpts(given: str, sent: str) -> tuple[str, str]:
    """Cut two versions of a long line down to the part that changed.

    Keeps EXCERPT_CONTEXT characters either side of the change, and marks
    what was cut with "...", so a 2,000-character paragraph does not fill
    the console.
    """
    start = 0
    while start < min(len(given), len(sent)) and given[start] == sent[start]:
        start += 1
    given_end, sent_end = len(given), len(sent)
    while given_end > start and sent_end > start and given[given_end - 1] == sent[sent_end - 1]:
        given_end -= 1
        sent_end -= 1
    low = max(0, start - EXCERPT_CONTEXT)

    def cut(text: str, end: int) -> str:
        high = min(len(text), end + EXCERPT_CONTEXT)
        return (
            ("..." if low > 0 else "") + text[low:high]
            + ("..." if high < len(text) else "")
        )

    return cut(given, given_end), cut(sent, sent_end)


def _ends_sentence(text: str) -> bool:
    """Whether DS108 would accept this as the end of a description."""
    stripped = text.strip()
    for quote in ('"', "'"):
        if len(stripped) > 1 and stripped.startswith(quote) and stripped.endswith(quote):
            stripped = stripped.strip(quote)
            break
    if not stripped:
        return True
    return stripped.endswith(DESCRIPTION_ENDINGS) or bool(
        DESCRIPTION_ENDS_WITH_URL.search(stripped)
    )


def _first_line(error: Exception) -> str:
    text = str(error).strip()
    return text.splitlines()[0] if text else type(error).__name__


def _first_difference(expected: str, actual) -> str:
    """Name the first line of the prompt that does not survive."""
    if not isinstance(actual, str):
        return "the start"
    expected_lines = expected.split("\n")
    actual_lines = actual.split("\n")
    for number, (want, got) in enumerate(zip(expected_lines, actual_lines), start=1):
        if want != got:
            return f"line {number}"
    return f"line {min(len(expected_lines), len(actual_lines)) + 1}"

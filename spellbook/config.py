# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: GoCortexIO
"""
Reading spellbook.yaml.

A spellbook.yaml that was not valid YAML, held a list rather than settings, or
pointed packs_directory or artifacts_directory outside the instance crashed
every command with a Python traceback, and check-init printed "[OK]
Configuration file" for the file it then crashed on. Each is now an
InvalidConfig, which names the problem and its fix, so a command can refuse it
as a finding.
"""

from pathlib import Path

import yaml


class InvalidConfig(ValueError):
    """spellbook.yaml exists but cannot be used.

    A ValueError, as the outside-the-repository refusal it absorbs always
    was. str() is the whole finding, file name included; problem and fix
    are its two halves.
    """

    def __init__(self, config_path, problem: str, fix: str):
        self.config_path = str(config_path)
        self.problem = problem
        self.fix = fix
        super().__init__(f"{self.config_path}: {problem}")


def load_config(config_path) -> dict:
    """Return the settings in spellbook.yaml; {} when the file is absent or empty.

    Raises:
        InvalidConfig: the file is not YAML, or holds something other than a
            mapping of settings.
    """
    path = Path(config_path)
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as error:
        problem = getattr(error, "problem", None) or "it cannot be parsed"
        mark = getattr(error, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise InvalidConfig(
            config_path,
            f"is not valid YAML: {problem}{where}",
            "correct the YAML at that line; an unclosed [ or { or a stray "
            "quote is the usual cause",
        ) from error
    except (OSError, UnicodeDecodeError) as error:
        raise InvalidConfig(
            config_path,
            f"could not be read ({error})",
            "check the file's permissions, and that it is saved as UTF-8",
        ) from error
    if data is None:
        return {}
    if not isinstance(data, dict):
        # Named in words: a bare word or number came out as "holds a str".
        kind = "a list" if isinstance(data, list) else "a single value"
        raise InvalidConfig(
            config_path,
            f"holds {kind}, but it must be a mapping of "
            f"settings, one per line, such as packs_directory: Packs",
            "rewrite it as setting: value lines, as init writes it",
        )
    return data


def directory_inside(config_path, repo_root: Path, setting: str, raw) -> Path:
    """Resolve a directory setting, refusing one outside the instance.

    Raises:
        InvalidConfig: the directory resolves outside repo_root.
    """
    resolved = (repo_root / str(raw)).resolve()
    try:
        resolved.relative_to(repo_root.resolve())
    except ValueError:
        raise InvalidConfig(
            config_path,
            f"{setting} '{raw}' resolves outside the content repository",
            f"give {setting} a folder inside the instance, the folder "
            f"spellbook.yaml is in, such as "
            f"{'Packs' if setting == 'packs_directory' else 'artifacts'}",
        ) from None
    return resolved

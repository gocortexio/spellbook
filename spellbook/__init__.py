# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: GoCortexIO
"""
GoCortex Spellbook - Cortex Platform Content Pack Builder

A Python-based toolset for building, validating, and packaging
Cortex Platform content packs.
"""

__version__ = "1.25.11"
__author__ = "GoCortexIO - Simon Sigre"

# The single fromversion every generated entity declares, prompt scripts
# excepted (PROMPT_FROM_VERSION, below).
#
# A pack used to come out split: collectors at 6.10.0, modelling and parsing
# rules at 8.3.0, correlation rules at 8.4.0. Each value governs its own item -
# a tenant older than it does not get that item - and nothing makes the highest
# the pack's own floor. demisto-sdk's content graph sets the pack's
# serverMinVersion to pack_metadata.json's value or, without one, to the LOWEST
# item fromversion (content_graph/objects/pack.py), and `upload` sends
# pack_metadata.json's value or 6.0.0. So the split left one pack offering
# different items to different tenants by accident, and a reader comparing two
# files in it could not tell whether the difference was meant.
#
# 8.4.0 is a HOUSE decision, not a store requirement - upstream content ships
# plenty at 6.8.0, which is the commonest value there. It is set here so the
# choice is made once and visibly, rather than four times by accident.
HOUSE_FROM_VERSION = "8.4.0"

# The fromversion `summon prompt` gives a prompt-backed (LLM) script - the one
# exception to HOUSE_FROM_VERSION, because a prompt's shape is newer than 8.4.0.
# Its settings live in `promptConfig`, which demisto-sdk names as the 8.13.0
# format, so declaring 8.4.0 would offer the script to tenants that predate the
# shape it is written in. 8.15.0 is the version a prompt script in exactly this
# shape was validated and uploaded to a tenant at; 8.13.0 has only the SDK's
# message behind it. A pack holding a prompt can therefore declare two
# versions, and `summon prompt` says so when the prompt's is the higher: a
# tenant older than it will not get the prompt, and the rest of the pack is
# unaffected.
PROMPT_FROM_VERSION = "8.15.0"

# Set by the Dockerfile from the VCS_REF build argument. Empty in a plain
# `docker build` and when running from a source checkout.
REVISION_ENV_VAR = "SPELLBOOK_REVISION"

UNSTAMPED_BUILD = "local build, unstamped"


def build_version() -> str:
    """Return a version string that identifies the BUILD, not just the release.

    `--version` used to report ``__version__`` alone, which cannot tell two
    builds apart: every image built from any tree reports whatever that literal
    last said. Three images spanning a week all answered "1.23.0", and the
    published image of that name is not even built from this tree. A downstream
    session confirming what it was about to release read the right number off
    the wrong binary, and there was no second symptom to catch it.

    The image label cannot fix this on its own. Labels are daemon-side image
    metadata, readable with `docker image inspect` but NOT by the running
    container, so the revision has to be promoted to an environment variable at
    build time to reach this process.

    An unset revision is meaningful rather than missing: it is what a plain
    `docker build` or a source checkout produces, so it is named as such
    instead of being passed off as a release.
    """
    import os

    revision = os.environ.get(REVISION_ENV_VAR, "").strip()
    if revision:
        return f"{__version__} ({revision[:8]})"
    return f"{__version__} ({UNSTAMPED_BUILD})"

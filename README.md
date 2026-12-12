<p align="center">
  <img src="assets/spellbook-logo.png" alt="GoCortex Spellbook" width="800">
</p>

# GoCortex Spellbook

A Python toolset for building, validating, and packaging Cortex Platform content packs.

## Overview

GoCortex Spellbook is a toolset for building, validating, and packaging Cortex Platform content packs. It solves the problem of creating compliant content packs without needing to understand the intricacies of the demisto-sdk and Cortex Platform schema requirements.

What it does:

- Creates new content pack instances with correct structure
- Generates XSIAM content templates (CorrelationRules, ParsingRules, ModelingRules)
- Validates content against Cortex Platform schemas using demisto-sdk
- Packages content into uploadable zip files
- Uploads content directly to Cortex Platform instances

Why it exists:

The demisto-sdk has many features and validation rules. Spellbook wraps it in a simpler interface and provides working templates that have been verified to upload successfully.

## Features

- Instance initialisation with optional GitHub Actions templates
- Multi-pack support within a single content instance
- Import of tenant-authored content via `summon correlation`, `summon datamodel`
  and `summon parsing`, and placement of correlation rules authored as YAML via
  `summon correlation`
- Prompt (LLM) script generation from prompt text via `summon prompt`
- Token-based template generation via `summon template` (e.g. `intel_retrohunt`, `parsing_modeling`)
- Validation using demisto-sdk, plus ruff linting and unit-test execution for Python content, matching the official demisto/content store setup
- Automated packaging into distributable zip files
- Direct upload to Cortex Platform instances

## Workflow Guides

Choose your preferred method and follow the corresponding guide:

| Method | Best For | Guide |
|--------|----------|-------|
| Docker (Local) | Most users. No Python setup required. | [README_LOCAL-DOCKER.md](README_LOCAL-DOCKER.md) |
| Source (Local) | Developers who want to modify Spellbook. | [README_SOURCE.md](README_SOURCE.md) |
| CI/CD | Automated builds triggered by Git tags. | [README_CICD.md](README_CICD.md) |

## Quick Start (Docker)

```bash
# Pull from GitHub Container Registry (preferred)
docker pull ghcr.io/gocortexio/spellbook:latest

# Or build locally from source (--pull --no-cache on a rebuild picks up
# the latest base image and Alpine security fixes instead of cached layers)
docker build -t gocortex-spellbook .

# Create a content instance
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook init my-content --author "My Organisation"

# Initialise Git (required for validation)
cd my-content
git init
git add .
git commit -s -m "Initial commit"

# Build all packs
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook build --all
```

`:latest` does not say which build you got. `spellbook --version` reports the
commit an image was built from, so it can confirm what you are actually
running: an image published by CI prints `1.27.0 (<commit>)`, while one built
locally with `docker build` prints `1.27.0 (local build, unstamped)`. Images
published before 1.24.0 predate the build stamp and report a bare version with
no identifier, so match the image ID to tell those apart. The stamp cannot
distinguish two local builds from each other: every local build is unstamped.

If no packs are discovered, `build --all` and `validate-all` exit with a
grepable `[ERROR]` rather than reporting success, so a missing volume mount in
CI cannot produce a green pipeline and an empty release. SamplePack is excluded
from discovery; build it directly by name. An instance holding only SamplePack,
as `init` leaves it, gets an `[INFO]` and exit 0 instead, so the CI files
`init` writes pass until the first pack is created.

## Commands

| Command | Description |
|---------|-------------|
| init | Create a new content instance with starter pack |
| check-init | Check the initialised instance environment |
| list-instances | List all content instances |
| create | Create a new pack from template |
| list-packs | List all discovered packs |
| validate | Validate a pack using demisto-sdk |
| validate-all | Validate all packs |
| format | Format a pack's Python for the content pipeline |
| build | Build and package packs |
| upload | Upload a pack to Cortex Platform |
| version | Show version information for a pack |
| set-version | Set a specific version for a pack |
| bump-version | Automatically increment pack version |
| sync-defaults | Carry configured identity values into existing packs |
| summon correlation | Import correlation rules from a platform JSON export, or place rules authored as YAML |
| summon datamodel | Import a data model rule from XIF text |
| summon parsing | Import a parsing rule from XIF text |
| summon prompt | Create a prompt (LLM) script from prompt text |
| summon template | Generate content from templates with token substitution |
| rename-content | Rename content items to match pack name (temporarily disabled) |

## Creating and Importing Content

Create a new pack. By default `create` scaffolds a placeholder `Author_image.png`
(the GoCortexIO wordmark) at the pack root; use `--author` to set the pack
author, or `--no-author-image` to skip the image:

```bash
docker run --rm -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook create MyPack --author "My Organisation"

# skip the placeholder author image
docker run --rm -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook create MyPack --no-author-image
```

Import content authored in a Cortex Platform tenant. Every importer reads from
stdin, so pipe a file in (note `-i`) or paste interactively:

```bash
# correlation rules from a JSON export
cat rules.json | docker run -i --rm -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook summon correlation MyPack

# a correlation rule authored as YAML (one mapping, a list, or --- documents)
cat MyRule.yml | docker run -i --rm -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook summon correlation MyPack

# a data model (XDM) rule from XIF (must start with [MODEL: dataset="..."])
cat rule.xif | docker run -i --rm -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook summon datamodel MyPack

# a parsing rule from XIF (must start with [INGEST: ...])
cat rule.xif | docker run -i --rm -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook summon parsing MyPack
```

`summon correlation` reads input that opens with `[` as a tenant's JSON array,
and anything else as YAML, and places both the same way. A rule's `xql_query` is
kept byte for byte (line endings aside: CRLF and CR become LF), `//` comments
and blank lines included, and long lines are written unfolded; a multi-line
field with a trailing space or a tab cannot be written as a `|` block, so it is
written as one quoted line and named in a `[WARN]`. Each rule updates the rule
it already is in the pack: the file
holding its `global_rule_id`, or, when it carries none, the file holding a rule
of the same name, whose id it keeps - `[OK] ... updated <file>`, and the file
keeps its name. Only a rule matching neither becomes a new file, named
`<Pack>_<rule name>.yml` as `validate` wants (spaces and hyphens become
underscores), and given a new `global_rule_id` if it has none. Summoning a revised rule, or re-importing an export of one
already in the pack, therefore never installs a second copy on the tenant; a
name or id that is ambiguous is refused with an `[ERROR]` rather than guessed. A
`fromversion` below 8.4.0, the version spellbook gives the items it generates, is kept with a `[WARN]`. A rule
without one keeps the `fromversion` of the file it updates, or, when it is new,
is given 8.4.0; either is named in an `[INFO]`.

`summon datamodel` writes the three-file modelling rule package (`.yml`, `.xif`,
`_schema.json`) into `ModelingRules/`, named after the dataset. Use `--name` to
override the name or `--minimal-schema` to emit only `_raw_log` instead of
inferring columns (a `[WARN]` names the columns the rule reads that it leaves
out). `--fromversion X.Y.Z` sets the version the rule declares (default 8.4.0).

Columns are inferred from the fields the rule reads, so `_raw_log` is declared
only when the rule actually reads it. Most types are written as `string` and the
command prints a `[WARN]` naming the columns whose type most likely needs
correcting; review them before uploading.

A dataset in `_schema.json` may also carry a `dataset_description` string beside
its columns, as demisto-sdk 1.39.15 allows. `validate` and `upload` accept it,
and fail one that is empty or not a string, as the store's CI does.

To model several datasets, add several `[MODEL: dataset=...]` blocks to one
`.xif` rather than giving each dataset its own directory. Two modelling rule
directories in a pack declaring the same `fromversion` cannot both activate on
the tenant: one wins and the rest install and model nothing. `validate` reports
that as an error and `upload` refuses it; `--fromversion` sets a distinct
version where the version-variant layout is genuinely wanted. `summon datamodel`
and `summon template` both warn when the rule they write would collide so.

`summon parsing` writes the two-file parsing rule package (`.yml`, `.xif`) into
`ParsingRules/`, named after the target dataset. Use `--name` to override it.

`summon prompt` creates a prompt-backed (LLM) script - `isllm: true` - from
prompt text, piped in or read with `--prompt-file`, as UTF-8. `--name` is
required: it becomes the folder, the file name, the id and the name.

```bash
cat prompt.txt | docker run -i --rm -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook summon prompt MyPack --name TriagePrompt \
  --pretty-name "Triage Prompt" --comment "Scores an issue." --tier Flash

# or from a file inside the content directory (no -i needed)
docker run --rm -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook summon prompt MyPack --name TriagePrompt \
  --prompt-file prompts/triage.txt
```

It writes `Scripts/TriagePrompt/TriagePrompt.yml` and nothing else - no README,
which demisto-sdk's RM103 fails on a prompt script. The prompt is copied word
for word into a literal block: line endings become LF and trailing line breaks
are dropped, while blank lines, indentation, trailing spaces and tabs are kept.
The file is read back before it is written, and a prompt that would not read
back exactly - for example one holding U+2028, which YAML reads as a line
break, or a terminal colour code copied with it - is refused rather than stored
changed. Text that is not UTF-8 is refused as such, piped or in the file.

A prompt pasted at a terminal is refused: the terminal passes at most 4095 bytes
of one pasted line and drops the rest without a sign, so `summon prompt` does
not read from one. Use `--prompt-file`, or pipe the file in with `-i`, not `-it`.

demisto-sdk itself changes two things when it reads and uploads the script: it
puts quotes round a bare `=` after `simple:` at the end of a line, and turns
`Cortex XSOAR`, and a version after it, into `Cortex`. The file keeps the prompt
as given, and a `[WARN]` names the first line the SDK will change and what it
will upload instead.

The script runs on the `platform` marketplace only, takes one input and has
exactly one output. The input is `issue`, required, described as "The whole
issue under triage. Map it to the issue." (`--input`, `--input-description`,
and `--input-optional` to make it optional); the output is `<name>.Result`
(`--output-path`, `--output-description`). Re-running over a script whose input is the other kind says so in a `[WARN]`.
`--tier` (`Flash`, `Thinking` or `Pro`), `--max-output-tokens` and
`--web-search` set `promptConfig`; a tier or token cap not given is left out.
It declares `fromversion` 8.15.0, the version a prompt script in this shape has
been validated and uploaded at, not the 8.4.0 other generated content uses.
`--fromversion` changes it, and a `[WARN]` says when the prompt's is higher than
every other item in the pack: a tenant older than it will not get the prompt,
and the rest of the pack is unaffected.

Re-running over a prompt script overwrites the file, with a `[WARN]`. A name
that would replace anything else is refused before anything is written: a code
script (a YAML without `isllm: true`, or a folder holding `.py`, `.js` or `.ps1`
files), a name another script in `Scripts/` already has as its id (a flat
`script-<name>.yml` included), or a script folder whose name differs from
`--name` only in case, which on macOS and Windows is the same folder.

Every importer reads stdin (`summon prompt` unless given `--prompt-file`), so
`-i` is required - it is what connects your terminal to the container. Without
it Docker supplies an empty stdin, the command reads end-of-file immediately
and exits before you can paste anything.
To paste into `summon correlation`, `summon datamodel` or `summon parsing`
rather than pipe, use `-it` and drop the pipe, then end the input with Ctrl+D
(or Ctrl+Z followed by Enter on Windows, where Ctrl+D does nothing). A terminal
passes at most 4095 bytes of one pasted line and drops the rest, so a `[WARN]`
names a pasted line that reached that length; pipe long one-line content, such
as minified JSON, in instead. `summon prompt` takes no paste at all.

### Uplifting an existing repo

A pack created before a value was set in `spellbook.yaml` carries the empty
value it was scaffolded with. `sync-defaults` carries the configured values into
existing packs - `url`, `email` and `githubUser` - and writes a missing or empty
`CONTRIBUTORS.json` with the default credit `create` writes:

```bash
# report what would change, write nothing
docker run --rm -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook sync-defaults --all

# make the changes
docker run --rm -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook sync-defaults --all --apply
```

Only EMPTY fields are filled. A pack holding a different value keeps it and the
difference is reported, so a deliberate per-pack choice is never discarded. It
writes nothing without `--apply`. A pack whose `pack_metadata.json` or
`CONTRIBUTORS.json` is not valid JSON is skipped and left untouched, and the
command exits 1.

`categories` is not synced: it is a per-pack decision, and `validate` already
errors on an empty one rather than guessing.

For findings that are not identity values - a missing `isFetchEvents`, a
description without a full stop - `demisto-sdk validate --fix` handles a good
share. Note it rewrites the whole YAML rather than patching it, so check the
diff on a file carrying comments. Clear any `supported_modules_invalid` finding
first: on an integration still declaring licence codes such as `C1`, the fix
gives every fetch parameter an empty `supportedModules`.

`check-init` reports whether the upload credentials are visible, so it needs the
same `-e DEMISTO_BASE_URL -e DEMISTO_API_KEY -e XSIAM_AUTH_ID` passthrough that
`upload` does. Without them it reports the credentials as unset even when your
shell has them set. When they are set, it checks their shape - the auth ID is
a number, the API key the long string, and a swapped pair is named as swapped;
the URL starts with `https://` (or `http://`) and carries no quotes, spaces or
line break. `DEMISTO_ADVANCED_API_KEY` and `DEMISTO_API_KEY_ID`, which
demisto-sdk sends in preference, count as the key and the auth ID. With all
three set, as `upload` needs them, it makes the tenant call `upload` makes and
names the cause of a failure:
rejected credentials, DNS, TLS, a proxy, or a path after the host in
`DEMISTO_BASE_URL`. Wrong settings fail it; no route to the tenant only
warns, so CI builds without one still pass. `upload` runs the same checks
first, because demisto-sdk reports every one of them only as "Could not connect
to the server". A missing Git identity is only `[INFO]`: `--tag` alone needs
one, and checks it before writing.

`upload` shows demisto-sdk's results, failures, findings and questions, and
leaves out the lines that only report progress. Every line is kept in
`artifacts/logs/upload-<pack>/`, which a failed upload names; `--verbose`
(`-v`, or `SPELLBOOK_VERBOSE=1`) shows them all on the console too, and prints
validation warnings in full where `upload` otherwise counts them in one line.
`validate` and `build` leave out demisto-sdk's pull-request summary when it
passed and report a pack's `.gitkeep` files as one finding; the same
`--verbose` shows the summary. When a failure's summary names no code, as for a
`BA102`, the closing line does (`demisto-sdk failed for MyPack on: BA102`).

When the content directory is not a Git repository, `validate`, `build` and
`upload` make a temporary one for demisto-sdk and remove it however the run
ends, Ctrl-C and `docker stop` included, retrying a removal that fails. One that stays is named
in a `[WARN]` (`sdk_git_cleanup_failed`) to delete by hand, since every later
run would otherwise take it for your repository.

`build` runs Spellbook's own checks under each pack's banner but does not stop
on them: a pack they found errors in is built and ends on `[WARN] <pack>: built
despite N findings that fail validate - run: spellbook validate <pack>`, and
`upload` ends the same way. With `packaging.create_zip: false`, `build`
validates and creates no zip.

With neither `--platform` nor `--xsiam`, `upload` goes to Cortex Platform, as
`--platform` does, and says so; demisto-sdk's own default, the XSOAR
marketplace, would leave every modelling, parsing and correlation rule out.
Before contacting the tenant, even with `--skip-validation`, it names every
item the target marketplace will leave out, which demisto-sdk does silently,
and a pack missing `.pack-ignore` or `.secrets-ignore`; it refuses a pack
without `README.md` or with an unreadable `pack_metadata.json`, which
demisto-sdk always fails to upload. A failed
upload still fails, but a gateway error, a dropped connection or the tenant's
cluster lock ("state must be 'Idle' but it's 'Installing'") is named, with the
advice not to re-upload until the tenant has finished installing. A failed
install dry run ("Dry Run failed for pack installation, got error (38002)") is
named without a cause, since the same content has been seen to install on a
later attempt: confirm no install is in progress, then upload once more. A
401 on the upload itself, a firewall's or proxy's page in the tenant's place,
and demisto-sdk losing the tenant just after the check passed are named too.

Both rule types are file sets whose stems must agree, because demisto-sdk
enumerates the `.yml` and finds the rest by stem. Creating them by hand is the
one way to get this wrong: a lone `.xif` is invisible, so the pack validates,
uploads and installs while the rule never deploys. `validate` now fails on an
incomplete set.

Every Python or PowerShell script and integration must name the container it
runs in - `dockerimage` at the root of a script, under `script:` in an
integration - and `validate` and `build` fail without one. A prompt-backed
script (`isllm: true`) runs no code, so it takes no image and is not asked for
one.

A prompt-backed or `isInternal: true` script must not carry a README, and
`validate` fails one that does (demisto-sdk's RM103, which the store applies and
a pack cannot ignore). demisto-sdk looks for it beside the script's `.yml`, so
for a flat `Scripts/script-<Name>.yml` that is `Scripts/README.md` or
`Scripts/script-<Name>_README.md`: one shared `Scripts/README.md` fails every
flat prompt script beside it. The finding calls the script internal either way.
`validate` also fails an integration that declares two commands with the same
name (IN172), which the server refuses to install.

A prompt-backed script must be platform-only, and `validate` warns when it is
not. What counts is its own `marketplaces:` list, or the pack's when it has
none, and a pack created with the default `xsoar`, `marketplacev2`, `platform`
does not qualify. Give the script its own `marketplaces:` with the single entry
`- platform` and leave the pack's list alone, because its other items need it.
demisto/content's CI rejects such a script (AG101), but demisto-sdk runs that
check only on files git reports as changed, so `validate` makes it itself. No
`.pack-ignore` entry silences it, as none does upstream.

Every command an integration declares should be named in its README - the
`README.md` beside it - and `validate` warns when one is not. The store has
always required this (RM110), but demisto-sdk checks it only on files git
reports as changed, so earlier Spellbook releases selected the check and never
ran it. It is a warning, not a failure: a tenant installs the integration
whatever its README says, so `validate`, `build` and `upload` carry on. An
event collector's `-get-events` command is the one most often missing.
Deprecated and hidden commands, and the mirroring commands the platform calls
itself, are not asked for; an integration with no README has every command
reported. Give each command its own section, for example `### acme-get-events`
with its arguments and outputs. A README that is not UTF-8 is decoded as
demisto-sdk decodes it, so one saved as UTF-16 - what Windows PowerShell 5.1's
`>` and `Out-File` write - has its commands found. An `RM110` entry in
`.pack-ignore` silences the check, as the store allows.

## Pack Attribution

Every pack must carry `CONTRIBUTORS.json` at its root, and `validate` fails
without it, so `create` always writes one. A new pack still fails `validate` until its `categories` is set:
`create` says so, and `defaults.categories` in `spellbook.yaml` sets it for
every new pack.

It is seeded with a fixed Spellbook maintainer entry, `["Simon Sigre
(packs@gocortex.io)"]`, NOT with `--author`. The two are different facts:
`--author` names the organisation publishing the pack and belongs in
`pack_metadata.json`, while this names the person accountable for the content.
Replace it with your own before publishing - the value is a default, not a
claim about who wrote your pack.

The format is demisto-sdk's: a flat JSON array of names, nothing else.

```json
[
    "Simon Sigre"
]
```

Upgrading an existing pack is one line per pack:

```bash
echo '["Your Name"]' > Packs/MyPack/CONTRIBUTORS.json
```

## Formatting Python

When `validate` reports that Python content is not formatted, run:

```bash
docker run --rm -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook format MyPack
```

Do not run plain `ruff format` instead. It uses ruff's own default line length
of 88 where the content pipeline uses 130, so it splits lines `validate` had
already accepted and leaves the pack further from passing. `spellbook format`
applies the same configuration `validate` checks against. It is the only
command that edits your pack, it runs only when you type it, and it applies
the formatter alone -- lint findings are left for you to judge.

## Templates and Triggers

`summon template intel_retrohunt` renders a playbook, and ships no Trigger.
That is deliberate rather than an oversight, and it means the playbook will
not start on its own.

A Trigger is the only content-level thing that binds an issue to a playbook,
and its `alerts_filter` names which alerts should start it. That is a
detection-design decision the template has no way to know, so it is authored
by hand once you know which correlation rules the playbook should respond to.
Give it a hex `trigger_id`, and make its `playbook_id` equal the playbook's
`id` byte for byte.

`validate` will not let you ship one carrying the old `PLAYBOOK_ID_HERE`
placeholder, but it cannot tell you that a playbook has no Trigger at all,
because a sub-playbook started by its parent is correct without one.

## Instance Structure

After running `init`, your instance has this structure:

```
my-content/
|-- .github/workflows/      # CI/CD pipelines (if enabled)
|   |-- conjure.yml          # Builds packs on version tags
|   +-- validate.yml        # Validates packs on PRs
|-- Packs/
|   +-- SamplePack/         # Starter pack with examples
|       |-- pack_metadata.json
|       |-- README.md
|       |-- Author_image.png # Author branding (auto-detected by demisto-sdk)
|       |-- CorrelationRules/
|       |-- ParsingRules/
|       +-- ModelingRules/
|-- artifacts/              # Built zip files (gitignored)
|-- templates/              # Built-in templates copied during init (used by `summon template`)
+-- spellbook.yaml          # Build configuration
```

## Configuration

Each instance has a `spellbook.yaml` file:

```yaml
packs_directory: Packs
artifacts_directory: artifacts

defaults:
  support: community
  author: "Your Organisation"
  marketplaces:
    - xsoar
    - marketplacev2
    - platform

exclude_packs: []

validation:
  enabled: true

packaging:
  create_zip: true
```

`validation.enabled: false` skips ruff, the pack's unit tests and demisto-sdk in `validate`, `validate-all` and `build`, and says so in a `[WARN]`; spellbook's own checks still run, and `validate` prints no `[PASS]`. Warnings never fail `validate`. An instance made by an earlier `init` carries `allow_warnings`, which spellbook has never read; `false` there is named in a `[WARN]`. A `skip_checks` list is not supported either, and is named the same way: suppress a demisto-sdk code in the pack's `.pack-ignore` instead.

## Version Management

Pack versions are stored in `pack_metadata.json` within each pack. Use these commands to manage versions:

```bash
# Show current version
python spellbook.py version SamplePack

# Set a specific version
python spellbook.py set-version SamplePack 2.0.0

# Set version and create Git tag (stages all pack files)
python spellbook.py set-version SamplePack 2.0.0 --tag -m "What changed in 2.0.0"

# Increment revision (1.0.0 -> 1.0.1) - default behaviour
python spellbook.py bump-version SamplePack

# Increment revision explicitly (1.0.0 -> 1.0.1)
python spellbook.py bump-version SamplePack --revision

# Increment minor version (1.0.0 -> 1.1.0)
python spellbook.py bump-version SamplePack --minor

# Increment major version (1.0.0 -> 2.0.0)
python spellbook.py bump-version SamplePack --major

# Bump version and create Git tag for CI/CD
python spellbook.py bump-version SamplePack --tag -m "Fix the widget parser"

# Bump with custom commit message (for auto-closing issues)
python spellbook.py bump-version SamplePack --tag -m "Closes #123"
```

The `--tag` flag stages all files in the pack directory, commits them, and creates a Git tag in the format `PackName-v1.0.1`. Use `--message` or `-m` to specify a custom commit message for CI/CD integration. `--tag` commits the release note as it stands, so give the note with `-m`, which also becomes the commit message and the README history entry, or write `ReleaseNotes/<version>.md` first. Without either, Spellbook refuses rather than tag the placeholder note, and it refuses a tag that already exists, both before writing anything. Push with `git push && git push origin PackName-v1.0.1` to trigger CI/CD builds.

## Licence

This project is licensed under the GNU Affero General Public License v3.0 or later (AGPL-3.0-or-later). See the [LICENSE](LICENSE) file for the full licence text.

## References

- Cortex Platform Content Pack Format: https://xsoar.pan.dev/docs/packs/packs-format
- Demisto SDK Documentation: https://docs-cortex.paloaltonetworks.com/r/1/Demisto-SDK-Guide

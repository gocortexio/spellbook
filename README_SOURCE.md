# GoCortex Spellbook - Local Python Workflow

GoCortex Spellbook is a toolset for building, validating, and packaging Cortex Platform content packs. It solves the problem of creating compliant content packs without needing to understand the intricacies of the demisto-sdk and Cortex Platform schema requirements.

This guide walks you through building Cortex Platform content packs by running Spellbook directly from Python source.

---

## Prerequisites

- Python 3.11 or later
- pip or uv package manager
- Git

---

## Clone Repository

Clone the Spellbook repository:

```bash
git clone <spellbook-repo-url>
cd gocortex-spellbook
```

---

## Install Dependencies

Using pip:

```bash
pip install "demisto-sdk==1.39.15" "gitpython>=3.1.50" "pyyaml>=6.0.3" "ruff==0.8.0" \
  "pytest-mock>=3.14" "requests-mock>=1.12"
```

Or using uv:

```bash
uv sync
```

Verify the installation:

```bash
python spellbook.py --help
```

---

## Run the Test Suite

The tests include contract and golden checks against the pinned demisto-sdk:
generated correlation, parsing, and modelling rules are validated against the
SDK's strict schemas, so schema drift fails the suite rather than a tenant
upload. The same suite runs in CI on every push and pull request.

```bash
pip install pytest
pytest
```

---

## Create a Content Instance

Run this command from the Spellbook directory:

```bash
python spellbook.py init my-content --author "Your Organisation"
```

This creates a my-content folder containing:

- Packs directory with a SamplePack to get you started
- spellbook.yaml configuration file
- GitHub Actions workflows (optional)

To skip GitHub Actions:

```bash
python spellbook.py init my-content --author "Your Organisation" --no-ci
```

---

## Initialise Git

A Git repository with at least one commit is required for demisto-sdk validation to work.

```bash
cd my-content
git init
git branch -M main
git add .
git commit -s -m "Initial commit"
```

If using a remote repository (optional):

```bash
git remote add origin <your-repo-url>
git push -u origin main
```

Return to the Spellbook directory for running commands:

```bash
cd ..
```

---

## Explore SamplePack

Your instance includes a SamplePack with example content. List the available packs:

```bash
python spellbook.py list-packs -c my-content/spellbook.yaml
```

SamplePack holds example parsing, modelling and correlation rules, a dashboard, a report and its first release note; its other folders hold only a .gitkeep.

---

## Create a New Pack

[WARNING] Always use the create command to make new packs. Never copy existing packs directly, as this causes naming conflicts during upload.

```bash
python spellbook.py create MyNewPack -c my-content/spellbook.yaml --description "My new content pack"
```

This creates a properly structured pack with all required metadata files.

Options:

- `--author "Name"` sets the pack author. Without it, the author from `spellbook.yaml` `defaults.author` is used.
- `--template default|integration|playbook|minimal` selects which content directories are scaffolded.
- `--no-author-image` skips the placeholder author image.

By default `create` writes a placeholder `Author_image.png` (the GoCortexIO
wordmark) at the pack root, which demisto-sdk auto-detects as the pack's author
image. Replace it with your own branding, or pass `--no-author-image` to skip it.

---

## Import a Data Model Rule

Copy a data model (XDM) rule from the tenant rule editor, including its
`[MODEL: dataset="..."]` header, then pipe the XIF to the summon command:

```bash
cat rule.xif | python spellbook.py summon datamodel MyNewPack -c my-content/spellbook.yaml
```

This writes the three-file modelling rule package (`.yml`, `.xif`,
`_schema.json`) with matching filenames into `Packs/MyNewPack/ModelingRules/`.
The package is named after the dataset by default; use `--name "Base Name"` to
override it, or `--minimal-schema` to write only `_raw_log` instead of inferring
columns from the rule body (a `[WARN]` names the columns the rule reads that it
leaves out). `--fromversion X.Y.Z` sets the version the rule declares (default
8.4.0). Sibling modelling rules in one pack must not share it; summon warns when
one does. `_raw_log` is declared only when the rule reads it,
so a collector-ingested source that leaves it null does not get a column it never
populates, and each dataset's columns are inferred from its own `[MODEL:]`
block and the `[RULE:]` sections that block calls. Review the inferred column
types before uploading: most are written as `string`, and the `[WARN]` output
names the ones most likely to need correcting.

To model several datasets, add several `[MODEL: dataset=...]` blocks to one
`.xif` rather than summoning each dataset into its own directory. Two modelling
rule directories in a pack declaring the same `fromversion` cannot both
activate on the tenant: one wins and the rest install and model nothing.
`validate` reports it as an error (`modeling_rules_collide`) and `upload`
refuses it; `--fromversion` sets a distinct version where the version-variant
layout is genuinely wanted.

Parsing rules work the same way. Copy the rule text including its
`[INGEST: ...]` header and pipe it in:

```bash
cat rule.xif | python spellbook.py summon parsing MyNewPack -c my-content/spellbook.yaml
```

This writes the two-file parsing rule package (`.yml`, `.xif`) with matching
filenames into `Packs/MyNewPack/ParsingRules/`, named after the target dataset
unless `--name` overrides it.

Use the importers rather than creating either package by hand. demisto-sdk
enumerates the `.yml` and locates the `.xif` by stem, so a directory holding
only a `.xif` registers no content item at all: the pack validates, uploads and
installs, the tenant reports the new version, and the rule never runs.
`validate` fails on an incomplete set, but the importers avoid the situation.

The same stdin contract applies to `summon correlation` (a tenant's JSON
array, or rules authored as YAML, in; correlation rule YAML out). Input that
opens with `[` is read as the JSON array; anything else as YAML - one rule as a
mapping, several as a list, or several documents separated by `---`:

```bash
cat MyRule.yml | python spellbook.py summon correlation MyPack -c my-content/spellbook.yaml
```

Both forms are placed the same way. A rule's `xql_query` is kept byte for
byte (CRLF and CR become LF), long lines are written unfolded, and each rule
updates the rule it already is in the pack - the file holding its
`global_rule_id`, or, when it
carries none, the file holding a rule of the same name, whose id it keeps - so
summoning a revised rule, or re-importing an export of one already in the pack,
never installs a second copy on the tenant. That prints
`[OK] <rule>: updated <file>`, and the file keeps its name. Only a rule matching
neither becomes a new file, named `<Pack>_<rule name>.yml` as `validate`'s
pack-prefix check wants (spaces and hyphens become underscores) and given a
new `global_rule_id` if it has none; an ambiguous name or id is refused with an
`[ERROR]`. A `fromversion` below 8.4.0, the version spellbook gives the items it
generates, is kept with a `[WARN]`; a rule without one keeps the updated file's.
A multi-line field with a trailing space or a tab is written as one quoted line,
with a `[WARN]`.

Pasting at a terminal instead of piping has a limit a pipe does not: the
terminal passes only so many bytes of one pasted line and drops the rest
without a sign - 4095 on Linux, 1023 on macOS. The importers print a `[WARN]`
naming a pasted line that reached 4095 bytes, the limit a container sees, but
not one cut at macOS's 1023, so on macOS pipe anything with long lines, such as
minified JSON.

---

## Create a Prompt Script

`summon prompt` writes a prompt-backed (LLM) script - `isllm: true` - from
prompt text, piped in or read with `--prompt-file`, as UTF-8. It does not take a
paste: with a terminal on stdin and no `--prompt-file` it stops with an
`[ERROR]`, because the terminal would cut a long pasted line (at 1023 bytes on
macOS) without a sign:

```bash
cat prompt.txt | python spellbook.py summon prompt MyNewPack --name TriagePrompt -c my-content/spellbook.yaml
python spellbook.py summon prompt MyNewPack --name TriagePrompt --prompt-file prompt.txt \
  --pretty-name "Triage Prompt" --comment "Scores an issue." --tier Flash -c my-content/spellbook.yaml
```

`--name` becomes the folder, the file name, the id and the name. The command
writes `Packs/MyNewPack/Scripts/TriagePrompt/TriagePrompt.yml` and nothing
else: no README, which demisto-sdk's RM103 fails on a prompt script.

The prompt is copied word for word into a literal block: line endings become LF
and trailing line breaks are dropped, while blank lines, indentation, trailing
spaces and tabs are kept. The file is read back before it is written, and a
prompt that would not read back exactly is refused rather than stored changed -
for example one holding U+2028, which YAML reads as a line break, or a terminal
colour code copied with it. Text that is not UTF-8 is refused as such, piped or
in the file.

demisto-sdk itself changes two things when it reads and uploads the script: it
puts quotes round a bare `=` after `simple:` at the end of a line, and turns
`Cortex XSOAR`, and a version after it, into `Cortex`. The file keeps the prompt
as given, and a `[WARN]` names the first line the SDK will change and what it
will upload instead.

`--tier Flash|Thinking|Pro`, `--max-output-tokens N` and `--web-search` set
`promptConfig`; `--input`, `--input-description` and
`--input-required`/`--input-optional` shape the one input (default `issue`,
required, described as "The whole issue under triage. Map it to the issue.";
Re-running over a script whose input is the other kind says so in a `[WARN]`);
`--output-path` and `--output-description` shape the one output (default
`<name>.Result`). The script is for the `platform` marketplace only and declares
`fromversion` 8.15.0, the version a prompt script in this shape has been
validated and uploaded at, not the 8.4.0 other generated content declares.
`--fromversion` overrides it, and a `[WARN]` says when the prompt's is higher
than every other item in the pack: a tenant older than it will not get the
prompt, and the rest of the pack is unaffected.

Re-running over a prompt script overwrites the file, with a `[WARN]`. A name that
would replace anything else is refused before anything is written: a code
script (a YAML without `isllm: true`, or a folder holding `.py`, `.js` or `.ps1`
files), a name another script in `Scripts/` already has as its id (a flat
`script-<name>.yml` included), or a script folder whose name differs from
`--name` only in case, which on macOS and Windows is the same folder.

---

## Validate

Validation checks your pack against demisto-sdk rules. Packs containing Python are also linted with ruff and have their unit tests run, both using the official demisto/content store setup, so lint and test failures surface before store submission rather than in the pipeline. Note this means validate executes your pack's test code:

```bash
python spellbook.py validate MyNewPack -c my-content/spellbook.yaml
```

To validate all packs at once:

```bash
python spellbook.py validate-all -c my-content/spellbook.yaml
```

A missing ruff or pytest fails that stage (`python_lint_not_run`, `unit_tests_not_run`), as a missing demisto-sdk does, rather than skipping it: a missing gate is not a clean pack. When a pack's tests cannot be collected, the finding says whether the fix is the pack's - code that does not compile, a misspelt import - or a module spellbook's test sandbox lacks.

`validate` also warns about an integration whose README (the `README.md` beside it) does not name every command it declares, which the store rejects (RM110); a tenant installs it either way, so the warning does not fail `validate`. An event collector's `-get-events` command is the one most often missing; give each command its own section, such as `### acme-get-events`. A README saved as UTF-16, as Windows PowerShell 5.1's `>` and `Out-File` write it, is read the way demisto-sdk reads it, so the commands it names are found.

If the content directory's `.git` is a file - a git worktree or a submodule - whose git directory cannot be found, or a file git cannot read or follow, `validate`, `build`, `upload` and `--tag` stop with `sdk_gitdir_unreachable` and say which case it is. Committing does not help: restore the `.git` file (`git worktree repair`, run with no path in the main repository, rewrites a worktree's), fix its permissions, or re-clone.

From 1.25.11 `validate` also fails a README beside a prompt-backed (`isllm: true`) or `isInternal` script, a shared `Scripts/README.md` beside flat scripts included (RM103), and an integration that declares two commands with the same name (IN172), which the server refuses to install; neither can be ignored in `.pack-ignore`. It warns when a prompt-backed script is not platform-only (AG101): give the script its own `marketplaces:` list with the single entry `platform`.

`validate` shows demisto-sdk's findings and its verdict. When demisto-sdk passed, the closing summary it writes for a demisto/content pull request - an AG100 note and a "can be force merged" banner - is left out; when it failed, that summary names the failing codes and is shown whole. When it names none, as for a `BA102` (a file demisto-sdk cannot parse), the closing line does: `demisto-sdk failed for MyPack on: BA102`. A pack's `.gitkeep` files are one `[WARN]` finding that lists their folders (`rule: gitkeep_present`). To see the summary, and the temporary Git repository Spellbook sets up when the content directory is not a repository, add `--verbose` (or `-v`), or set `SPELLBOOK_VERBOSE=1`. `validate-all`, `build` and `build --all` take the same flag.

When the content directory is not a Git repository, `validate`, `validate-all`, `build` and `upload` create a temporary one for demisto-sdk and remove it however the run ends: passed, failed, refused, or stopped with Ctrl-C or `docker stop` (which a CI job's cancellation also sends). Stopped while validating, `validate`, `validate-all` and `build` say `[INFO] Cancelled` and exit 130. The removal is tried five times, half a second apart, and a read-only object file Git wrote, which Windows will not delete, is made writable and removed. A repository that is still there after that is named in a `[WARN]` (`rule: sdk_git_cleanup_failed`); the run's own result stands. Delete that `.git` by hand before the next run: it holds only Spellbook's temporary commit, and until it is gone every run takes the directory for your repository and reuses it.

`build` runs Spellbook's own checks under each pack's banner but, unlike `validate`, does not stop on them: a pack they found errors in is still built and ends on `[WARN] <pack>: built despite 2 findings that fail validate - run: spellbook validate <pack>`, and `upload` ends the same way after `[OK] Upload completed`. A pack whose `pack_metadata.json` cannot be read fails on its own and `build --all` carries on with the rest. With `packaging.create_zip: false` in `spellbook.yaml`, `build` validates and says that no zip was created. Symlinks in a pack are left out of its zip and named in one `[WARN]` (`rule: symlink_left_out`).

---

## Pack Attribution

Every pack must carry `CONTRIBUTORS.json` at its root; `validate` fails
without it. `create` always writes one, seeded with a fixed maintainer entry;
replace it with your own before publishing. A new pack still fails `validate` until its `categories` is set:
`create` says so, and `defaults.categories` in `spellbook.yaml` sets it for
every new pack.

The format is demisto-sdk's: a flat JSON array of names.

```json
[
    "Simon Sigre"
]
```

For packs created before this became a requirement:

```bash
echo '["Your Name"]' > my-content/Packs/MyPack/CONTRIBUTORS.json
```

If `create` reports `[WARN] MyPack: no author configured`, the pack's
`pack_metadata.json` author is empty. Pass `--author "Your Name"`, or set
`defaults.author` in `spellbook.yaml`.

---

## Format Python

When `validate` reports Python content is not formatted as the pipeline
expects:

```bash
python spellbook.py format MyNewPack -c my-content/spellbook.yaml
```

Do not run plain `ruff format` instead. It uses ruff's default line length of
88 where the pipeline configuration uses 130, so it splits lines `validate`
had already accepted and the pack ends up further from passing.

It changes only the formatting of a pack's Python files, and runs only when
you invoke it -- lint findings are left for you, since fixing those is a
judgement call.

---

## Build

Building creates a distributable zip file in the artefacts directory:

```bash
python spellbook.py build MyNewPack -c my-content/spellbook.yaml
```

To build all packs:

```bash
python spellbook.py build --all -c my-content/spellbook.yaml
```

If no packs are discovered, `build --all` and `validate-all` exit with a
grepable `[ERROR]` rather than reporting success. This is deliberate: in CI a
missing volume mount would otherwise produce a green pipeline and an empty
release. SamplePack is excluded from discovery; build it directly by name. An
instance holding only SamplePack, as `init` leaves it, gets an `[INFO]` and exit
0 instead, so the CI files `init` writes pass until the first pack is created.

The zip files appear in my-content/artifacts/:

```
my-content/
+-- artifacts/
    +-- MyNewPack-v1.0.0.zip
    +-- SamplePack-v1.0.0.zip
```

---

## Upload

Upload your pack directly to Cortex Platform using the API.

First, set the required environment variables:

```bash
export DEMISTO_BASE_URL="https://your-cortex-instance.xdr.paloaltonetworks.com"
export DEMISTO_API_KEY="your-api-key"
export XSIAM_AUTH_ID="your-auth-id"
```

Then upload:

```bash
# Upload to Cortex Platform
python spellbook.py upload MyNewPack --platform -c my-content/spellbook.yaml

# With neither --platform nor --xsiam, upload goes to Cortex Platform as
# --platform does, and says so in an [INFO] line
python spellbook.py upload MyNewPack -c my-content/spellbook.yaml

# Upload with insecure connection (skip certificate validation)
# A grepable [WARN] Certificate validation: disabled (--insecure) line is
# emitted to stdout so CI logs make the condition explicit.
python spellbook.py upload MyNewPack --platform --insecure -c my-content/spellbook.yaml

# Legacy XSIAM upload (use only for tenants not yet on Cortex Platform;
# silently drops Jobs and other Platform-only content types)
python spellbook.py upload MyNewPack --xsiam -c my-content/spellbook.yaml
```

demisto-sdk's own default is the XSOAR marketplace, which leaves every modelling, parsing and correlation rule out of the upload, so an upload with no flag no longer goes there. `XSIAM_AUTH_ID` is required either way.

As with every other command, `-c my-content/spellbook.yaml` names the content's configuration, and with it the packs directory the pack is looked for in. The pack can also be given as a path, `my-content/Packs/MyNewPack`, with the same `-c`. Without it, `upload` looks for `Packs/` in the Spellbook directory, refuses the pack as outside the configured packs directory, and names the `-c` to add.

### Upload output

`upload` prints one `Uploading <pack> to <url>...` line, then demisto-sdk's own output without the lines that only report progress: its own uploading line, the temporary copy of the pack it zipped, the landing-page notice every repository other than demisto/content gets, the missing-remote notice, and the note that a prompt script is left out of the pack's metadata listing, which reads as if the script were not uploaded, though it is. Upload results, failures, validation findings and questions are always shown. Every line, shown or not, is written to `logs/upload-<pack>/console.log` in the configured artefacts directory, next to demisto-sdk's own debug log; each upload of the pack replaces them, and a failed upload names the folder. If the folder cannot be created (a read-only `artifacts/`, say), a `[WARN]` says so, every line is shown instead and none is kept, and a failure is still explained. To see every line on the console as well, add `--verbose` (or `-v`), or set `SPELLBOOK_VERBOSE=1`:

```bash
python spellbook.py upload MyNewPack --platform --verbose -c my-content/spellbook.yaml
```

Validation warnings are counted in one line instead of being printed again, since `validate` and `build` have shown them already:

```text
[WARN] MyNewPack: 1 validation warning (parentheses_in_correlation_name); run: spellbook validate MyNewPack -c my-content/spellbook.yaml for details
```

From the source tree, `spellbook validate` is `python spellbook.py validate`; the line repeats the `-c` the upload was given.

Validation errors are always printed in full, and `--verbose` prints the warnings in full as well.

### Before the upload

`upload` checks two things before it contacts the tenant, with or without `--skip-validation`, because both are about what is uploaded rather than whether the content is valid:

- A pack without `README.md` is refused with an `[ERROR]` (rule `missing_pack_readme`) and exit code 1: demisto-sdk copies the file into the uploaded pack and fails every upload without it. A pack without `.pack-ignore` or `.secrets-ignore` gets one `[WARN]` naming them (rule `missing_pack_files`), and the upload goes ahead. demisto-sdk's PA128 fails `validate` and `build` until all three exist. Empty files are enough; `.pack-ignore` and `.secrets-ignore` are read by demisto-sdk and are not uploaded. A `pack_metadata.json` that is missing, empty, not a JSON object or starts with a UTF-8 byte-order mark is refused the same way (rule `pack_metadata_unreadable`, the finding `validate` gives): demisto-sdk cannot dump such a pack and crashes part-way through the upload.
- Every item the target marketplace will leave out is named (rule `marketplace_drops_item`): an item whose own `marketplaces` list lacks the target, and, in one finding on `pack_metadata.json`, the items that inherit a pack-level list lacking it. demisto-sdk leaves such items out without a message and reports the upload as successful. The usual case is a prompt script marked `[platform]` uploaded with `--xsiam`. A `pack_metadata.json` with no `marketplaces` array, or an empty one, is read as demisto-sdk reads it, as `[xsoar, marketplacev2]`: named under `--platform`, and nothing to report under `--xsiam`. `--strict-marketplace` turns these into errors and refuses the upload before the tenant is contacted.

### When an upload fails

A failed upload ends with `[FAIL] Upload failed`, names the log folder, and exits with demisto-sdk's exit code. Two causes are explained first, because each invites an immediate second upload that does not help:

- `upload_interrupted`: a gateway answered in the tenant's place (`Bad Gateway`, `Service Unavailable` or `Gateway Timeout`), or the connection dropped. The tenant may still be installing the pack, or may never have received it.
- `upload_tenant_busy`: the tenant refused the upload because another install holds its cluster lock (`state must be 'Idle' but it's 'Installing'`). Nothing from this upload was installed.

In both cases, do not re-upload straight away. Check the pack's installed version in the console, wait until no install is in progress, and upload again only if the tenant does not show the version you uploaded. `upload` reads the installed version once and prints it as `[INFO]`; that read cannot show whether an install is still running, and it never turns the failure into a success.

A third cause is named because it reads like a defect in the pack, and may not be one:

- `upload_dry_run_failed`: the tenant refused the upload when its dry run of the install failed, with a bare error code (`Dry Run failed for pack installation, got error (38002)`). Nothing from this upload was installed. The cause is not known: no public reference explains the code, and the same unchanged content has been seen to install on a later attempt, so it can be a passing state of the tenant rather than a defect in the pack. Only that phrase is named; a dry-run refusal that gives some other cause is left as demisto-sdk reported it.

Confirm in the console that the tenant shows no install in progress, then upload once more. If it fails the same way again, treat it as the tenant refusing this content and look at what changed in the pack since its last good install. No installed version is read after this one: the tenant has answered, and a version it lists would be an earlier install's. The exit code stays non-zero.

Three more are named, so the failure says what happened rather than leaving demisto-sdk's bare report:

- `upload_not_permitted`: the upload itself was refused as `Unauthorized`, after the tenant check read the tenant's version with the same key. The key can read but may not be allowed to install content; give it a role that may, such as Instance Administrator.
- `upload_refused_by_page`: the upload was refused with a page rather than the tenant's API answer, usually a firewall's or proxy's HTML. The finding quotes the page's words. demisto-sdk cannot read such an answer and stops with a traceback, which is kept in the log rather than shown.
- `upload_tenant_unreachable`: demisto-sdk could not reach the tenant moments after the tenant check did. Nothing was uploaded; upload again in a minute.

A cluster-lock refusal answered with HTTP 403 is quoted without demisto-sdk's generic "Try checking your API key configuration.", which there points the wrong way.

An upload stopped with Ctrl-C ends `[FAIL] Upload stopped (Ctrl-C)`, and one stopped with a SIGTERM, as a CI job's cancellation sends, ends `[FAIL] Upload stopped (SIGTERM)` (`docker stop` in the image): the pack may already have been sent, so check its installed version in the console before uploading again.

---

## Version Management

Spellbook provides commands for managing pack versions.

Show current version information:

```bash
python spellbook.py version MyNewPack -c my-content/spellbook.yaml
```

Set a specific version:

```bash
python spellbook.py set-version MyNewPack 2.0.0 -c my-content/spellbook.yaml

# Set version and create Git tag (stages all pack files)
python spellbook.py set-version MyNewPack 2.0.0 --tag -m "What changed in 2.0.0" -c my-content/spellbook.yaml
```

Bump version automatically:

```bash
# Bump revision (1.0.0 -> 1.0.1) - default behaviour
python spellbook.py bump-version MyNewPack -c my-content/spellbook.yaml

# Bump revision explicitly (1.0.0 -> 1.0.1)
python spellbook.py bump-version MyNewPack --revision -c my-content/spellbook.yaml

# Bump minor version (1.0.0 -> 1.1.0)
python spellbook.py bump-version MyNewPack --minor -c my-content/spellbook.yaml

# Bump major version (1.0.0 -> 2.0.0)
python spellbook.py bump-version MyNewPack --major -c my-content/spellbook.yaml

# Bump version and create a Git tag
python spellbook.py bump-version MyNewPack --tag -m "Fix the widget parser" -c my-content/spellbook.yaml

# Bump version with custom commit message (for CI/CD integration)
python spellbook.py bump-version MyNewPack --tag -m "Closes #123" -c my-content/spellbook.yaml
```

`--tag` commits the release note as it stands, so give the note with `-m`, which also becomes the commit message and the README history entry, or write `ReleaseNotes/<version>.md` first. Without either, Spellbook refuses rather than tag the placeholder note, and it refuses a tag that already exists, both before writing anything.

---

## Harmless Warnings

The following warnings can be safely ignored during normal operation:

[INFO] "Could not get repository properties: Remote named 'origin' didn't exist"

demisto-sdk prints this, several times per pack, when your content repository is a local-only Git repository with no remote configured. It is expected behaviour for local-only development and does not affect building or validation, so `validate`, `validate-all`, `build` and `upload` leave it out of what they show; `--verbose` (or `SPELLBOOK_VERBOSE=1`) shows it, and `upload` also keeps it in the upload log. A content directory that is not a Git repository at all does not produce it: the temporary repository Spellbook creates there is given a placeholder remote, `https://spellbook.invalid/local/packs.git`, which is never contacted.

[INFO] "AG100 validation in the pre-commit GitHub Action fails..."

This is informational text about GitHub Actions validation, part of the summary demisto-sdk writes for a demisto/content pull request. It does not indicate an error with your local build process. `validate` and `build` show it only when demisto-sdk reported a failure, or with `--verbose`.

One demisto-sdk warning is hidden rather than left for you to ignore: google-api-core's `FutureWarning` that Google's support for the running Python version ends within a year. It is about the Python that runs demisto-sdk, not your content, and it printed on every validate, build and upload. To see it, set `PYTHONWARNINGS=default` before running Spellbook.

---

## Command Reference

All commands below assume you are in the gocortex-spellbook directory:

| Action | Command |
|--------|---------|
| List packs | python spellbook.py list-packs -c my-content/spellbook.yaml |
| Create pack | python spellbook.py create PackName -c my-content/spellbook.yaml |
| Create pack without author image | python spellbook.py create PackName --no-author-image -c my-content/spellbook.yaml |
| Validate pack | python spellbook.py validate PackName -c my-content/spellbook.yaml |
| Validate all | python spellbook.py validate-all -c my-content/spellbook.yaml |
| Validate with demisto-sdk's full output | python spellbook.py validate PackName --verbose -c my-content/spellbook.yaml |
| Format pack Python | python spellbook.py format PackName -c my-content/spellbook.yaml |
| Build pack | python spellbook.py build PackName -c my-content/spellbook.yaml |
| Build all | python spellbook.py build --all -c my-content/spellbook.yaml |
| Build without validation | python spellbook.py build --all --no-validate -c my-content/spellbook.yaml |
| Show version | python spellbook.py version PackName -c my-content/spellbook.yaml |
| Set version | python spellbook.py set-version PackName X.Y.Z -c my-content/spellbook.yaml |
| Bump version | python spellbook.py bump-version PackName -c my-content/spellbook.yaml |
| Bump and tag | python spellbook.py bump-version PackName --tag -m "What changed" -c my-content/spellbook.yaml |
| Bump with message | python spellbook.py bump-version PackName --tag -m "Closes #123" -c my-content/spellbook.yaml |
| Upload pack (to Cortex Platform) | python spellbook.py upload PackName --platform -c my-content/spellbook.yaml |
| Upload to XSIAM (legacy) | python spellbook.py upload PackName --xsiam -c my-content/spellbook.yaml |
| Upload without validation | python spellbook.py upload PackName --platform --skip-validation -c my-content/spellbook.yaml |
| Upload with demisto-sdk's full output | python spellbook.py upload PackName --platform --verbose -c my-content/spellbook.yaml |
| Import correlations | cat rules.json \| python spellbook.py summon correlation PackName -c my-content/spellbook.yaml |
| Place an authored correlation rule | cat MyRule.yml \| python spellbook.py summon correlation PackName -c my-content/spellbook.yaml |
| Import data model rule | cat rule.xif \| python spellbook.py summon datamodel PackName -c my-content/spellbook.yaml |
| Import parsing rule | cat rule.xif \| python spellbook.py summon parsing PackName -c my-content/spellbook.yaml |
| Create prompt script | cat prompt.txt \| python spellbook.py summon prompt PackName --name ScriptName -c my-content/spellbook.yaml |
| Generate from template | python spellbook.py summon template intel_retrohunt PackName --set KEY=VALUE -c my-content/spellbook.yaml |
| List templates | python spellbook.py summon template --list -c my-content/spellbook.yaml |
| Check environment | python spellbook.py check-init -c my-content/spellbook.yaml |
| List instances | python spellbook.py list-instances |
| Preview identity sync | python spellbook.py sync-defaults --all -c my-content/spellbook.yaml |
| Apply identity sync | python spellbook.py sync-defaults --all --apply -c my-content/spellbook.yaml |
| Rename content | python spellbook.py rename-content PackName (temporarily disabled - refuses and prints manual steps) |

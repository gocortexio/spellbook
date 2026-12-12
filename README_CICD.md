# GoCortex Spellbook - CI/CD Workflow

GoCortex Spellbook is a toolset for building, validating, and packaging Cortex Platform content packs. It solves the problem of creating compliant content packs without needing to understand the intricacies of the demisto-sdk and Cortex Platform schema requirements.

This guide walks you through setting up automated builds and validation using GitHub Actions or GitLab CI/CD. Both platforms are supported and can coexist in the same repository.

---

## Prerequisites

- Docker installed locally (for testing)
- GitHub or GitLab repository for your content
- Access to a container registry (GitHub Container Registry, Docker Hub, or similar)

---

## Spellbook Docker Image

The official Spellbook Docker image is published to GitHub Container Registry:

```bash
docker pull ghcr.io/gocortexio/spellbook:latest
```

`:latest` does not say which build you got. `spellbook --version` reports the
commit an image was built from, so it can confirm what you are actually
running: an image published by CI prints `1.27.0 (<commit>)`, while one built
locally with `docker build` prints `1.27.0 (local build, unstamped)`. Images
published before 1.24.0 predate the build stamp and report a bare version with
no identifier, so match the image ID to tell those apart. The stamp cannot
distinguish two local builds from each other: every local build is unstamped.

This image is used by the CI/CD workflows and is automatically built with each release.

---

## Repository Setup

Create a content instance with CI enabled (this is the default):

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook init my-content --author "Your Organisation"
```

Initialise Git and push to GitHub:

```bash
cd my-content
git init
git branch -M main
git add .
git commit -s -m "Initial commit"
git remote add origin git@github.com:your-org/my-content.git
git push -u origin main
```

The -s flag signs your commit, which is required by some organisations.

---

## Upgrading an Existing Pipeline

If your pipeline pulls `:latest` and your instance predates the v1.23 stream,
your validate job will start failing. Your build job will not: the
scaffolded workflows pass `--no-validate` there, so packaging and publishing
keep working while you catch up.

Four checks were added to `validate` and `validate-all`. In rough order of how
likely they are to bite:

| Check | Who it hits | Fix |
|-------|-------------|-----|
| `CONTRIBUTORS.json` required at each pack root | Every pack created before v1.23 | `echo '["Your Name"]' > Packs/MyPack/CONTRIBUTORS.json` |
| Python formatted to the pipeline's configuration | Packs with Python | `spellbook format MyPack` |
| Python passes ruff at store parity | Packs with Python and lint findings | Real work: fix the findings. `format` deliberately does not auto-fix lint |
| Pack unit tests are executed | Packs with `*_test.py` | Real work if they fail. Note `validate` now RUNS your test code, under a conftest that fails a test writing to stdout or stderr |

A pack with no Python is unaffected by the last three, so a rules-only pack
usually needs only the `CONTRIBUTORS.json` line.

Later releases added more. `validate` now also refuses an empty `categories`,
a correlation drill-down with no pipe stages, licence codes such as `C1` in an
integration's `supportedModules`, and several
demisto-sdk validators the default configuration never selected (`ST111`,
`BA133`, `IN169`, `MR108` among them). From 1.25.11 that includes `IN172`, two
integration commands with the same name, which the server refuses to install,
and `RM103`, a README beside a prompt-backed (`isllm`) or `isInternal` script,
including a shared `Scripts/README.md` beside flat unified scripts. Neither can
be ignored in `.pack-ignore`. It also warns, without failing the job, when
the current release note's headers would fail the store once the pack is
merged, when a prompt-backed script (`isllm: true`) is not platform-only, and
when an integration's README does not name every command it declares - most
often an event collector's `-get-events` - which the store has always
rejected (RM110) but demisto-sdk only checks on files git reports as changed.
Each finding prints what is wrong, why it matters and the edit that fixes it,
so the output tells you what to do rather than only what it saw.

`CONTRIBUTORS.json` no longer needs the manual line above. Set the identity
values once in `spellbook.yaml` and carry them into existing packs:

```bash
# report what would change, write nothing
spellbook sync-defaults --all

# make the changes
spellbook sync-defaults --all --apply
```

Run it by hand and commit the result. It is NOT a pipeline step: it writes to
pack metadata, and a CI job that rewrites content on every run is a job that
will eventually rewrite something you did not intend.

To stage the upgrade, drop `validate-all` from the pipeline temporarily, or
pin the image to a specific tag rather than `:latest` until the packs are
fixed:

```yaml
image: ghcr.io/gocortexio/spellbook:1.23.0
```

Pinning is the safer default for a pipeline in general: `:latest` means a
Spellbook release can change what your pipeline accepts without you changing
anything.

---

## GitHub Actions Workflows

Your instance includes two workflow files in .github/workflows/:

- conjure.yml - Builds packs when tags are pushed
- validate.yml - Validates packs on pull requests and pushes to main

These workflows are pre-configured to use the official Spellbook image and
track `:latest`. They are NOT pinned - the version shown in the example above is
an illustration of what pinning looks like, not what the scaffold writes.

That matters given the warning in the section above: a `:latest` pipeline starts
failing when new validators land. Pin the tag in your own `conjure.yml`,
`validate.yml` and `.gitlab-ci.yml` if you want the pipeline to change only when
you change it.

---

## Tag and Release Flow

The build workflow triggers when you push a tag matching the pattern PackName-vX.Y.Z.

Create a release tag:

```bash
git tag SamplePack-v1.0.0
git push origin SamplePack-v1.0.0
```

This triggers the build workflow which:

1. Checks out your repository
2. Runs Spellbook to build the pack
3. Uploads the zip file as a build artefact
4. Creates a GitHub release with the zip attached

For subsequent releases, increment the version:

```bash
# Set version, stage all pack files, commit and tag in one command
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook set-version SamplePack 1.1.0 --tag -m "What changed in 1.1.0"

# Push the commit and tag
git push && git push origin SamplePack-v1.1.0
```

---

## Version Bump Commands

Spellbook provides the bump-version command to automatically increment pack versions:

```bash
# Bump revision (1.0.0 -> 1.0.1) - default behaviour
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook bump-version SamplePack

# Bump revision explicitly (1.0.0 -> 1.0.1)
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook bump-version SamplePack --revision

# Bump minor version (1.0.0 -> 1.1.0)
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook bump-version SamplePack --minor

# Bump major version (1.0.0 -> 2.0.0)
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook bump-version SamplePack --major

# Bump version and create a Git tag for CI/CD triggering
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook bump-version SamplePack --tag -m "Fix the widget parser"

# Bump with custom commit message (for auto-closing issues)
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook bump-version SamplePack --tag -m "Closes #123"
```

The --tag flag creates a Git tag in the format PackName-vX.Y.Z which triggers the build workflow automatically. Use --message or -m to specify a custom commit message for CI/CD integration (e.g., auto-closing issues). --tag commits the release note as it stands, so give the note with -m, which also becomes the commit message and the README history entry, or write ReleaseNotes/<version>.md first. Without either, Spellbook refuses rather than tag the placeholder note, and it refuses a tag that already exists, both before writing anything. Mounting your git config allows the container to use your Git identity for commits and tags.

---

## GitLab CI/CD Pipelines

Your instance also includes a .gitlab-ci.yml file for GitLab CI/CD. This provides equivalent functionality to the GitHub Actions workflows.

### Pipeline Stages

The GitLab pipeline has three stages:

1. validate - Runs on merge requests and pushes to main/master when Packs/ changes
2. build - Runs when tags matching *-v* are pushed or on manual trigger
3. release - Creates a GitLab release with artefacts attached

### GitLab Variables

The pipeline uses these predefined GitLab CI/CD variables:

- CI_PROJECT_DIR - The directory where the repository is cloned
- CI_COMMIT_TAG - The tag name when a tag is pushed
- CI_MERGE_REQUEST_ID - Set when running on a merge request
- CI_COMMIT_BRANCH - The branch name
- CI_PIPELINE_SOURCE - How the pipeline was triggered (push, web, etc.)

### Manual Pipeline Trigger

To manually trigger a build in GitLab:

1. Go to CI/CD > Pipelines in your project
2. Click "Run pipeline"
3. Select the branch or tag to build
4. Click "Run pipeline"

### GitLab Container Registry

To use GitLab Container Registry instead of GitHub Container Registry, update the image reference in .gitlab-ci.yml:

```yaml
ghcr.io/gocortexio/spellbook:1.23.0
```

Replace with your own registry if you host a copy of the Spellbook image.

### Docker-in-Docker Requirements

The GitLab pipeline uses Docker-in-Docker (dind) to run containers. Your GitLab Runner must be configured with:

- Docker executor
- Privileged mode enabled

If your runner does not support privileged mode, consider using a shell executor or Kubernetes executor with appropriate permissions.

---

## Uploading Packs to Cortex Platform

Spellbook can upload content packs directly to your Cortex Platform instance using the upload command.

### Required Environment Variables

The upload command requires credentials to authenticate with your Cortex instance:

- DEMISTO_BASE_URL - Your Cortex Platform instance URL
- DEMISTO_API_KEY - API key with Instance Administrator role
- XSIAM_AUTH_ID - Authentication ID (required for Cortex Platform and XSIAM)

### Upload Examples

Upload to Cortex Platform:

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  -e DEMISTO_BASE_URL="https://your-instance.xdr.paloaltonetworks.com" \
  -e DEMISTO_API_KEY="your-api-key" \
  -e XSIAM_AUTH_ID="your-auth-id" \
  ghcr.io/gocortexio/spellbook upload Packs/SamplePack --platform
```

Upload with insecure connection (skip certificate validation):

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  -e DEMISTO_BASE_URL="https://your-instance.xdr.paloaltonetworks.com" \
  -e DEMISTO_API_KEY="your-api-key" \
  -e XSIAM_AUTH_ID="your-auth-id" \
  ghcr.io/gocortexio/spellbook upload Packs/SamplePack --platform --insecure
```

With neither `--platform` nor `--xsiam`, `upload` uploads to Cortex Platform as `--platform` does, and says so in an `[INFO]` line. demisto-sdk's own default is the XSOAR marketplace, which leaves every modelling, parsing and correlation rule out of the upload, so an upload with no flag no longer goes there.

### Using an Environment File

To avoid typing credentials each time, store them in a .env file:

```bash
# .env (this file is automatically excluded from Git)
DEMISTO_BASE_URL=https://your-instance.xdr.paloaltonetworks.com
DEMISTO_API_KEY=your-api-key
XSIAM_AUTH_ID=your-auth-id
```

Then use --env-file to load the credentials:

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  --env-file .env \
  ghcr.io/gocortexio/spellbook upload Packs/SamplePack --platform
```

The .env file is included in .gitignore by default to prevent accidental commits of credentials.

### Upload Options

- --platform - Upload to a Cortex Platform tenant (recommended, and the default when neither flag is given; requires XSIAM_AUTH_ID)
- --xsiam - Legacy XSIAM upload flag (requires XSIAM_AUTH_ID). Note: silently drops Jobs and other Platform-only content types; prefer --platform.
- --insecure - Skip SSL certificate verification
- --skip-validation - Skip pack validation before upload. The pre-flight checks below still run
- --strict-marketplace - Treat the marketplace pre-flight findings - the pack's `marketplaces` array against the target, and every item the target would leave out - as errors that refuse the upload, rather than warnings
- --verbose, -v - Show demisto-sdk's whole output, including the progress lines upload otherwise leaves out, and every validation warning in full instead of one counted line (also `-e SPELLBOOK_VERBOSE=1`)

### Upload output

`upload` prints one `Uploading <pack> to <url>...` line, then demisto-sdk's own output without the lines that only report progress: its own uploading line, the temporary copy of the pack it zipped, the landing-page notice every repository other than demisto/content gets, the missing-remote notice, and the note that a prompt script is left out of the pack's metadata listing, which reads as if the script were not uploaded, though it is. Upload results, failures, validation findings and questions are always shown. Every line, shown or not, is written to `artifacts/logs/upload-<pack>/console.log`, next to demisto-sdk's own debug log; each upload of the pack replaces them, and a failed upload names the folder. If the folder cannot be created (a read-only `artifacts/`, say), a `[WARN]` says so, every line is shown instead and none is kept, and a failure is still explained. In CI the folder survives the container only if `artifacts` is mounted; on a failed upload, keep it as a job artefact or re-run with `-e SPELLBOOK_VERBOSE=1` to put everything in the job log.

Validation warnings are counted in one grepable line instead of being printed again, `[WARN] <pack>: N validation warnings (<rules>); run: spellbook validate <pack> for details` (with `-c <config>` after the pack when upload was given one); a CI job that runs `validate` before `upload` already has them in full. Validation errors are always printed in full.

### When an upload fails

A failed upload ends with `[FAIL] Upload failed`, names the log folder, and exits with demisto-sdk's exit code, so the job fails. Two causes are explained first with a finding, because a job retried at once does not help either:

- `upload_interrupted`: a gateway answered in the tenant's place (`Bad Gateway`, `Service Unavailable` or `Gateway Timeout`), or the connection dropped. The tenant may still be installing the pack, or may never have received it.
- `upload_tenant_busy`: the tenant refused the upload because another install holds its cluster lock (`state must be 'Idle' but it's 'Installing'`). Nothing from this upload was installed.

Do not re-run the upload straight away. Check the pack's installed version in the console, wait until no install is in progress, and upload again only if the tenant does not show the version you uploaded. `upload` reads the installed version once and prints it as `[INFO]`; that read cannot show whether an install is still running, and it never changes the exit code.

A third cause is named because it reads like a defect in the pack, and may not be one:

- `upload_dry_run_failed`: the tenant refused the upload when its dry run of the install failed, with a bare error code (`Dry Run failed for pack installation, got error (38002)`). Nothing from this upload was installed. The cause is not known: no public reference explains the code, and the same unchanged content has been seen to install on a later attempt, so it can be a passing state of the tenant rather than a defect in the pack. Only that phrase is named; a dry-run refusal that gives some other cause is left as demisto-sdk reported it.

Confirm in the console that the tenant shows no install in progress, then re-run the upload once. If it fails the same way again, treat it as the tenant refusing this content and look at what changed in the pack since its last good install. No installed version is read after this one: the tenant has answered, and a version it lists would be an earlier install's. The job still fails.

Three more are named, so the failure says what happened rather than leaving demisto-sdk's bare report:

- `upload_not_permitted`: the upload itself was refused as `Unauthorized`, after the tenant check read the tenant's version with the same key. The key can read but may not be allowed to install content; give it a role that may, such as Instance Administrator.
- `upload_refused_by_page`: the upload was refused with a page rather than the tenant's API answer, usually a firewall's or proxy's HTML. The finding quotes the page's words. demisto-sdk cannot read such an answer and stops with a traceback, which is kept in the log rather than shown.
- `upload_tenant_unreachable`: demisto-sdk could not reach the tenant moments after the tenant check did. Nothing was uploaded; upload again in a minute.

A cluster-lock refusal answered with HTTP 403 is quoted without demisto-sdk's generic "Try checking your API key configuration.", which there points the wrong way.

An upload stopped with Ctrl-C ends `[FAIL] Upload stopped (Ctrl-C)`, and one stopped with `docker stop` (which a CI job's cancellation also sends) ends `[FAIL] Upload stopped (docker stop)`: the pack may already have been sent, so check its installed version in the console before uploading again.

### Pre-flight checks

Before contacting the tenant, `spellbook upload` runs two checks, with or without `--skip-validation`, because both are about what is uploaded rather than whether the content is valid.

The marketplace check compares the target against the pack's `pack_metadata.json` `marketplaces` array and emits a grepable `[WARN]` if they do not line up:

- `--platform` (or no flag) expects `"platform"` to be present.
- `--xsiam` expects `"marketplacev2"` to be present.

A missing or empty array is read as demisto-sdk reads it, as its default `[xsoar, marketplacev2]`, so it is reported under `--platform` and not under `--xsiam`.

It then names every item the target will leave out (rule `marketplace_drops_item`): an item whose own `marketplaces` list lacks the target, and, in one finding on `pack_metadata.json`, the items that inherit a pack-level list lacking it. demisto-sdk leaves such items out without a message and reports the upload as successful; the usual case is a prompt script marked `[platform]` uploaded with `--xsiam`. Newly scaffolded packs already include `"platform"`, so the pack-level check mostly affects pre-existing packs. Pass `--strict-marketplace` to make every marketplace finding an error that refuses the upload before the tenant is contacted.

The pack-file check refuses a pack without `README.md` with an `[ERROR]` (rule `missing_pack_readme`) and exit code 1, so the job fails before the tenant is contacted: demisto-sdk copies the file into the uploaded pack and fails every upload without it. It gives one `[WARN]` naming `.pack-ignore` or `.secrets-ignore` if the pack lacks either (rule `missing_pack_files`), and the upload goes ahead. demisto-sdk's PA128 fails `validate` and `build` until all three exist. Empty files are enough; `.pack-ignore` and `.secrets-ignore` are read by demisto-sdk and are not uploaded. A `pack_metadata.json` that is missing, empty, not a JSON object or starts with a UTF-8 byte-order mark is refused the same way (rule `pack_metadata_unreadable`, the finding `validate` gives): demisto-sdk cannot dump such a pack and crashes part-way through the upload.

---

## Troubleshooting

[ERROR] Workflow fails with "image not found"

The Spellbook Docker image is not accessible to the GitHub Actions runner. Check that:

- The image was pushed to the registry
- The image path in the workflow file matches exactly
- For private registries, the repository has access configured

[ERROR] Workflow fails with "permission denied" on volume mounts

The Spellbook container runs as a non-root user (UID 1000) for security. The GitHub Actions runner uses a different UID (typically 1001), causing permission mismatches when writing to mounted volumes.

The solution is to run the container as the same user as the runner:

```yaml
- name: Build packs
  run: |
    mkdir -p artifacts
    docker run --rm --user $(id -u):$(id -g) \
      -v ${{ github.workspace }}/Packs:/content/Packs \
      -v ${{ github.workspace }}/artifacts:/content/artifacts \
      -v ${{ github.workspace }}/spellbook.yaml:/content/spellbook.yaml \
      ghcr.io/gocortexio/spellbook:1.23.0 \
      build --all --no-validate
```

The --user flag ensures the container process runs with the same UID/GID as the runner, allowing it to write to directories created by the runner. The image has no home directory for that user (HOME is /), so Spellbook gives demisto-sdk a temporary one. The example passes --no-validate. Validation needs a git repository, and with these per-folder mounts Spellbook makes a temporary one in /content, which is the image's own directory and belongs to UID 1000, so the runner's UID cannot write it. To validate in the same step, mount the whole checkout instead (`-v ${{ github.workspace }}:/repo -w /repo`): it has its own .git, and the runner's UID can write it.

Also ensure your workflow uses ${{ github.workspace }} for volume mounts:

```yaml
-v ${{ github.workspace }}/Packs:/content/Packs
```

[ERROR] Build succeeds but release is not created

The release job only runs for tag pushes. Check that:

- Your tag matches the expected pattern (PackName-vX.Y.Z)
- The tag was pushed to origin, not just created locally

[ERROR] Validation fails with "not a git repository"

The checkout step must include fetch-depth: 0 for demisto-sdk to work correctly:

```yaml
- name: Checkout repository
  uses: actions/checkout@v4
  with:
    fetch-depth: 0
```

[WARN] "could not remove the temporary git repository spellbook created for demisto-sdk"

When the content directory is not a Git repository - a job that copies the content rather than checking it out - `validate`, `build` and `upload` create a temporary one for demisto-sdk and remove it however the step ends. One still there after five tries, half a second apart, is named in this warning (`rule: sdk_git_cleanup_failed`, carried by `validate --json`); the step's own result stands. Delete the named `.git` before the next step that runs Spellbook on the same directory, or every later step takes it for the job's repository and reuses its temporary commit.

[INFO] "Could not get repository properties: Remote named 'origin' didn't exist"

This warning can be safely ignored. It appears because demisto-sdk expects a specific Git remote configuration that may differ in CI environments, and `validate`, `validate-all`, `build` and `upload` leave it out of what they show; `-e SPELLBOOK_VERBOSE=1` shows it. When the content directory is not a Git repository, the temporary repository Spellbook creates is given a placeholder remote, `https://spellbook.invalid/local/packs.git`, which is never contacted, so the warning does not appear.

[INFO] The validate step no longer prints demisto-sdk's "Validate summary"

When demisto-sdk passed, `validate`, `validate-all` and `build` leave out the summary it writes for a demisto/content pull request: the AG100 note and the "can be force merged" banner. A failure's summary, which names the failing codes, is still printed whole, and `validate --json` is unchanged; when it names none, as for a `BA102`, the closing line does (`demisto-sdk failed for MyPack on: BA102`). A pack's `.gitkeep` files are now one `[WARN]` finding (`rule: gitkeep_present`) rather than a line each. Add `-e SPELLBOOK_VERBOSE=1` to the `docker run` step to print everything, including the temporary Git repository Spellbook sets up when the content is not a repository.

[INFO] demisto-sdk's Python version warning is missing

Spellbook hides google-api-core's `FutureWarning` that Google's support for the image's Python version ends within a year. It is about the image, not your content. Add `-e PYTHONWARNINGS=default` to the `docker run` step to see it.

[ERROR] Tag push does not trigger the workflow

Check that your tag matches the pattern in conjure.yml:

```yaml
on:
  push:
    tags:
      - '*-v*'
```

Tags must contain "-v" to trigger the workflow (for example, SamplePack-v1.0.0).

---

## Workflow Files Reference

conjure.yml triggers:

- Push of tags matching *-v* pattern
- Manual workflow dispatch with optional pack name

validate.yml triggers:

- Pull requests that modify files in Packs/
- Pushes to main or master branches that modify files in Packs/

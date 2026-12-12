# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: GoCortexIO
"""
Instance Module

Creates and manages user content instances with their own Git structure.
"""

import os
import shutil
from pathlib import Path

import yaml

from .sdk_console import display_path


class InstanceManager:
    """Manages user content instances."""

    DEFAULT_WORKSPACE_NAME = "content"

    def __init__(self, base_path: str = "."):
        """
        Initialise the instance manager.

        Args:
            base_path: Base path where Spellbook is installed.
        """
        self.base_path = Path(base_path)
        self.templates_path = self.base_path / "templates"

    def create_instance(
        self,
        name: str,
        author: str = "",
        description: str = "",
        include_ci: bool = True
    ) -> Path:
        """
        Create a new user instance for content development.

        Args:
            name: Name of the instance folder.
            author: Default author for packs.
            description: Description of the instance.
            include_ci: Whether to include GitHub Actions workflows.

        Returns:
            Path to the created instance.
        """
        instance_path = (self.base_path / name).resolve()
        try:
            instance_path.relative_to(self.base_path.resolve())
        except ValueError:
            raise ValueError(
                f"Instance name '{name}' leaves the current directory: give a "
                f"folder name inside it, such as my-content"
            )

        # init always makes a new folder, so "." - the current directory -
        # is no name for one; it used to be told an instance existed there.
        if instance_path == self.base_path.resolve():
            shown = name or "''"
            raise ValueError(
                f"init {shown} is not supported: init makes a new folder, so "
                f"give it a name, such as my-content"
            )

        if instance_path.exists():
            raise FileExistsError(
                f"{display_path(instance_path)} already exists: init makes a new folder, so "
                f"give a name that is not taken"
            )

        instance_path.mkdir(parents=True)

        self._create_packs_directory(instance_path)

        if include_ci:
            self._create_github_workflows(instance_path)
            self._create_gitlab_workflows(instance_path)

        self._create_spellbook_config(instance_path, author)

        self._create_gitignore(instance_path)

        self._create_readme(instance_path, name, description, include_ci)

        self._create_sample_pack(instance_path, author)

        self._create_templates_directory(instance_path)

        return instance_path

    def _create_packs_directory(self, instance_path: Path) -> None:
        """Create the Packs directory."""
        packs_dir = instance_path / "Packs"
        packs_dir.mkdir()

    def _create_github_workflows(self, instance_path: Path) -> None:
        """Copy GitHub workflow templates to instance."""
        workflows_dir = instance_path / ".github" / "workflows"
        workflows_dir.mkdir(parents=True)

        build_workflow = '''name: Build Content Packs

on:
  push:
    tags:
      - '*-v*'
  workflow_dispatch:
    inputs:
      pack_name:
        description: 'Pack name to build (leave blank for all packs)'
        required: false
        default: ''

jobs:
  build:
    name: Build Pack
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4
        with:
          fetch-depth: 0

      - name: Determine build target
        id: target
        env:
          INPUT_PACK_NAME: ${{ github.event.inputs.pack_name }}
        run: |
          if [ -n "${INPUT_PACK_NAME}" ]; then
            TARGET="${INPUT_PACK_NAME}"
          elif [ "${GITHUB_REF_TYPE}" = "tag" ]; then
            # Tag format is PackName-vX.Y.Z; build only the tagged pack
            TARGET=$(echo "${GITHUB_REF_NAME}" | sed 's/-v[0-9].*$//')
          else
            TARGET="--all"
          fi
          echo "Build target: ${TARGET}"
          echo "target=${TARGET}" >> "${GITHUB_OUTPUT}"

      - name: Build packs
        env:
          BUILD_TARGET: ${{ steps.target.outputs.target }}
        run: |
          mkdir -p artifacts
          docker run --rm --user $(id -u):$(id -g) \\
            -v ${{ github.workspace }}/Packs:/content/Packs \\
            -v ${{ github.workspace }}/artifacts:/content/artifacts \\
            -v ${{ github.workspace }}/spellbook.yaml:/content/spellbook.yaml \\
            ghcr.io/gocortexio/spellbook:latest \\
            build "${BUILD_TARGET}" --no-validate

      - name: Upload artefacts
        uses: actions/upload-artifact@v4
        with:
          name: content-packs
          path: artifacts/*.zip
          retention-days: 30

  release:
    name: Create Release
    needs: build
    runs-on: ubuntu-latest
    if: startsWith(github.ref, 'refs/tags/')
    permissions:
      contents: write
    steps:
      - name: Download artefacts
        uses: actions/download-artifact@v4
        with:
          name: content-packs
          path: release-artifacts

      - name: Create release
        uses: softprops/action-gh-release@v2
        with:
          files: release-artifacts/*.zip
          generate_release_notes: true
        env:
          GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}
'''
        conjure_path = workflows_dir / "conjure.yml"
        with open(conjure_path, "w", encoding="utf-8") as f:
            f.write(build_workflow)

        validate_workflow = '''name: Validate Content Packs

on:
  pull_request:
    paths:
      - 'Packs/**'
  push:
    branches:
      - main
      - master
    paths:
      - 'Packs/**'

jobs:
  validate:
    name: Validate Packs
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Validate packs
        run: |
          docker run --rm \\
            -v ${{ github.workspace }}/Packs:/content/Packs \\
            -v ${{ github.workspace }}/spellbook.yaml:/content/spellbook.yaml \\
            ghcr.io/gocortexio/spellbook:latest \\
            validate-all
'''
        validate_path = workflows_dir / "validate.yml"
        with open(validate_path, "w", encoding="utf-8") as f:
            f.write(validate_workflow)

    def _create_gitlab_workflows(self, instance_path: Path) -> None:
        """Create GitLab CI/CD pipeline configuration."""
        gitlab_ci = '''stages:
  - validate
  - build
  - upload
  - release

variables:
  DOCKER_DRIVER: overlay2

validate_packs:
  stage: validate
  image: docker:25.0
  services:
    - docker:25.0-dind
  rules:
    - if: $CI_MERGE_REQUEST_ID
      changes:
        - Packs/**/*
    - if: $CI_COMMIT_BRANCH =~ /^(main|master)$/
      changes:
        - Packs/**/*
  script:
    - |
      docker run --rm \\
        -v ${CI_PROJECT_DIR}/Packs:/content/Packs \\
        -v ${CI_PROJECT_DIR}/spellbook.yaml:/content/spellbook.yaml \\
        ghcr.io/gocortexio/spellbook:latest \\
        validate-all

build_pack:
  stage: build
  image: docker:25.0
  services:
    - docker:25.0-dind
  rules:
    - if: $CI_COMMIT_TAG =~ /.*-v.*/
  before_script:
    - mkdir -p artifacts
    - chmod 777 artifacts
  script:
    - |
      # Extract pack name and version from tag (e.g., SamplePack-v1.0.3)
      PACK_NAME=$(echo "${CI_COMMIT_TAG}" | sed 's/-v[0-9].*$//')
      PACK_VERSION=$(echo "${CI_COMMIT_TAG}" | sed 's/.*-v//')
      echo "Building pack: ${PACK_NAME} version: ${PACK_VERSION}"
      # Write variables to dotenv file for downstream jobs
      echo "PACK_NAME=${PACK_NAME}" > build.env
      echo "PACK_VERSION=${PACK_VERSION}" >> build.env
      # Build the specific pack
      docker run --rm \\
        -v ${CI_PROJECT_DIR}/Packs:/content/Packs \\
        -v ${CI_PROJECT_DIR}/artifacts:/content/artifacts \\
        -v ${CI_PROJECT_DIR}/spellbook.yaml:/content/spellbook.yaml \\
        ghcr.io/gocortexio/spellbook:latest \\
        build "${PACK_NAME}" --no-validate
      # Verify the zip was created
      ls -la artifacts/
  artifacts:
    paths:
      - artifacts/*.zip
      - build.env
    reports:
      dotenv: build.env
    expire_in: 30 days

upload_to_registry:
  stage: upload
  image: curlimages/curl:latest
  rules:
    - if: $CI_COMMIT_TAG =~ /.*-v.*/
  needs:
    - job: build_pack
      artifacts: true
  script:
    - |
      ZIP_FILE="artifacts/${PACK_NAME}-v${PACK_VERSION}.zip"
      if [ ! -f "${ZIP_FILE}" ]; then
        echo "[ERROR] Expected file not found: ${ZIP_FILE}"
        echo "Available files:"
        ls -la artifacts/
        exit 1
      fi
      echo "Uploading ${ZIP_FILE} to Package Registry..."
      curl --header "JOB-TOKEN: ${CI_JOB_TOKEN}" \\
           --upload-file "${ZIP_FILE}" \\
           "${CI_API_V4_URL}/projects/${CI_PROJECT_ID}/packages/generic/content-packs/${PACK_VERSION}/${PACK_NAME}-v${PACK_VERSION}.zip"

create_release:
  stage: release
  image: registry.gitlab.com/gitlab-org/release-cli:latest
  rules:
    - if: $CI_COMMIT_TAG =~ /.*-v.*/
  needs:
    - job: build_pack
      artifacts: true
    - job: upload_to_registry
  script:
    - echo "Creating release for ${CI_COMMIT_TAG}"
  release:
    tag_name: $CI_COMMIT_TAG
    description: "Release ${CI_COMMIT_TAG}"
    assets:
      links:
        - name: "${PACK_NAME}-v${PACK_VERSION}.zip"
          url: "${CI_API_V4_URL}/projects/${CI_PROJECT_ID}/packages/generic/content-packs/${PACK_VERSION}/${PACK_NAME}-v${PACK_VERSION}.zip"
          link_type: package
'''
        gitlab_ci_path = instance_path / ".gitlab-ci.yml"
        with open(gitlab_ci_path, "w", encoding="utf-8") as f:
            f.write(gitlab_ci)

    def _create_spellbook_config(
        self,
        instance_path: Path,
        author: str
    ) -> None:
        """Create spellbook.yaml configuration file."""
        config = {
            "packs_directory": "Packs",
            "artifacts_directory": "artifacts",
            "defaults": {
                "support": "community",
                "author": author or "Your Organisation",
                "url": "",
                "email": "",
                "categories": [],
                "tags": [],
                "useCases": [],
                "keywords": [],
                "marketplaces": ["xsoar", "marketplacev2", "platform"]
            },
            "exclude_packs": [],
            "validation": {
                "enabled": True
            },
            "packaging": {
                "create_zip": True
            }
        }

        config_path = instance_path / "spellbook.yaml"
        with open(config_path, "w", encoding="utf-8") as f:
            yaml.dump(config, f, default_flow_style=False, sort_keys=False)

    def _create_gitignore(self, instance_path: Path) -> None:
        """Create .gitignore for the instance."""
        gitignore_content = '''# Build artefacts
artifacts/
*.zip

# Secrets and credentials (never commit these)
*.env
.env.*
*.key
*.pem
*.p12
*.pfx

# Python
__pycache__/
*.py[cod]
*.so
.venv/
venv/

# IDE
.idea/
.vscode/
*.swp
*.sublime-project
*.sublime-workspace

# OS
.DS_Store
Thumbs.db
Desktop.ini

# Demisto SDK
.demisto-sdk-conf
CommonServerPython/
CommonServerUserPython/
demistomock.py

# Testing
.pytest_cache/
.coverage
htmlcov/

# Logs
*.log
'''
        gitignore_path = instance_path / ".gitignore"
        with open(gitignore_path, "w", encoding="utf-8") as f:
            f.write(gitignore_content)

    def _create_readme(
        self,
        instance_path: Path,
        name: str,
        description: str,
        include_ci: bool = True
    ) -> None:
        """Create README.md for the instance."""
        ci_structure = """|-- .github/workflows/      # CI/CD pipelines
""" if include_ci else ""

        ci_section = """
## GitHub Actions

This repository includes GitHub Actions workflows for automated builds and validation.

Before using the workflows, update the Docker image reference in `.github/workflows/conjure.yml`
and `.github/workflows/validate.yml` to point to your published Spellbook image.

### Version Tagging

Create Git tags to trigger releases:

```bash
git tag PackName-v1.0.0
git push origin PackName-v1.0.0
```
""" if include_ci else ""

        readme_content = f'''# {name}

{description or "Cortex Platform content packs repository."}

## Overview

This repository contains Cortex Platform content packs built using GoCortex Spellbook.

## Structure

```
{name}/
|-- Packs/                  # Content packs
|   +-- SamplePack/         # Starter pack with examples
|       |-- pack_metadata.json
|       |-- README.md
|       |-- CorrelationRules/
|       |-- ParsingRules/
|       |-- ModelingRules/
|       |-- XSIAMDashboards/
|       +-- ReleaseNotes/
{ci_structure}|-- artifacts/              # Built pack zip files
+-- spellbook.yaml          # Build configuration
```

## Building Packs

Build packs locally using Docker. The built zip files appear in the `artifacts/` directory.

```bash
# Build all packs (run from this directory)
docker run --rm -v "$PWD":/content \\
  ghcr.io/gocortexio/spellbook build --all

# Build a specific pack
docker run --rm -v "$PWD":/content \\
  ghcr.io/gocortexio/spellbook build SamplePack

# The zip files are created in artifacts/
ls artifacts/
```

SamplePack is example content. It is excluded from build --all, validate-all,
and list-packs discovery, but can be built or validated directly by name as
shown above.

## Creating a New Pack

```bash
docker run --rm -v "$PWD":/content \\
  ghcr.io/gocortexio/spellbook create MyNewPack --description "My new pack"
```

## Validating Packs

```bash
# Validate all packs
docker run --rm -v "$PWD":/content \\
  ghcr.io/gocortexio/spellbook validate-all

# Validate a specific pack
docker run --rm -v "$PWD":/content \\
  ghcr.io/gocortexio/spellbook validate SamplePack
```
{ci_section}
## Uploading to Cortex Platform

Upload packs directly to your Cortex Platform tenant. Set the environment variables first,
then pass them through to Docker:

```bash
export DEMISTO_BASE_URL="https://your-instance.xdr.paloaltonetworks.com"
export DEMISTO_API_KEY="your-api-key"
export XSIAM_AUTH_ID="your-auth-id"

docker run --rm -v "$PWD":/content \\
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \\
  -e DEMISTO_BASE_URL \\
  -e DEMISTO_API_KEY \\
  -e XSIAM_AUTH_ID \\
  ghcr.io/gocortexio/spellbook upload Packs/SamplePack --platform
```

## References

- Cortex Platform Content Pack Format: https://xsoar.pan.dev/docs/packs/packs-format
'''
        readme_path = instance_path / "README.md"
        with open(readme_path, "w", encoding="utf-8") as f:
            f.write(readme_content)

    def _create_sample_pack(self, instance_path: Path, author: str = "") -> None:
        """Create a sample pack in the instance."""
        from .pack_template import PackTemplate

        packs_dir = instance_path / "Packs"

        template = PackTemplate.__new__(PackTemplate)
        template.config = {}
        template.packs_dir = packs_dir
        template.defaults = {
            "support": "community",
            "author": author or "Your Organisation",
            "url": "",
            "email": "",
            # Example content, so it is given the category its parsing,
            # modelling and correlation rules belong in: with none, the
            # instance README's own "validate SamplePack" failed.
            "categories": ["Analytics & SIEM"],
            "tags": [],
            "useCases": [],
            "keywords": [],
            "marketplaces": ["xsoar", "marketplacev2", "platform"]
        }

        pack_path = template.create_pack(
            "SamplePack",
            "A sample content pack to get you started.",
            create_directories=None
        )

        template.create_xsiam_content(pack_path, "SamplePack")

        # A .gitkeep only holds an otherwise empty folder, and validate's
        # gitkeep_present says to delete it once the folder has content, so
        # the folders the sample fills do not keep theirs.
        for gitkeep in pack_path.glob("*/.gitkeep"):
            if any(entry.name != ".gitkeep" for entry in gitkeep.parent.iterdir()):
                gitkeep.unlink()

    def _create_templates_directory(self, instance_path: Path) -> None:
        """Copy built-in templates to the instance templates directory."""
        from .template_renderer import copy_builtin_templates

        templates_dir = instance_path / "templates"
        copy_builtin_templates(templates_dir)

    def list_instances(self) -> list:
        """
        List all instances in the base path.

        Returns:
            List of instance names.
        """
        instances = []
        for item in self.base_path.iterdir():
            if item.is_dir():
                if (item / "spellbook.yaml").exists():
                    if (item / "Packs").exists():
                        instances.append(item.name)
        return instances

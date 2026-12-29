#!/usr/bin/env bash
#
# pull-releases.sh — fetch the latest release artifacts for all capp projects.
#
# For each project this resolves the latest GitHub release tag, then pulls
# and saves its container image(s), Helm chart(s), release notes, and source code
# tarball. It also pulls the cappctl image and downloads the cappctl CLI
# binaries (both published as part of the capp-backend release), and downloads
# the studio SDK npm package (@dana-team/sdk, published with each studio
# release). Finally, the whole output directory is packed into a single zip file
# next to it (<output-dir>.zip).
#
# Usage:
#   ./pull-releases.sh [-o|--output-dir DIR] [-e|--engine docker|podman]
#                      [-p|--projects NAME[,NAME...]]
#
# By default every project is pulled. Use --projects to pull only some, e.g.:
#   ./pull-releases.sh --projects capp-backend,capp-mcp
#
# Requires: curl, docker or podman, helm, jq, zip
#
# The container engine defaults to $CONTAINER_ENGINE if set, otherwise docker
# if it is installed, otherwise podman.
#
# Uses the unauthenticated GitHub REST API (60 req/hr limit). Set GITHUB_TOKEN
# to raise that limit if needed.

set -euo pipefail

OUTPUT_DIR="./capp-releases"
ENGINE="${CONTAINER_ENGINE:-}"

# capp-mcp and cappctl are versioned and released as part of capp-backend.
ALL_PROJECTS=(
  capp-backend
  capp-mcp
  cappctl
  capp-frontend
  container-app-operator
  image-builder-operator
  capp-monitoring
  studio
)
# Projects chosen with --projects; empty means all of them.
SELECTED_PROJECTS=()

usage() {
  cat <<EOF
Usage: $(basename "$0") [-o|--output-dir DIR] [-e|--engine docker|podman]
       [-p|--projects NAME[,NAME...]]

Pulls the latest container images, Helm charts, release notes, source code
tarballs, cappctl CLI binaries, and studio SDK npm package for all capp projects
(capp-backend, capp-mcp, cappctl, capp-frontend, container-app-operator,
image-builder-operator, capp-monitoring, studio),
then packs everything into a single zip file (<output-dir>.zip).

Options:
  -o, --output-dir DIR   Directory to save artifacts into (default: ./capp-releases)
  -e, --engine ENGINE    Container engine to use: docker or podman
                         (default: \$CONTAINER_ENGINE, else docker if
                         installed, else podman)
  -p, --projects NAMES   Comma-separated projects to pull; may be repeated
                         (default: all). capp-mcp and cappctl ship with the
                         capp-backend release, so selecting either also saves
                         the capp-backend release notes and source code.
                         Available: ${ALL_PROJECTS[*]}
  -h, --help              Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -o|--output-dir)
      OUTPUT_DIR="$2"
      shift 2
      ;;
    -e|--engine)
      ENGINE="$2"
      shift 2
      ;;
    -p|--projects)
      if [[ "${2:-}" != *[^\ ,]* ]]; then
        echo "Error: $1 requires a comma-separated list of projects" >&2
        exit 1
      fi
      IFS=', ' read -r -a names <<< "$2"
      SELECTED_PROJECTS+=("${names[@]}")
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage
      exit 1
      ;;
  esac
done

FILTERED=false
if [[ ${#SELECTED_PROJECTS[@]} -gt 0 ]]; then
  FILTERED=true
  for name in "${SELECTED_PROJECTS[@]}"; do
    if [[ -z "$name" || " ${ALL_PROJECTS[*]} " != *" $name "* ]]; then
      echo "Error: unknown project '$name' (available: ${ALL_PROJECTS[*]})" >&2
      exit 1
    fi
  done
else
  SELECTED_PROJECTS=("${ALL_PROJECTS[@]}")
fi

# selected <project>... — succeeds if any of the given projects should be pulled
selected() {
  local name
  for name in "$@"; do
    [[ " ${SELECTED_PROJECTS[*]} " == *" $name "* ]] && return 0
  done
  return 1
}

if [[ -z "$ENGINE" ]]; then
  if command -v docker >/dev/null 2>&1; then
    ENGINE="docker"
  elif command -v podman >/dev/null 2>&1; then
    ENGINE="podman"
  else
    echo "Error: neither 'docker' nor 'podman' found in PATH" >&2
    exit 1
  fi
fi

case "$ENGINE" in
  docker|podman) ;;
  *)
    echo "Error: unsupported container engine '$ENGINE' (use docker or podman)" >&2
    exit 1
    ;;
esac

for cmd in curl "$ENGINE" helm jq zip; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "Error: required command '$cmd' not found in PATH" >&2
    exit 1
  fi
done

GHCR_REGISTRY="ghcr.io/dana-team"
HELM_REGISTRY="oci://ghcr.io/dana-team/helm-charts"
GITHUB_ORG="dana-team"
NPM_REGISTRY="https://registry.npmjs.org"

IMAGES_DIR="$OUTPUT_DIR/images"
HELM_DIR="$OUTPUT_DIR/helm"
CAPPCTL_DIR="$OUTPUT_DIR/cappctl"
NPM_DIR="$OUTPUT_DIR/npm"
NOTES_DIR="$OUTPUT_DIR/release-notes"
SOURCE_DIR="$OUTPUT_DIR/source"
VERSIONS_FILE="$OUTPUT_DIR/versions.txt"

# The zip holds the whole output dir, so leftovers from an earlier run would end
# up in it next to the selected projects.
if [[ "$FILTERED" == true && -d "$OUTPUT_DIR" && -n "$(find "$OUTPUT_DIR" -type f ! -name versions.txt -print -quit)" ]]; then
  echo "WARNING: ${OUTPUT_DIR} already contains files from an earlier run; they will be included in the zip. Use an empty --output-dir to avoid this." >&2
fi

mkdir -p "$IMAGES_DIR" "$HELM_DIR" "$CAPPCTL_DIR" "$NPM_DIR" "$NOTES_DIR" "$SOURCE_DIR"
: > "$VERSIONS_FILE"

log() {
  echo ">> $*"
}

log "Using container engine: ${ENGINE}"
log "Projects: ${SELECTED_PROJECTS[*]}"

# github_api <path> — GET https://api.github.com/<path>, using GITHUB_TOKEN if set
github_api() {
  local path="$1"
  local auth_header=()
  if [[ -n "${GITHUB_TOKEN:-}" ]]; then
    auth_header=(-H "Authorization: Bearer ${GITHUB_TOKEN}")
  fi
  curl -fsSL "${auth_header[@]}" -H "Accept: application/vnd.github+json" "https://api.github.com/${path}"
}

# latest_tag <repo> — prints the latest release tag_name for dana-team/<repo>
latest_tag() {
  local repo="$1"
  local tag
  tag=$(github_api "repos/${GITHUB_ORG}/${repo}/releases/latest" | jq -r '.tag_name // empty')
  if [[ -z "$tag" ]]; then
    echo "Error: could not resolve latest release tag for ${GITHUB_ORG}/${repo}" >&2
    exit 1
  fi
  echo "$tag"
}

# pull_image <image_ref> <name> <tag> — pull with $ENGINE + save to a tar
# (podman saves in docker-archive format so the tar loads with either engine)
pull_image() {
  local image_ref="$1" name="$2" tag="$3"
  log "Pulling image ${image_ref} (${ENGINE})"
  "$ENGINE" pull "$image_ref"
  local out="${IMAGES_DIR}/${name}-${tag}.tar"
  log "Saving image to ${out}"
  if [[ "$ENGINE" == "podman" ]]; then
    # Remove any stale tar first: podman refuses to overwrite in some versions.
    rm -f "$out"
    podman save --format docker-archive -o "$out" "$image_ref"
  else
    docker save "$image_ref" -o "$out"
  fi
}

# pull_chart <chart_name> <tag> — helm pull an OCI chart into HELM_DIR
pull_chart() {
  local chart_name="$1" tag="$2"
  log "Pulling helm chart ${chart_name} (${tag})"
  helm pull "${HELM_REGISTRY}/${chart_name}" --version "$tag" -d "$HELM_DIR"
}

# pull_release_notes <repo> <tag> — save the release notes of dana-team/<repo>@<tag> as markdown
pull_release_notes() {
  local repo="$1" tag="$2"
  local out="${NOTES_DIR}/${repo}-${tag}.md"
  log "Saving ${repo} ${tag} release notes to ${out}"
  github_api "repos/${GITHUB_ORG}/${repo}/releases/tags/${tag}" | jq -r '
    "# \(.name // .tag_name)\n\n" +
    "- Tag: \(.tag_name)\n" +
    "- Published: \(.published_at)\n" +
    "- URL: \(.html_url)\n\n" +
    (if (.body // "") == "" then "_No release notes provided._" else .body end)
  ' > "$out"
}

# pull_source <repo> <tag> — download the source tarball of dana-team/<repo>@<tag>
pull_source() {
  local repo="$1" tag="$2"
  local out="${SOURCE_DIR}/${repo}-${tag}.tar.gz"
  log "Saving ${repo} ${tag} source code to ${out}"
  curl -fsSL -o "$out" "https://github.com/${GITHUB_ORG}/${repo}/archive/refs/tags/${tag}.tar.gz"
}

# pull_npm_package <scope> <name> <version> — download the tarball of <scope>/<name>@<version>
pull_npm_package() {
  local scope="$1" name="$2" version="$3"
  # Same file name "npm pack" would produce.
  local out="${NPM_DIR}/${scope#@}-${name}-${version}.tgz"
  log "Saving npm package ${scope}/${name}@${version} to ${out}"
  curl -fsSL -o "$out" "${NPM_REGISTRY}/${scope}/${name}/-/${name}-${version}.tgz"
}

record_version() {
  echo "$1: $2" >> "$VERSIONS_FILE"
}

# ── capp-backend + capp-mcp + cappctl ────────────────────────────────────────
MISSING_ASSETS=()
if selected capp-backend capp-mcp cappctl; then
  log "Resolving capp-backend latest release..."
  BACKEND_TAG=$(latest_tag "capp-backend")
  record_version "capp-backend" "$BACKEND_TAG"
  log "Latest capp-backend release: ${BACKEND_TAG}"
  pull_release_notes "capp-backend" "$BACKEND_TAG"
  pull_source "capp-backend" "$BACKEND_TAG"

  if selected capp-backend; then
    pull_image "${GHCR_REGISTRY}/capp-backend:${BACKEND_TAG}" "capp-backend" "$BACKEND_TAG"
    pull_chart "capp-backend" "$BACKEND_TAG"
  fi

  if selected capp-mcp; then
    pull_image "${GHCR_REGISTRY}/capp-mcp:${BACKEND_TAG}" "capp-mcp" "$BACKEND_TAG"
    pull_chart "capp-mcp" "$BACKEND_TAG"
  fi

  if selected cappctl; then
    pull_image "${GHCR_REGISTRY}/cappctl:${BACKEND_TAG}" "cappctl" "$BACKEND_TAG"

    log "Downloading cappctl CLI binaries (${BACKEND_TAG})..."
    CAPPCTL_BASE_URL="https://github.com/${GITHUB_ORG}/capp-backend/releases/download/${BACKEND_TAG}"
    for asset in cappctl-linux-amd64 cappctl-windows-amd64.exe; do
      if curl -fsSL -o "${CAPPCTL_DIR}/${asset}" "${CAPPCTL_BASE_URL}/${asset}"; then
        [[ "$asset" == *.exe ]] || chmod +x "${CAPPCTL_DIR}/${asset}"
      else
        rm -f "${CAPPCTL_DIR}/${asset}"
        echo "WARNING: ${asset} is not attached to capp-backend ${BACKEND_TAG} (${CAPPCTL_BASE_URL}/${asset}); skipping" >&2
        MISSING_ASSETS+=("$asset")
      fi
    done
  fi
fi

# ── capp-frontend ─────────────────────────────────────────────────────────────
if selected capp-frontend; then
  log "Resolving capp-frontend latest release..."
  FRONTEND_TAG=$(latest_tag "capp-frontend")
  record_version "capp-frontend" "$FRONTEND_TAG"
  log "Latest capp-frontend release: ${FRONTEND_TAG}"
  pull_release_notes "capp-frontend" "$FRONTEND_TAG"
  pull_source "capp-frontend" "$FRONTEND_TAG"

  pull_image "${GHCR_REGISTRY}/capp-frontend:${FRONTEND_TAG}" "capp-frontend" "$FRONTEND_TAG"
  pull_chart "capp-frontend" "$FRONTEND_TAG"
fi

# ── container-app-operator ───────────────────────────────────────────────────
if selected container-app-operator; then
  log "Resolving container-app-operator latest release..."
  OPERATOR_TAG=$(latest_tag "container-app-operator")
  record_version "container-app-operator" "$OPERATOR_TAG"
  log "Latest container-app-operator release: ${OPERATOR_TAG}"
  pull_release_notes "container-app-operator" "$OPERATOR_TAG"
  pull_source "container-app-operator" "$OPERATOR_TAG"

  pull_image "${GHCR_REGISTRY}/container-app-operator:${OPERATOR_TAG}" "container-app-operator" "$OPERATOR_TAG"
  pull_chart "container-app-operator" "$OPERATOR_TAG"
fi

# ── image-builder-operator ───────────────────────────────────────────────────
if selected image-builder-operator; then
  log "Resolving image-builder-operator latest release..."
  IMAGE_BUILDER_TAG=$(latest_tag "image-builder-operator")
  record_version "image-builder-operator" "$IMAGE_BUILDER_TAG"
  log "Latest image-builder-operator release: ${IMAGE_BUILDER_TAG}"
  pull_release_notes "image-builder-operator" "$IMAGE_BUILDER_TAG"
  pull_source "image-builder-operator" "$IMAGE_BUILDER_TAG"

  pull_image "${GHCR_REGISTRY}/image-builder-operator:${IMAGE_BUILDER_TAG}" "image-builder-operator" "$IMAGE_BUILDER_TAG"
  pull_chart "image-builder-operator" "$IMAGE_BUILDER_TAG"
fi

# ── capp-monitoring ───────────────────────────────────────────────────────────
if selected capp-monitoring; then
  log "Resolving capp-monitoring latest release..."
  MONITORING_TAG=$(latest_tag "capp-monitoring")
  record_version "capp-monitoring" "$MONITORING_TAG"
  log "Latest capp-monitoring release: ${MONITORING_TAG}"
  pull_release_notes "capp-monitoring" "$MONITORING_TAG"
  pull_source "capp-monitoring" "$MONITORING_TAG"

  pull_image "${GHCR_REGISTRY}/capp-benchmark-runner:${MONITORING_TAG}" "capp-benchmark-runner" "$MONITORING_TAG"
  pull_chart "capp-monitoring" "$MONITORING_TAG"
fi

# ── studio + studio-workspace + @dana-team/sdk ───────────────────────────────
if selected studio; then
  log "Resolving studio latest release..."
  STUDIO_TAG=$(latest_tag "studio")
  record_version "studio" "$STUDIO_TAG"
  log "Latest studio release: ${STUDIO_TAG}"
  pull_release_notes "studio" "$STUDIO_TAG"
  pull_source "studio" "$STUDIO_TAG"

  pull_image "${GHCR_REGISTRY}/studio:${STUDIO_TAG}" "studio" "$STUDIO_TAG"
  pull_image "${GHCR_REGISTRY}/studio-workspace:${STUDIO_TAG}" "studio-workspace" "$STUDIO_TAG"
  pull_chart "studio" "$STUDIO_TAG"

  # Each studio release publishes the SDK under its own version (v1.2.3 -> 1.2.3).
  SDK_VERSION="${STUDIO_TAG#v}"
  record_version "@dana-team/sdk" "$SDK_VERSION"
  pull_npm_package "@dana-team" "sdk" "$SDK_VERSION"
fi

# ── zip the whole release ────────────────────────────────────────────────────
# Strip trailing slashes so "dir/" zips as "dir.zip" rather than "dir/.zip".
RELEASE_DIR="${OUTPUT_DIR%/}"
RELEASE_PARENT="$(cd "$(dirname "$RELEASE_DIR")" && pwd)"
RELEASE_NAME="$(basename "$RELEASE_DIR")"
ZIP_FILE="${RELEASE_PARENT}/${RELEASE_NAME}.zip"

log "Zipping ${RELEASE_DIR} into ${ZIP_FILE}"
# Remove any previous zip so stale files from an older run don't linger in it.
rm -f "$ZIP_FILE"
# Zip from the parent dir so the archive has a single top-level folder.
(cd "$RELEASE_PARENT" && zip -r -q "$ZIP_FILE" "$RELEASE_NAME")

log "Done. Artifacts saved under ${OUTPUT_DIR}"
log "Release archive: ${ZIP_FILE}"
log "Resolved versions:"
cat "$VERSIONS_FILE"
if [[ ${#MISSING_ASSETS[@]} -gt 0 ]]; then
  echo "WARNING: missing cappctl binaries for capp-backend ${BACKEND_TAG}: ${MISSING_ASSETS[*]}" >&2
fi

#!/usr/bin/env bash
#
# Release helper functions for per-package versioning.
# Sourced by justfile recipes.
#
# Each package has its own semver version stored in:
#   - package.json  (Node.js packages)
#   - pyproject.toml (Python packages)
#   - VERSION file   (Docker-only packages)
#
# Git tags follow the format: <package>/v<version>
# e.g. app1/v1.14.0, app2/v1.13.1
#
# Compatible with bash 3.2+ (macOS default).
#

# Mind that the order is critical for correct dependency bumping: if package A depends on package B, then A must come after B in the list so that B's version is bumped before A's.
ALL_PACKAGES="ringier-a2a-sdk soffice-worker console-backend voice-agent agent-runner orchestrator-agent embed-sdk console-frontend client-slack client-slack-frontend client-email client-google-chat litellm-proxy mcp-function-runtime tool-gateway"

# Packages that only build Docker images but share another package's version (not independently released)
VIRTUAL_PACKAGES="catalog-worker"

# Non-released shared libraries that are consumed as editable path-dependencies
# (and Docker build-contexts) by released packages. They are never tagged/bumped
# themselves, so the release process must refresh their lockfiles after bumping
# any package they depend on — otherwise their uv.lock pins a stale editable
# version (e.g. ringier-a2a-sdk) and drifts out of sync.
SHARED_LIBS="agent-common object-storage"

# ── Package metadata (case-based, bash 3.2 compatible) ──────────────

pkg_dir() {
  case "$1" in
    agent-runner)            echo "packages/agent-runner" ;;
    orchestrator-agent)      echo "packages/orchestrator-agent" ;;
    console-backend)         echo "packages/console-backend" ;;
    catalog-worker)          echo "packages/console-backend" ;;
    console-frontend)        echo "packages/console-frontend" ;;
    embed-sdk)               echo "packages/embed-sdk" ;;
    ringier-a2a-sdk)         echo "packages/ringier-a2a-sdk" ;;
    agent-common)            echo "packages/agent-common" ;;
    object-storage)          echo "packages/object-storage" ;;
    client-slack)            echo "packages/client-slack" ;;
    client-slack-frontend)   echo "packages/client-slack-frontend" ;;
    client-email)           echo "packages/client-email" ;;
    voice-agent)            echo "packages/voice-agent" ;;
    client-google-chat)      echo "packages/client-google-chat" ;;
    soffice-worker)          echo "packages/soffice-worker" ;;
    litellm-proxy)           echo "packages/litellm-proxy" ;;
    mcp-function-runtime)    echo "packages/mcp-function-runtime" ;;
    tool-gateway)            echo "packages/tool-gateway" ;;
    *) echo "ERROR: Unknown package '$1'" >&2; return 1 ;;
  esac
}

pkg_type() {
  case "$1" in
    console-frontend|client-slack-frontend|client-slack|client-email|client-google-chat|embed-sdk|mcp-function-runtime) echo "node" ;;
    agent-runner|orchestrator-agent|console-backend|catalog-worker|ringier-a2a-sdk|voice-agent|soffice-worker|litellm-proxy|tool-gateway) echo "python" ;;
    *) echo "ERROR: Unknown package '$1'" >&2; return 1 ;;
  esac
}

# Direct source-dependencies of a package (python: the editable entries in its
# pyproject [tool.uv.sources]; node: the npm-workspace members it builds from source).
# Used to make release selection dependency-aware: a consumer must be rebuilt when
# any of its (transitive) editable deps change, because those deps are bundled into
# the consumer's image at build time via --build-context. Keep in sync with the
# `editable = true` entries in each package's pyproject.toml.
pkg_deps() {
  case "$1" in
    agent-common)        echo "ringier-a2a-sdk object-storage" ;;
    console-frontend)    echo "embed-sdk" ;;
    console-backend)     echo "ringier-a2a-sdk object-storage" ;;
    catalog-worker)      echo "ringier-a2a-sdk object-storage" ;;
    voice-agent)         echo "ringier-a2a-sdk" ;;
    tool-gateway)        echo "ringier-a2a-sdk" ;;
    agent-runner)        echo "ringier-a2a-sdk agent-common object-storage" ;;
    orchestrator-agent)  echo "ringier-a2a-sdk agent-common object-storage" ;;
    *) echo "" ;;
  esac
}

# ── Helpers ─────────────────────────────────────────────────────────

# Read version from the appropriate file for a package
get_package_version() {
  local pkg="$1"
  local dir type
  dir="$(pkg_dir "$pkg")"
  type="$(pkg_type "$pkg")"

  case "$type" in
    node)
      node -p "require('./${dir}/package.json').version"
      ;;
    python)
      sed -n 's/^version = "\(.*\)"/\1/p' "${dir}/pyproject.toml"
      ;;
    version)
      tr -d '[:space:]' < "${dir}/VERSION"
      ;;
  esac
}

# Find the latest git tag for a package (e.g. "app1/v1.13.0")
get_last_tag() {
  local pkg="$1"
  git tag -l "${pkg}/v*" --sort=-v:refname | head -1
}

# Recursively collect a package and all its transitive editable deps into the
# space-padded global _SEEN_PKGS (e.g. " agent-runner ringier-a2a-sdk ... ").
_collect_deps() {
  local pkg="$1" dep
  case "$_SEEN_PKGS" in *" $pkg "*) return ;; esac
  _SEEN_PKGS="${_SEEN_PKGS}${pkg} "
  for dep in $(pkg_deps "$pkg"); do
    _collect_deps "$dep"
  done
}

# Directories of a package plus all its transitive editable deps (deduped).
# This is the full set of source that gets bundled into the package's image.
pkg_all_dirs() {
  local pkg="$1" p
  _SEEN_PKGS=" "
  _collect_deps "$pkg"
  local out=""
  for p in $_SEEN_PKGS; do
    out="${out} $(pkg_dir "$p")"
  done
  echo "$out" | tr ' ' '\n' | grep -v '^$' | sort -u | tr '\n' ' '
}

# Check if a package needs a new release since its last tag — true if its own
# directory OR any of its (transitive) editable deps changed. Dependency-aware
# so a dep-only change (e.g. ringier-a2a-sdk) still triggers a rebuild of every
# consumer that bundles it.
has_changes() {
  local pkg="$1"
  local tag
  tag="$(get_last_tag "$pkg")"

  if [[ -z "$tag" ]]; then
    # No tag exists → treat as changed
    echo "true"
    return 0
  fi

  local dirs
  dirs="$(pkg_all_dirs "$pkg")"

  if git diff --quiet "${tag}..HEAD" -- $dirs 2>/dev/null; then
    echo "false"
  else
    echo "true"
  fi
}

# Bump version in the appropriate file(s) for a package
bump_version() {
  local pkg="$1"
  local part="$2"  # major, minor, or patch
  local dir type current_version
  dir="$(pkg_dir "$pkg")"
  type="$(pkg_type "$pkg")"
  current_version="$(get_package_version "$pkg")"

  # Parse semver
  local major minor patch
  IFS='.' read -r major minor patch <<< "$current_version"

  case "$part" in
    major) major=$((major + 1)); minor=0; patch=0 ;;
    minor) minor=$((minor + 1)); patch=0 ;;
    patch) patch=$((patch + 1)) ;;
    *)
      echo "ERROR: Invalid bump part '${part}'. Use major, minor, or patch." >&2
      return 1
      ;;
  esac

  local new_version="${major}.${minor}.${patch}"

  case "$type" in
    node)
      # Update package.json (and package-lock.json if it exists)
      cd "$dir"
      npm version "$new_version" --no-git-tag-version --allow-same-version > /dev/null
      cd - > /dev/null
      ;;
    python)
      sed -i '' "s/^version = \"${current_version}\"/version = \"${new_version}\"/" "${dir}/pyproject.toml"
      # Refresh lockfile to reflect the new version (and any bumped path deps)
      (cd "$dir" && uv lock --quiet)
      ;;
    version)
      echo "$new_version" > "${dir}/VERSION"
      ;;
  esac

  echo "$new_version"
}

# Refresh lockfiles of non-released shared libs so their editable path-dependency
# versions stay in sync after releasing packages they depend on. Harmless no-op
# when nothing changed. Call after all version bumps, before `git add`.
refresh_shared_lockfiles() {
  local lib dir
  for lib in $SHARED_LIBS; do
    dir="packages/${lib}"
    if [[ -f "${dir}/uv.lock" ]]; then
      (cd "$dir" && uv lock --quiet)
    fi
  done
}

# Refresh the root npm-workspace lockfile after a node package bump. The lockfile
# records every workspace member's version, so a bump leaves it stale — and the
# console-frontend image build runs `npm ci`, which refuses a package.json /
# package-lock.json mismatch. Call after all version bumps, before `git add`.
refresh_node_lockfile() {
  [[ -f package-lock.json ]] || return 0
  npm install --package-lock-only --ignore-scripts --no-audit --no-fund --silent
}

# ── npm registry publishing ─────────────────────────────────────────
#
# Packages released to the public npm registry instead of (or as well as) a
# Docker image. Their version is the package.json version bumped above, and the
# per-package publishConfig carries the registry + access.

NPM_PACKAGES="embed-sdk"
NPM_REGISTRY="https://registry.npmjs.org/"

is_npm_package() {
  case " $NPM_PACKAGES " in *" $1 "*) return 0 ;; *) return 1 ;; esac
}

npm_package_name() {
  local dir
  dir="$(pkg_dir "$1")"
  node -p "require('./${dir}/package.json').name"
}

# Fail before anything is committed or tagged: `npm publish` is the one step of a
# release that cannot be rolled back, so missing credentials must stop the run
# while the working tree is still untouched.
require_npm_auth() {
  if npm whoami --registry "$NPM_REGISTRY" >/dev/null 2>&1; then
    return 0
  fi
  echo "❌ Not authenticated against ${NPM_REGISTRY}" >&2
  echo "   Run 'npm login --registry ${NPM_REGISTRY}', or put an automation token in ~/.npmrc:" >&2
  echo "     //registry.npmjs.org/:_authToken=<token>" >&2
  return 1
}

npm_version_published() {
  npm view "${1}@${2}" version --registry "$NPM_REGISTRY" >/dev/null 2>&1
}

# The registry's lifecycle status of one exact version: "validating" while npm
# scans it for malware, "published" once installable. Empty when unknown (no token
# in ~/.npmrc, version not on the registry, offline). Always returns 0 — the
# release's rollback ERR trap must never fire on a status lookup.
npm_version_status() {
  local name="$1" version="$2" token=""
  if [[ -f "${HOME}/.npmrc" ]]; then
    token="$(sed -n 's#^//registry.npmjs.org/:_authToken=##p' "${HOME}/.npmrc" | head -1)" || true
  fi
  [[ -n "$token" ]] || return 0
  curl -fsS --max-time 10 -H "Authorization: Bearer ${token}" \
    "${NPM_REGISTRY}-/package/${name/\//%2f}/version/${version}/status" 2>/dev/null \
    | sed -n 's/.*"status":"\([^"]*\)".*/\1/p' || true
}

# Since 2026-07-28 npm scans every new version for malware before anyone can
# install it: npmjs.com shows "Validating", `npm view` / `npm install` get 404.
# Say so after a publish, so the gap does not read as a failed release.
npm_scan_notice() {
  local pkg="$1" name version status
  name="$(npm_package_name "$pkg")"
  version="$(get_package_version "$pkg")"
  status="$(npm_version_status "$name" "$version")"
  if [[ "$status" == "published" ]]; then
    return 0
  fi
  printf '\033[1;33m⏳ npm is scanning %s@%s for malware%s.\033[0m\n' "$name" "$version" "${status:+ (status: ${status})}"
  echo "   Until the scan ends, npmjs.com shows \"Validating\" and npm view / npm install report 404."
  echo "   It usually takes about 5 minutes, sometimes 15 or more. Do not publish again."
  echo "   Check it with: just npm-status ${pkg}"
}

# Publish one package to the npm registry. Its `prepublishOnly` script rebuilds
# dist, so the tarball always matches the committed source. Already-published
# versions are skipped rather than failed: a re-run of a partly finished release
# must be able to get through.
publish_npm_package() {
  local pkg="$1"
  shift
  local dir name version
  dir="$(pkg_dir "$pkg")"
  name="$(npm_package_name "$pkg")"
  version="$(get_package_version "$pkg")"

  if npm_version_published "$name" "$version"; then
    echo "⏭️  ${name}@${version} is already on the registry — skipping publish"
    return 0
  fi

  (cd "$dir" && npm publish "$@")
}

# Determine bump action (major/minor/patch) from conventional commits since last tag
# Scoped to the package's directory.
get_bump_action() {
  local pkg="$1"
  local tag dir log_range
  tag="$(get_last_tag "$pkg")"
  dir="$(pkg_dir "$pkg")"

  if [[ -n "$tag" ]]; then
    log_range="${tag}..HEAD"
  else
    log_range="HEAD"
  fi

  local commits
  commits="$(git log --pretty=format:'%B' "$log_range" -- "$dir")"

  # BREAKING CHANGE: type(scope)!: or footer BREAKING CHANGE:
  local regex_pattern='^[a-z]+(\([^ ]*\))?!:'
  if echo "$commits" | grep -Eic "$regex_pattern" > /dev/null 2>&1 && [[ $(echo "$commits" | grep -Eic "$regex_pattern") -gt 0 ]]; then
    echo "major"
  elif [[ $(echo "$commits" | grep -c "BREAKING CHANGE:") -gt 0 ]]; then
    echo "major"
  # A here-string, not `echo | grep -q`: grep -q exits at the first match, the echo
  # then dies of SIGPIPE once the log outgrows the pipe buffer (64 KB), and under the
  # callers' `pipefail` the whole test fails, so a feat release came out a patch.
  elif grep -iq "^feat" <<< "$commits"; then
    echo "minor"
  else
    echo "patch"
  fi
}

# Preview bumped version without writing to disk
preview_bump() {
  local pkg="$1"
  local part="$2"
  local current_version
  current_version="$(get_package_version "$pkg")"

  local major minor patch
  IFS='.' read -r major minor patch <<< "$current_version"

  case "$part" in
    major) major=$((major + 1)); minor=0; patch=0 ;;
    minor) minor=$((minor + 1)); patch=0 ;;
    patch) patch=$((patch + 1)) ;;
  esac

  echo "${major}.${minor}.${patch}"
}

# Create a git tag for a package release
tag_package() {
  local pkg="$1"
  local version="$2"
  git tag "${pkg}/v${version}" -m "release: ${pkg}/v${version}"
}

# ── Tmux build-pane helpers ─────────────────────────────────────────
# Show a live tail of build logs in a tmux split pane.
# On success the pane is killed; on failure it stays open.

# Print a one-time hint when running outside tmux.
tmux_tip() {
  if [[ -z "${TMUX:-}" ]]; then
    printf '\033[2m💡 Tip: run inside tmux for a live build-log pane\033[0m\n'
  fi
}

# Open a tmux pane tailing a logfile. Prints the pane ID to stdout.
# Usage: PANE=$(build_pane_start "label" "/path/to/logfile")
build_pane_start() {
  local label="$1" logfile="$2"
  if [[ -z "${TMUX:-}" ]]; then return; fi
  tmux split-window -v -l 15 -d -P -F '#{pane_id}' \
    "printf '\\033[1;36m── %s ──\\033[0m\\n' '${label}'; tail -f '${logfile}'"
}

# Close the tmux pane when the build finishes.
# Usage: build_pane_end "$PANE"
build_pane_end() {
  local pane_id="$1"
  if [[ -z "${TMUX:-}" || -z "$pane_id" ]]; then return; fi
  tmux kill-pane -t "$pane_id" 2>/dev/null || true
}

# Run a command with a tmux log pane (when inside tmux) or tee to stdout (outside tmux).
# Usage: build_with_pane "label" logfile docker buildx build ...
build_with_pane() {
  local label="$1" logfile="$2"
  shift 2
  local rc=0
  if [[ -n "${TMUX:-}" ]]; then
    # Inside tmux: redirect to logfile, show tail in a split pane
    local pane
    pane=$(build_pane_start "$label" "$logfile")
    "$@" >> "$logfile" 2>&1 || rc=$?
    build_pane_end "$pane"
  else
    # Outside tmux: tee output so it's visible in the terminal
    "$@"
  fi
  return $rc
}

# Network errors worth retrying: registry/proxy 5xx and rate limits, apt mirror
# and DNS timeouts, dropped connections. Matched against the tail of the
# output only, so an earlier recovered error does not mask a real failure.
TRANSIENT_BUILD_ERRORS='Bad Gateway|Service Unavailable|Gateway Time-?out|Too Many Requests|toomanyrequests|timed out|i/o timeout|TLS handshake timeout|connection reset|connection refused|Failed to fetch|Temporary failure resolving|unexpected EOF'

# Run a command, retrying with backoff when it fails on a transient network
# error. Any other failure returns immediately. Gives up after 3 attempts and
# returns the last exit code. Output is merged into stdout.
# Usage: with_retries docker buildx build ...
with_retries() {
  local attempt rc=0 out rcf
  out=$(mktemp) rcf=$(mktemp)
  for attempt in 1 2 3; do
    { "$@" && echo 0 > "$rcf" || echo $? > "$rcf"; } 2>&1 | tee "$out"
    rc=$(<"$rcf")
    if [[ $rc -eq 0 ]]; then break; fi
    if ! tail -50 "$out" | grep -Eiq "$TRANSIENT_BUILD_ERRORS"; then break; fi
    if [[ $attempt -lt 3 ]]; then
      printf '\n\033[1;33m🔁 Attempt %d hit a network error (exit %d), retrying in %ds...\033[0m\n' \
        "$attempt" "$rc" "$((attempt * 15))" >&2
      sleep $((attempt * 15))
    fi
  done
  rm -f "$out" "$rcf"
  return "$rc"
}

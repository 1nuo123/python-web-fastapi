#!/usr/bin/env bash
set -euo pipefail
umask 077

main() {
  BACKEND_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  DEPLOY_ROOT="$(dirname "$BACKEND_ROOT")"
  FRONTEND_ROOT="${PRODUCTION_FRONTEND_ROOT:-$DEPLOY_ROOT/typescript-web-nuxt}"
  BACKEND_ENV_FILE="$BACKEND_ROOT/.env.production.local"
  INITIAL_ADMIN_ENV_FILE="$BACKEND_ROOT/.env.initial-admin.local"
  FRONTEND_ENV_FILE="$FRONTEND_ROOT/.env.production.local"
  BACKUP_ROOT="${PRODUCTION_BACKUP_ROOT:-/var/backups/fastapi-web}"
  BACKUP_KEEP_COUNT="${PRODUCTION_BACKUP_KEEP_COUNT:-10}"
  RELEASE_KEEP_COUNT="${PRODUCTION_RELEASE_KEEP_COUNT:-20}"
  MIN_FREE_DISK_MIB="${PRODUCTION_MIN_FREE_DISK_MIB:-2048}"
  BACKEND_IMAGE_REPO="ghcr.io/1nuo123/python-web-fastapi"
  FRONTEND_IMAGE_REPO="ghcr.io/1nuo123/typescript-web-nuxt"
  CADDYFILE="$BACKEND_ROOT/deploy/caddy/Caddyfile.example"
  EDGE_NETWORK_NAME="fastapi-web-production-edge"
  EDGE_NETWORK_SUBNET="172.30.0.0/24"
  READY_BASE_URL=""
  READY_CURL_ARGS=()
  LAST_BACKUP_DUMP_PATH="${PRODUCTION_LAST_BACKUP:-}"
  RELEASES_DIR="$BACKUP_ROOT/releases"
  backend_compose=()
  frontend_compose=()
  caddy_compose=()
  COMMAND="${1:-help}"

  usage() {
    cat <<'EOF'
Usage: bash deploy/production.sh <command> [arguments]

Commands:
  bootstrap              Initialize or resume with existing secrets, then create the initial admin.
  update [back front]    Back up and deploy both main branches. Optional expected commit SHAs come from local-release-check.ps1.
  deploy                 Pull/resolve immutable Digests and deploy currently checked-out revisions (or explicit BACKEND_IMAGE/FRONTEND_IMAGE).
  rollback [target]      Switch applications only (previous, current, release-id, or a dump.metadata file).
  releases               List recorded known-good release Digests (marking current and previous).
  reload-caddy           Validate Caddyfile syntax and recreate/reload the public Caddy gateway cleanly.
  backup [directory]     Create and verify a PostgreSQL custom-format dump (+ Caddy cert archive) with retention cleanup.
  restore <dump> --yes   Verify SHA-256 and TOC, stop writers, back up and restore PostgreSQL. Leaves apps stopped.
  prune                  Rotate backups and logs, remove only unused project images outside current/previous.
  doctor                 Validate host tools, permissions, disk space, repository state, network, and Compose overlays.
  config                 Validate all production Compose configurations.
  status                 Show lock state, revisions, running Digests, container health, latest backup/release, disk/memory, and live probes.
  logs [group]           Show the last 200 log lines for all, backend, frontend, or caddy.
  follow [group]         Follow live logs for backend, frontend, or caddy.
  deploy-log [--follow]  Show (or follow) the latest recorded deployment operation log.
  stop                   Stop the public gateway and all application services without deleting volumes.
  start                  Restart existing containers without pulling, rebuilding or migrating.
  help                   Show this help.

Environment overrides:
  PRODUCTION_FRONTEND_ROOT     Frontend repository path. Default: sibling typescript-web-nuxt.
  PRODUCTION_BACKUP_ROOT       Backup & release ledger root. Default: /var/backups/fastapi-web.
  PRODUCTION_RESOURCE_PROFILE  standard (default) or small (2 GiB host, 1,120 MiB steady budget).
  PRODUCTION_BACKUP_KEEP_COUNT Number of auto-retained backup sets in PRODUCTION_BACKUP_ROOT (default: 10).
  PRODUCTION_RELEASE_KEEP_COUNT Number of retained release ledger files (default: 20).
  PRODUCTION_MIN_FREE_DISK_MIB Minimum free disk space in MiB required before deploy/update (default: 2048).
  BACKEND_IMAGE                Explicit backend image tag or immutable @sha256 Digest (rollback/pinned deploy).
  FRONTEND_IMAGE               Explicit frontend image tag or immutable @sha256 Digest (rollback/pinned deploy).
EOF
  }

  read_env_value() {
    local env_file="$1"
    local key="$2"
    if [[ ! -f "$env_file" ]]; then
      return 0
    fi
    awk -F= -v k="$key" '{sub(/\r$/, "")} $1 == k { val = substr($0, index($0, "=") + 1) } END { if (val != "") print val }' "$env_file"
  }

  require_positive_integer() {
    local value="$1"
    local label="$2"
    if [[ ! "$value" =~ ^[1-9][0-9]*$ ]]; then
      echo "$label must be a positive integer (got: $value)." >&2
      exit 1
    fi
  }

  resolve_production_resource_profile() {
    local configured_profile=""
    if [[ -z "${PRODUCTION_RESOURCE_PROFILE:-}" && -f "$BACKEND_ENV_FILE" ]]; then
      configured_profile="$(read_env_value "$BACKEND_ENV_FILE" "PRODUCTION_RESOURCE_PROFILE")"
    fi
    PRODUCTION_RESOURCE_PROFILE="${PRODUCTION_RESOURCE_PROFILE:-${configured_profile:-standard}}"
    case "$PRODUCTION_RESOURCE_PROFILE" in
      standard|small) ;;
      *)
        echo "PRODUCTION_RESOURCE_PROFILE must be standard or small." >&2
        exit 1
        ;;
    esac
  }

  configure_compose_commands() {
    resolve_production_resource_profile
    CADDYFILE_SHA256="$(sha256sum "$CADDYFILE" | awk '{print $1}')"
    export CADDYFILE_SHA256
    backend_compose=(
      docker compose
      --project-name fastapi-web-production
      --project-directory "$BACKEND_ROOT"
      --env-file "$BACKEND_ENV_FILE"
      -f "$BACKEND_ROOT/compose.yml"
      -f "$BACKEND_ROOT/compose.production.yml"
      -f "$BACKEND_ROOT/compose.caddy.yml"
    )
    frontend_compose=(
      docker compose
      --project-name typescript-web-production
      --project-directory "$FRONTEND_ROOT"
      --env-file "$FRONTEND_ENV_FILE"
      -f "$FRONTEND_ROOT/compose.yml"
      -f "$FRONTEND_ROOT/compose.production.yml"
      -f "$FRONTEND_ROOT/compose.caddy.yml"
    )
    caddy_compose=(
      docker compose
      --project-name fastapi-web-production-caddy
      --project-directory "$BACKEND_ROOT/deploy/caddy"
      --env-file "$BACKEND_ENV_FILE"
      -f "$BACKEND_ROOT/deploy/caddy/compose.yml"
    )

    local cloudflare_origin_https_port=""
    if [[ -f "$BACKEND_ENV_FILE" ]]; then
      cloudflare_origin_https_port="$(read_env_value "$BACKEND_ENV_FILE" "CADDY_CLOUDFLARE_ORIGIN_HTTPS_PORT")"
    fi
    if [[ -n "$cloudflare_origin_https_port" ]]; then
      case "$cloudflare_origin_https_port" in
        8443) ;;
        *)
          echo "CADDY_CLOUDFLARE_ORIGIN_HTTPS_PORT must be 8443." >&2
          exit 1
          ;;
      esac
      caddy_compose+=(-f "$BACKEND_ROOT/deploy/caddy/compose.cloudflare-origin-port.yml")
    fi

    if [[ "$PRODUCTION_RESOURCE_PROFILE" == "small" ]]; then
      backend_compose+=(-f "$BACKEND_ROOT/compose.production.small.yml")
      frontend_compose+=(-f "$FRONTEND_ROOT/compose.production.small.yml")
      caddy_compose+=(-f "$BACKEND_ROOT/deploy/caddy/compose.small.yml")
    fi
  }

  resolve_lock_file() {
    if [[ -n "${PRODUCTION_LOCK_FILE:-}" ]]; then
      printf '%s\n' "$PRODUCTION_LOCK_FILE"
      return
    fi
    if [[ -d /var/lock && -w /var/lock ]]; then
      printf '%s\n' "/var/lock/fastapi-web-production.lock"
    else
      printf '%s\n' "/tmp/fastapi-web-production.lock"
    fi
  }

  acquire_mutation_lock() {
    require_command flock
    trap '' HUP
    local lock_file
    lock_file="$(resolve_lock_file)"
    # update re-enters the new script with the same open file description.
    if [[ ! /proc/$$/fd/9 -ef "$lock_file" ]]; then
      exec 9>>"$lock_file"
    fi
    if ! flock -n 9; then
      echo "Another production operation is currently holding the lock: $lock_file" >&2
      echo "Check status and deploy-log before retrying." >&2
      exit 1
    fi
  }

  run_with_operation_log() {
    [[ "${PRODUCTION_LOGGING_ACTIVE:-0}" != 1 && "${PRODUCTION_DISABLE_LOG_FILE:-0}" != 1 ]] || return 0
    local log_dir="$BACKUP_ROOT/logs" log_file rc
    install -d -m 700 "$log_dir"
    log_file="$log_dir/$COMMAND-$(date -u +%Y%m%dT%H%M%SZ)-$$.log"
    : > "$log_file"
    ln -sfn "$(basename "$log_file")" "$log_dir/latest.log"
    echo "Operation log: $log_file"
    # Keep writing to disk even if SSH closes the terminal or pipe.
    set +e
    PRODUCTION_LOGGING_ACTIVE=1 bash "${BASH_SOURCE[0]}" "$@" </dev/null 2>&1 |
      tee --output-error=warn -a "$log_file"
    rc="${PIPESTATUS[0]}"
    set -e
    printf 'DEPLOY_EXIT_CODE=%s\n' "$rc" >> "$log_file"
    printf 'DEPLOY_EXIT_CODE=%s\n' "$rc" || true
    exit "$rc"
  }

  require_command() {
    if ! command -v "$1" >/dev/null 2>&1; then
      echo "Required command is missing: $1" >&2
      exit 1
    fi
  }

  require_repositories() {
    if [[ ! -d "$BACKEND_ROOT/.git" ]]; then
      echo "Backend Git repository is missing: $BACKEND_ROOT" >&2
      exit 1
    fi
    if [[ ! -d "$FRONTEND_ROOT/.git" ]]; then
      echo "Frontend Git repository is missing: $FRONTEND_ROOT" >&2
      exit 1
    fi
  }

  check_env_file_permissions() {
    local target_file="$1"
    if command -v stat >/dev/null 2>&1; then
      local mode=""
      mode="$(stat -c '%a' "$target_file" 2>/dev/null || true)"
      if [[ -n "$mode" && "$mode" != "600" && "$mode" != "400" ]]; then
        echo "WARNING: $target_file has permissions $mode (expected 600). Tightening to 600." >&2
        chmod 600 "$target_file"
      fi
    fi
  }

  warn_if_initial_admin_file_present() {
    if [[ -f "$INITIAL_ADMIN_ENV_FILE" && "${PRODUCTION_BOOTSTRAP_ADMIN:-0}" != "1" ]]; then
      echo "SECURITY NOTICE: One-time bootstrap file still exists: $INITIAL_ADMIN_ENV_FILE" >&2
      echo "After recording the initial admin password, remove it: rm -f \"$INITIAL_ADMIN_ENV_FILE\"" >&2
    fi
  }

  require_runtime_files() {
    for required_file in "$BACKEND_ENV_FILE" "$FRONTEND_ENV_FILE"; do
      if [[ ! -f "$required_file" ]]; then
        echo "Required environment file is missing: $required_file" >&2
        echo "Run: bash deploy/production.sh bootstrap" >&2
        exit 1
      fi
      check_env_file_permissions "$required_file"
    done
    configure_compose_commands
  }

  check_disk_space() {
    require_positive_integer "$MIN_FREE_DISK_MIB" "PRODUCTION_MIN_FREE_DISK_MIB"
    local docker_root path kib
    docker_root="$(docker info --format '{{.DockerRootDir}}')"
    for path in "$docker_root" "$BACKUP_ROOT"; do
      [[ -d "$path" ]] || path="$(dirname "$path")"
      kib="$(df -Pk "$path" | awk 'NR == 2 {print $4}')"
      if [[ ! "$kib" =~ ^[0-9]+$ ]] || (( kib / 1024 < MIN_FREE_DISK_MIB )); then
        echo "Need at least $MIN_FREE_DISK_MIB MiB free on $path. Check df and run 'bash deploy/production.sh prune'." >&2
        exit 1
      fi
    done
  }

  resolve_ci_image_refs() {
    local backend_revision frontend_revision
    backend_revision="$(git -C "$BACKEND_ROOT" rev-parse HEAD)"
    frontend_revision="$(git -C "$FRONTEND_ROOT" rev-parse HEAD)"
    export BACKEND_IMAGE="${BACKEND_IMAGE:-${BACKEND_IMAGE_REPO}:${backend_revision}}"
    export FRONTEND_IMAGE="${FRONTEND_IMAGE:-${FRONTEND_IMAGE_REPO}:${frontend_revision}}"
  }

  is_digest() {
    [[ "$1" =~ ^[^[:space:]@]+@sha256:[0-9a-f]{64}$ ]]
  }

  pull_and_resolve_image_digest() {
    local image_ref="$1" repo digests candidate
    if is_digest "$image_ref"; then
      if ! docker image inspect "$image_ref" >/dev/null 2>&1; then
        docker pull "$image_ref" >/dev/null || return 1
      fi
      printf '%s\n' "$image_ref"
      return
    fi
    echo "Pulling CI image: $image_ref" >&2
    docker pull "$image_ref" >/dev/null || return 1
    digests="$(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$image_ref")" || return 1
    repo="${image_ref%:*}"
    while IFS= read -r candidate; do
      if [[ "$candidate" == "$repo@"* ]] && is_digest "$candidate"; then
        printf '%s\n' "$candidate"
        return
      fi
    done <<< "$digests"
    echo "Cannot resolve an immutable Digest for $image_ref." >&2
    return 1
  }

  image_revision() {
    local revision
    revision="$(docker image inspect --format '{{with .Config.Labels}}{{index . "org.opencontainers.image.revision"}}{{end}}' "$1" 2>/dev/null || true)"
    [[ "$revision" =~ ^[[:xdigit:]]{40}$ ]] || revision=unknown
    printf '%s\n' "$revision"
  }

  service_image() {
    local id
    id="$("${@:2}" ps -a -q "$1")" || return 1
    if [[ -n "$id" ]]; then
      docker inspect --format '{{.Config.Image}}' "$id"
    fi
  }

  preserve_rabbitmq_hostname() {
    local hostname id volume
    hostname="$(read_env_value "$BACKEND_ENV_FILE" RABBITMQ_HOSTNAME)"
    [[ -z "$hostname" ]] || return 0
    # RabbitMQ's on-disk node directory includes its hostname. Keep the original
    # container's hostname across the first Compose recreate after this upgrade.
    id="$("${backend_compose[@]}" ps --all -q rabbitmq)"
    if [[ -n "$id" ]]; then
      hostname="$(docker inspect --format '{{.Config.Hostname}}' "$id")"
      [[ -n "$hostname" ]] || return 1
    else
      volume="$(docker volume ls -q --filter 'name=^fastapi-web-production_rabbitmq_data$')"
      if [[ -n "$volume" ]]; then
        echo "Existing RabbitMQ volume without a container. Recover RABBITMQ_HOSTNAME in $BACKEND_ENV_FILE before deploying." >&2
        exit 1
      fi
      hostname=rabbitmq
    fi
    printf '\nRABBITMQ_HOSTNAME=%s\n' "$hostname" >> "$BACKEND_ENV_FILE"
  }

  ensure_edge_network() {
    if docker network inspect "$EDGE_NETWORK_NAME" >/dev/null 2>&1; then
      validate_edge_network
      return
    fi
    docker network create \
      --driver bridge \
      --internal \
      --subnet "$EDGE_NETWORK_SUBNET" \
      "$EDGE_NETWORK_NAME" >/dev/null
  }

  validate_edge_network() {
    local current_subnet current_internal
    if ! docker network inspect "$EDGE_NETWORK_NAME" >/dev/null 2>&1; then
      echo "Docker network is missing: $EDGE_NETWORK_NAME" >&2
      echo "Run bootstrap or deploy to create it." >&2
      exit 1
    fi
    current_subnet="$(docker network inspect --format '{{(index .IPAM.Config 0).Subnet}}' "$EDGE_NETWORK_NAME")"
    current_internal="$(docker network inspect --format '{{.Internal}}' "$EDGE_NETWORK_NAME")"
    if [[ "$current_subnet" != "$EDGE_NETWORK_SUBNET" || "$current_internal" != "true" ]]; then
      echo "Docker network $EDGE_NETWORK_NAME must be internal with subnet $EDGE_NETWORK_SUBNET." >&2
      exit 1
    fi
  }

  validate_config() {
    require_repositories
    require_runtime_files
    resolve_ci_image_refs
    if docker network inspect "$EDGE_NETWORK_NAME" >/dev/null 2>&1; then
      validate_edge_network
    fi
    "${backend_compose[@]}" config --quiet
    "${frontend_compose[@]}" config --quiet
    "${caddy_compose[@]}" config --quiet
  }

  validate_caddyfile() {
    "${caddy_compose[@]}" run --rm --no-deps -T caddy \
      caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null
  }

  deploy_or_reload_caddy() {
    # The Compose label tracks file contents even for an in-place edit. A
    # changed label also rebinds the mount after a Git rename or replacement.
    local flags=()
    if [[ "$COMMAND" == reload-caddy ]]; then
      flags+=(--force-recreate)
    fi
    "${caddy_compose[@]}" up -d --no-build "${flags[@]}" caddy
  }

  load_readiness_target() {
    local site_address
    site_address="$(read_env_value "$BACKEND_ENV_FILE" "CADDY_SITE_ADDRESS")"
    if [[ -z "$site_address" ]]; then
      echo "CADDY_SITE_ADDRESS is missing from $BACKEND_ENV_FILE" >&2
      exit 1
    fi
    local address port
    address="$(read_env_value "$BACKEND_ENV_FILE" CADDY_BIND_ADDRESS)"
    [[ -n "$address" && "$address" != 0.0.0.0 ]] || address=127.0.0.1
    case "$site_address" in
      http://*)
        READY_BASE_URL="${site_address%/}"
        port="$(read_env_value "$BACKEND_ENV_FILE" CADDY_HTTP_PORT)"
        port="${port:-8080}" ;;
      *)
        READY_BASE_URL="https://${site_address#https://}"
        READY_BASE_URL="${READY_BASE_URL%/}"
        port="$(read_env_value "$BACKEND_ENV_FILE" CADDY_HTTPS_PORT)"
        port="${port:-8443}" ;;
    esac
    # Keep the original Host and TLS name, even when the public DNS uses a CDN.
    READY_CURL_ARGS=(--connect-to "::$address:$port")
  }

  probe_gateway() {
    local path code
    for path in /health/live /health/ready /; do
      code="$(curl --noproxy '*' -sS --max-time 5 -o /dev/null -w '%{http_code}' \
        "${READY_CURL_ARGS[@]}" "$READY_BASE_URL$path")" || return 1
      if [[ "$code" != 2[0-9][0-9] ]]; then
        echo "Gateway $path returned HTTP $code." >&2
        return 1
      fi
    done
  }

  container_is_healthy() {
    local container_id="$1"
    [[ -n "$container_id" ]] || return 1
    local state
    state="$(docker inspect --format '{{.State.Running}}:{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container_id" 2>/dev/null || true)"
    [[ "$state" == "true:healthy" ]]
  }

  all_stack_containers_healthy() {
    local migration_id state
    if [[ "$COMMAND" == deploy || "$COMMAND" == bootstrap ]]; then
      migration_id="$("${backend_compose[@]}" ps --all -q migration)" || return 1
      [[ -n "$migration_id" ]] || return 1
      state="$(docker inspect --format '{{.State.Status}}:{{.State.ExitCode}}' "$migration_id")" || return 1
      case "$state" in
        exited:0) ;;
        exited:*|dead:*)
          echo "Migration failed ($state)." >&2
          "${backend_compose[@]}" logs --tail 80 migration >&2 || true
          return 2 ;;
        *) return 1 ;;
      esac
    fi

    local svc cid
    for svc in postgres redis rabbitmq app task-worker; do
      cid="$("${backend_compose[@]}" ps -q "$svc" 2>/dev/null || true)"
      container_is_healthy "$cid" || return 1
    done
    cid="$("${frontend_compose[@]}" ps -q frontend 2>/dev/null || true)"
    container_is_healthy "$cid" || return 1
    cid="$("${caddy_compose[@]}" ps -q caddy 2>/dev/null || true)"
    container_is_healthy "$cid" || return 1
    return 0
  }

  dump_failure_diagnostics() {
    echo "=== Stack status at readiness failure ===" >&2
    "${backend_compose[@]}" ps --all >&2 || true
    "${frontend_compose[@]}" ps >&2 || true
    "${caddy_compose[@]}" ps >&2 || true
    echo "Inspect detailed logs with: bash deploy/production.sh logs <backend|frontend|caddy>" >&2
  }

  wait_for_readiness() {
    local deadline=$((SECONDS + 120)) stack_rc
    load_readiness_target
    while (( SECONDS < deadline )); do
      stack_rc=0
      all_stack_containers_healthy || stack_rc=$?
      if (( stack_rc == 2 )); then
        dump_failure_diagnostics
        exit 1
      fi
      if (( stack_rc == 0 )) && probe_gateway 2>/dev/null; then
        echo "7 containers healthy, HTTP 2xx for live, ready and frontend at $READY_BASE_URL"
        return 0
      fi
      sleep 2
    done
    echo "Stack readiness timed out at $READY_BASE_URL" >&2
    dump_failure_diagnostics
    probe_gateway >&2 || true
    exit 1
  }

  rotate_files_beyond_keep() {
    local keep_count="$1"
    shift
    local files=("$@")
    local count="${#files[@]}"
    if (( count <= keep_count )); then
      return 0
    fi
    local idx
    for (( idx = keep_count; idx < count; idx++ )); do
      rm -f "${files[$idx]}"
    done
  }

  rotate_backup_sets() {
    local dir="$1" prefix dump stamp archive count
    require_positive_integer "$BACKUP_KEEP_COUNT" PRODUCTION_BACKUP_KEEP_COUNT
    for prefix in postgres pre-restore; do
      count=0
      while IFS= read -r dump; do
        stamp="${dump##*/$prefix-}"
        stamp="${stamp%.dump}"
        [[ "$stamp" =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || continue
        (( ++count > BACKUP_KEEP_COUNT )) || continue
        rm -f -- "$dump" "$dump.sha256" "$dump.metadata"
        if [[ "$prefix" == postgres ]]; then
          archive="$dir/caddy-data-$stamp.tar.gz"
          rm -f -- "$archive" "$archive.sha256"
        fi
      done < <(ls -1t "$dir/$prefix-"*.dump 2>/dev/null || true)
    done
  }

  record_release_ledger() {
    local timestamp file current="$RELEASES_DIR/current.env" previous="$RELEASES_DIR/previous.env"
    timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
    file="$RELEASES_DIR/release-$timestamp.env"
    cat > "$file.partial" <<EOF
RELEASE_ID=release-$timestamp
DEPLOYED_AT_UTC=$timestamp
BACKEND_COMMIT=$(image_revision "$BACKEND_IMAGE")
FRONTEND_COMMIT=$(image_revision "$FRONTEND_IMAGE")
BACKEND_IMAGE=$BACKEND_IMAGE
FRONTEND_IMAGE=$FRONTEND_IMAGE
PRODUCTION_RESOURCE_PROFILE=$PRODUCTION_RESOURCE_PROFILE
BACKUP_DUMP_PATH=$LAST_BACKUP_DUMP_PATH
EOF
    mv "$file.partial" "$file"
    if [[ -f "$current" ]] && {
      [[ "$(read_env_value "$current" BACKEND_IMAGE)" != "$BACKEND_IMAGE" ]] ||
      [[ "$(read_env_value "$current" FRONTEND_IMAGE)" != "$FRONTEND_IMAGE" ]]
    }; then
      cp "$current" "$previous.partial"
      mv "$previous.partial" "$previous"
    fi
    cp "$file" "$current.partial"
    mv "$current.partial" "$current"

    local previous_id candidate
    previous_id="$(read_env_value "$previous" RELEASE_ID)"
    local release_files=()
    while IFS= read -r candidate; do
      [[ "$candidate" == "$file" || "$candidate" == "$RELEASES_DIR/$previous_id.env" ]] && continue
      release_files+=("$candidate")
    done < <(ls -1t "$RELEASES_DIR"/release-*.env 2>/dev/null || true)
    rotate_files_beyond_keep "$RELEASE_KEEP_COUNT" "${release_files[@]}"
    echo "Release recorded in ledger: $file"
  }

  start_dependencies() {
    "${backend_compose[@]}" up -d --no-build --no-recreate --pull never \
      --wait --wait-timeout 120 postgres redis rabbitmq
  }

  deploy_current_revisions() {
    local bootstrap_initial_admin="${PRODUCTION_BOOTSTRAP_ADMIN:-0}"
    [[ "$COMMAND" != rollback ]] || bootstrap_initial_admin=0
    for command_name in git docker curl awk sha256sum; do
      require_command "$command_name"
    done
    require_repositories
    require_runtime_files
    check_disk_space
    if [[ "$bootstrap_initial_admin" == "1" && ! -f "$INITIAL_ADMIN_ENV_FILE" ]]; then
      echo "Initial administrator environment file is missing: $INITIAL_ADMIN_ENV_FILE" >&2
      exit 1
    fi

    require_positive_integer "$RELEASE_KEEP_COUNT" PRODUCTION_RELEASE_KEEP_COUNT
    install -d -m 700 "$RELEASES_DIR"
    resolve_ci_image_refs
    BACKEND_IMAGE="$(pull_and_resolve_image_digest "$BACKEND_IMAGE")"
    FRONTEND_IMAGE="$(pull_and_resolve_image_digest "$FRONTEND_IMAGE")"
    export BACKEND_IMAGE FRONTEND_IMAGE
    echo "Using backend image:  $BACKEND_IMAGE"
    echo "Using frontend image: $FRONTEND_IMAGE"

    ensure_edge_network
    preserve_rabbitmq_hostname
    validate_config
    load_readiness_target
    validate_caddyfile
    if [[ "$COMMAND" == deploy && ! -f "$LAST_BACKUP_DUMP_PATH" && "$bootstrap_initial_admin" != 1 ]]; then
      # Direct deployments (including the legacy wrapper) may also migrate.
      local existing_volume
      existing_volume="$(docker volume ls -q --filter 'name=^fastapi-web-production_postgres_data$')"
      if [[ -n "$existing_volume" ]]; then
        create_backup "$BACKUP_ROOT"
        check_disk_space
      fi
    fi
    if [[ "$COMMAND" == rollback ]]; then
      # An older Alembic graph cannot resolve a newer, compatible revision.
      # Rollback changes application images only and never runs old migrations.
      start_dependencies
      "${backend_compose[@]}" up -d --no-build --no-deps app task-worker
    else
      "${backend_compose[@]}" up -d --no-build
    fi
    if [[ "$bootstrap_initial_admin" == "1" ]]; then
      local result
      result="$("${backend_compose[@]}" run --rm -T --no-deps --env-from-file "$INITIAL_ADMIN_ENV_FILE" \
        app python -m src.cli.create_initial_admin)" || { echo "$result" >&2; exit 1; }
      echo "$result"
      case "$result" in
        *'"created":true'*) echo "New administrator credentials: $INITIAL_ADMIN_ENV_FILE" ;;
        *'"reason":"already_exists"'*) echo "Administrator already exists. Password unchanged." ;;
        *) echo "Administrator creation not confirmed. Review the CLI result above." >&2; exit 1 ;;
      esac
    fi
    "${frontend_compose[@]}" up -d --no-build
    deploy_or_reload_caddy

    wait_for_readiness
    if [[ "$(service_image app "${backend_compose[@]}")" != "$BACKEND_IMAGE" ||
          "$(service_image task-worker "${backend_compose[@]}")" != "$BACKEND_IMAGE" ||
          "$(service_image frontend "${frontend_compose[@]}")" != "$FRONTEND_IMAGE" ]]; then
      echo "Container images differ from the requested Digests. Release ledger unchanged." >&2
      exit 1
    fi
    record_release_ledger

    "${backend_compose[@]}" ps --all
    "${frontend_compose[@]}" ps
    "${caddy_compose[@]}" ps

    echo "Production entry is configured by CADDY_SITE_ADDRESS in $BACKEND_ENV_FILE"
    if [[ "$bootstrap_initial_admin" == "1" ]]; then
      echo "Confirm admin access, then securely store the credentials and remove $INITIAL_ADMIN_ENV_FILE."
    else
      warn_if_initial_admin_file_present
    fi
  }

  bootstrap() {
    for command_name in git docker openssl sha256sum curl awk; do
      require_command "$command_name"
    done
    require_repositories
    install -d -m 700 "$RELEASES_DIR"
    check_disk_space
    if ! docker compose run --help | grep -F -- '--env-from-file' >/dev/null; then
      echo "Upgrade Docker Compose to a version supporting run --env-from-file." >&2
      exit 1
    fi
    if [[ -f "$BACKEND_ENV_FILE" && -f "$FRONTEND_ENV_FILE" && -f "$INITIAL_ADMIN_ENV_FILE" ]]; then
      echo "Resuming bootstrap with existing files. No credentials will be regenerated."
      check_env_file_permissions "$INITIAL_ADMIN_ENV_FILE"
    elif [[ -e "$BACKEND_ENV_FILE" || -e "$FRONTEND_ENV_FILE" || -e "$INITIAL_ADMIN_ENV_FILE" ]]; then
      echo "Incomplete bootstrap files. Recover missing files or use update for an initialized site." >&2
      exit 1
    else
      bash "$BACKEND_ROOT/deploy/prepare-production-env.sh" "$FRONTEND_ROOT"
    fi
    PRODUCTION_BOOTSTRAP_ADMIN=1 deploy_current_revisions
  }

  repository_is_clean() {
    local changes
    changes="$(git -C "$1" status --porcelain --untracked-files=normal)" || return 1
    [[ -z "$changes" ]]
  }

  require_update_ready_repository() {
    local repository_root="$1"
    local repository_label="$2"
    if ! repository_is_clean "$repository_root"; then
      echo "$repository_label repository has uncommitted or untracked files: $repository_root" >&2
      exit 1
    fi
    if [[ "$(git -C "$repository_root" branch --show-current)" != "main" ]]; then
      echo "$repository_label repository must be on main before update." >&2
      exit 1
    fi
  }

  postgres_is_running() {
    local container_id
    container_id="$("${backend_compose[@]}" ps -q postgres 2>/dev/null || true)"
    [[ -n "$container_id" ]] && [[ "$(docker inspect --format '{{.State.Running}}' "$container_id")" == "true" ]]
  }

  backup_caddy_data_volume() {
    local volume_name="fastapi-web-production-caddy_caddy_data" archive_path="$1" image
    local found
    found="$(docker volume ls -q --filter "name=^$volume_name$")"
    if [[ -z "$found" ]]; then
      echo "No Caddy data volume found. Only PostgreSQL was backed up." >&2
      return 0
    fi
    image="$("${caddy_compose[@]}" config --images)"
    docker run --rm --network none -v "$volume_name:/caddy_data:ro" "$image" \
      tar -czf - -C /caddy_data . > "$archive_path.partial"
    tar -tzf "$archive_path.partial" >/dev/null
    mv "$archive_path.partial" "$archive_path"
    (cd "$(dirname "$archive_path")" && sha256sum "$(basename "$archive_path")") > "$archive_path.sha256"
    echo "Caddy certificate volume archived: $archive_path"
  }

  create_backup() {
    local requested_root="${1:-$BACKUP_ROOT}" filename_prefix="${2:-postgres}"
    local timestamp dump_path archive_path alembic_rev backend_image frontend_image
    require_positive_integer "$BACKUP_KEEP_COUNT" PRODUCTION_BACKUP_KEEP_COUNT
    require_repositories
    require_runtime_files
    resolve_ci_image_refs
    if ! postgres_is_running; then
      echo "PostgreSQL must be running before backup/update. Start it first, or use bootstrap for a new site." >&2
      exit 1
    fi
    [[ -d "$requested_root" ]] || install -d -m 700 "$requested_root"
    timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
    dump_path="$requested_root/$filename_prefix-$timestamp.dump"
    archive_path="$requested_root/caddy-data-$timestamp.tar.gz"
    [[ ! -e "$dump_path" ]] || { echo "Backup already exists: $dump_path" >&2; exit 1; }
    (
      trap 'rm -f -- "$dump_path.partial" "$archive_path.partial"' EXIT
      "${backend_compose[@]}" exec -T postgres \
        sh -ec 'exec pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$dump_path.partial"
      "${backend_compose[@]}" exec -T postgres pg_restore --list < "$dump_path.partial" >/dev/null
      alembic_rev="$("${backend_compose[@]}" exec -T postgres \
        sh -c 'psql -XAt -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT version_num FROM alembic_version"' |
        paste -sd, -)" || alembic_rev=unknown
      backend_image="$(service_image app "${backend_compose[@]}")"
      frontend_image="$(service_image frontend "${frontend_compose[@]}")"
      cat > "$dump_path.metadata" <<EOF
created_at_utc=$timestamp
backend_commit=$(image_revision "$backend_image")
frontend_commit=$(image_revision "$frontend_image")
backend_image=$backend_image
frontend_image=$frontend_image
alembic_version=$alembic_rev
EOF
      local checksum
      checksum="$(sha256sum < "$dump_path.partial")"
      printf '%s  %s\n' "${checksum%% *}" "$(basename "$dump_path")" > "$dump_path.sha256"
      if [[ "$filename_prefix" == postgres ]]; then
        backup_caddy_data_volume "$archive_path"
      fi
      mv "$dump_path.partial" "$dump_path"
    )
    LAST_BACKUP_DUMP_PATH="$dump_path"
    echo "PostgreSQL backup and metadata: $dump_path ($dump_path.sha256, $dump_path.metadata)"
    if [[ "$filename_prefix" == postgres && "$requested_root" == "$BACKUP_ROOT" ]]; then
      rotate_backup_sets "$requested_root"
    fi
  }

  restore_backup() {
    local dump_path="${1:-}"
    local confirm_flag="${2:-}"
    if [[ -z "$dump_path" ]]; then
      echo "Usage: bash deploy/production.sh restore <dump-file> --yes" >&2
      exit 1
    fi
    if [[ ! -f "$dump_path" ]]; then
      echo "Backup dump file not found: $dump_path" >&2
      exit 1
    fi
    for command_name in git docker sha256sum awk; do
      require_command "$command_name"
    done
    require_repositories
    require_runtime_files
    check_disk_space
    resolve_ci_image_refs

    local expected actual
    if [[ ! -s "$dump_path.sha256" ]]; then
      echo "Missing checksum file: $dump_path.sha256" >&2
      exit 1
    fi
    read -r expected _ < "$dump_path.sha256"
    actual="$(sha256sum < "$dump_path")"
    if [[ "$expected" != "${actual%% *}" ]]; then
      echo "Checksum mismatch for $dump_path. No services were stopped." >&2
      exit 1
    fi
    if [[ -f "${dump_path}.metadata" ]]; then
      echo "=== Target backup metadata ==="
      cat "${dump_path}.metadata"
      echo "=============================="
    fi

    if [[ "$confirm_flag" != "--yes" ]]; then
      echo "Refusing destructive database restore without explicit confirmation." >&2
      echo "Re-run with: bash deploy/production.sh restore \"$dump_path\" --yes" >&2
      exit 1
    fi

    "${backend_compose[@]}" up -d --no-build --no-recreate --wait --wait-timeout 60 postgres
    echo "Validating archive before stopping writers..."
    "${backend_compose[@]}" exec -T postgres pg_restore --list < "$dump_path" >/dev/null
    "${backend_compose[@]}" exec -T postgres pg_restore --file=/dev/null < "$dump_path"

    echo "Stopping public gateway and writers. Services will stay stopped until you select matching images."
    "${caddy_compose[@]}" stop
    "${frontend_compose[@]}" stop
    "${backend_compose[@]}" stop app task-worker
    local writers
    writers="$("${backend_compose[@]}" ps -q app task-worker migration)"
    if [[ -n "$writers" ]]; then
      echo "A writer or migration is still running. Restore aborted." >&2
      exit 1
    fi
    create_backup "$BACKUP_ROOT" pre-restore
    check_disk_space

    echo "Terminating remaining sessions and restoring PostgreSQL..."
    local terminated
    terminated="$("${backend_compose[@]}" exec -T postgres \
      sh -ec 'exec psql -XAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity
WHERE datname = current_database() AND pid <> pg_backend_pid() AND backend_type = 'client backend';
SQL
    )"
    if [[ "$terminated" == *f* ]]; then
      echo "Failed to terminate database sessions. No restore attempted." >&2
      exit 1
    fi
    "${backend_compose[@]}" exec -T postgres \
      sh -ec 'exec pg_restore --clean --if-exists --no-owner --no-privileges --exit-on-error --single-transaction -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
      < "$dump_path"
    echo "PostgreSQL restored from $dump_path. Safety copy: $LAST_BACKUP_DUMP_PATH"
    if is_digest "$(read_env_value "$dump_path.metadata" backend_image)" &&
       is_digest "$(read_env_value "$dump_path.metadata" frontend_image)"; then
      printf 'After checking the recorded images, run: bash deploy/production.sh rollback %q\n' "$dump_path.metadata"
    else
      echo "Use releases to select compatible images, then run rollback <release-id>."
    fi
  }

  update_repositories_and_deploy() {
    local old_backend_revision old_frontend_revision target_backend_revision target_frontend_revision
    local target_backend_digest target_frontend_digest
    for command_name in git docker curl awk sha256sum; do
      require_command "$command_name"
    done
    require_repositories
    require_runtime_files
    check_disk_space
    require_update_ready_repository "$BACKEND_ROOT" "Backend"
    require_update_ready_repository "$FRONTEND_ROOT" "Frontend"

    git -C "$BACKEND_ROOT" fetch origin main
    git -C "$FRONTEND_ROOT" fetch origin main
    git -C "$BACKEND_ROOT" merge-base --is-ancestor HEAD origin/main
    git -C "$FRONTEND_ROOT" merge-base --is-ancestor HEAD origin/main

    old_backend_revision="$(git -C "$BACKEND_ROOT" rev-parse HEAD)"
    old_frontend_revision="$(git -C "$FRONTEND_ROOT" rev-parse HEAD)"
    target_backend_revision="$(git -C "$BACKEND_ROOT" rev-parse origin/main)"
    target_frontend_revision="$(git -C "$FRONTEND_ROOT" rev-parse origin/main)"

    if (( $# > 0 )) && [[ "${1:-}" != "$target_backend_revision" || "${2:-}" != "$target_frontend_revision" || $# != 2 ]]; then
      echo "Expected a matching pair of main commits. Re-run local-release-check.ps1 -StrictClean -WaitCi." >&2
      exit 1
    fi
    echo "Checking and pulling target backend CI image: ${BACKEND_IMAGE_REPO}:${target_backend_revision}"
    target_backend_digest="$(pull_and_resolve_image_digest "${BACKEND_IMAGE_REPO}:${target_backend_revision}")"
    echo "Checking and pulling target frontend CI image: ${FRONTEND_IMAGE_REPO}:${target_frontend_revision}"
    target_frontend_digest="$(pull_and_resolve_image_digest "${FRONTEND_IMAGE_REPO}:${target_frontend_revision}")"

    check_disk_space
    create_backup "$BACKUP_ROOT"
    (
      # The Caddy container must be able to read the bind-mounted Git file.
      umask 022
      git -C "$BACKEND_ROOT" merge --ff-only "$target_backend_revision"
      git -C "$FRONTEND_ROOT" merge --ff-only "$target_frontend_revision"
    )
    echo "Previous backend revision:  $old_backend_revision -> $target_backend_revision"
    echo "Previous frontend revision: $old_frontend_revision -> $target_frontend_revision"

    PRODUCTION_LOGGING_ACTIVE=1 \
    PRODUCTION_LAST_BACKUP="$LAST_BACKUP_DUMP_PATH" \
    BACKEND_IMAGE="$target_backend_digest" \
    FRONTEND_IMAGE="$target_frontend_digest" \
      bash "$BACKEND_ROOT/deploy/production.sh" deploy
  }

  list_releases() {
    local releases_dir="$RELEASES_DIR"
    if [[ ! -d "$releases_dir" ]]; then
      echo "No release ledger directory found at: $releases_dir"
      return 0
    fi
    local current_id="" previous_id=""
    [[ -f "$releases_dir/current.env" ]] && current_id="$(read_env_value "$releases_dir/current.env" "RELEASE_ID")"
    [[ -f "$releases_dir/previous.env" ]] && previous_id="$(read_env_value "$releases_dir/previous.env" "RELEASE_ID")"

    local files=()
    while IFS= read -r f; do
      [[ -n "$f" ]] && files+=("$f")
    done < <(ls -1t "$releases_dir"/release-*.env 2>/dev/null || true)

    if [[ "${#files[@]}" -eq 0 ]]; then
      echo "No recorded releases in: $releases_dir"
      return 0
    fi

    for file in "${files[@]}"; do
      local rid markers=""
      rid="$(read_env_value "$file" "RELEASE_ID")"
      [[ "$rid" == "$current_id" ]] && markers+=" [current]"
      [[ "$rid" == "$previous_id" ]] && markers+=" [previous]"
      printf '%s%s\n' "$rid" "$markers"
      printf '  deployed_at: %s\n' "$(read_env_value "$file" "DEPLOYED_AT_UTC")"
      printf '  backend:     %s (%s)\n' "$(read_env_value "$file" "BACKEND_COMMIT")" "$(read_env_value "$file" "BACKEND_IMAGE")"
      printf '  frontend:    %s (%s)\n' "$(read_env_value "$file" "FRONTEND_COMMIT")" "$(read_env_value "$file" "FRONTEND_IMAGE")"
      local dump_ref
      dump_ref="$(read_env_value "$file" "BACKUP_DUMP_PATH")"
      if [[ -n "$dump_ref" ]]; then
        printf '  pre_update_backup: %s\n' "$dump_ref"
      fi
    done
  }

  rollback_release() {
    local requested="${1:-previous}"
    local releases_dir="$RELEASES_DIR"
    local target_file=""
    if [[ "$requested" == current || "$requested" == previous || "$requested" == release-* ]]; then
      target_file="$releases_dir/${requested%.env}.env"
    fi
    if [[ "$requested" != current && "$requested" != previous && -f "$requested" ]]; then
      target_file="$requested"
    fi

    if [[ -z "$target_file" || ! -f "$target_file" ]]; then
      echo "Rollback target not found: $requested" >&2
      echo "Run 'bash deploy/production.sh releases' to view recorded releases, or set BACKEND_IMAGE and FRONTEND_IMAGE explicitly and run 'deploy'." >&2
      exit 1
    fi

    if [[ "$target_file" == *.metadata ]]; then
      BACKEND_IMAGE="$(read_env_value "$target_file" backend_image)"
      FRONTEND_IMAGE="$(read_env_value "$target_file" frontend_image)"
    else
      BACKEND_IMAGE="$(read_env_value "$target_file" BACKEND_IMAGE)"
      FRONTEND_IMAGE="$(read_env_value "$target_file" FRONTEND_IMAGE)"
    fi
    if ! is_digest "$BACKEND_IMAGE" || ! is_digest "$FRONTEND_IMAGE"; then
      echo "Missing immutable image pair in $target_file. Select a compatible release from 'releases'." >&2
      exit 1
    fi
    echo "Switching applications using $target_file without changing the database schema."
    LAST_BACKUP_DUMP_PATH=""
    export BACKEND_IMAGE FRONTEND_IMAGE
    deploy_current_revisions
  }

  reload_caddy_gateway() {
    for command_name in docker curl awk sha256sum; do
      require_command "$command_name"
    done
    require_repositories
    require_runtime_files
    resolve_ci_image_refs
    ensure_edge_network
    "${caddy_compose[@]}" config --quiet
    validate_caddyfile
    deploy_or_reload_caddy
    wait_for_readiness
  }

  prune_resources() {
    require_command docker
    require_command xargs
    require_positive_integer "$BACKUP_KEEP_COUNT" "PRODUCTION_BACKUP_KEEP_COUNT"
    require_positive_integer "$RELEASE_KEEP_COUNT" "PRODUCTION_RELEASE_KEEP_COUNT"

    echo "=== Disk & Docker usage BEFORE prune ==="
    df -h /
    docker system df

    # Restrict deletion to our CI tags. Stopped containers still need images.
    local containers protected ids file key ref repo images tag id
    protected=" "
    containers="$(docker ps --all --quiet)"
    if [[ -n "$containers" ]]; then
      ids="$(printf '%s\n' "$containers" | xargs docker inspect --type container --format '{{.Image}}')"
      protected+="${ids//$'\n'/ } "
    fi
    for file in "$RELEASES_DIR/current.env" "$RELEASES_DIR/previous.env"; do
      [[ -f "$file" ]] || continue
      for key in BACKEND_IMAGE FRONTEND_IMAGE; do
        ref="$(read_env_value "$file" "$key")"
        if ! is_digest "$ref"; then
          echo "Refusing image cleanup with an invalid $key in $file." >&2
          exit 1
        fi
        if id="$(docker image inspect --format '{{.Id}}' "$ref" 2>/dev/null)"; then
          protected+="$id "
        else
          echo "Rollback image is not cached: $ref" >&2
        fi
      done
    done

    for repo in "$BACKEND_IMAGE_REPO" "$FRONTEND_IMAGE_REPO"; do
      images="$(docker image ls --no-trunc --format '{{.Tag}} {{.ID}}' "$repo")"
      while read -r tag id; do
        [[ "$tag" =~ ^[0-9a-f]{40}$ && -n "$id" ]] || continue
        [[ "$protected" != *" $id "* ]] || continue
        docker image rm --no-prune "$repo:$tag"
      done <<< "$images"
    done

    if [[ -d "$BACKUP_ROOT" ]]; then
      rotate_backup_sets "$BACKUP_ROOT"
      local log_files=()
      while IFS= read -r lf; do
        [[ -n "$lf" ]] && log_files+=("$lf")
      done < <(ls -1t "$BACKUP_ROOT"/logs/*.log 2>/dev/null | grep -v '/latest\.log$' || true)
      rotate_files_beyond_keep "$RELEASE_KEEP_COUNT" "${log_files[@]}"
    fi

    echo "=== Disk & Docker usage AFTER prune (named volumes untouched) ==="
    df -h /
    docker system df
  }

  show_deploy_log() {
    local follow_arg="${1:-}"
    local log_file="$BACKUP_ROOT/logs/latest.log"
    if [[ ! -f "$log_file" ]]; then
      echo "No recorded deployment operation log found." >&2
      exit 1
    fi
    echo "Showing deployment log: $(readlink -f "$log_file" 2>/dev/null || printf '%s' "$log_file")"
    if [[ "$follow_arg" == "--follow" || "$follow_arg" == "-f" ]]; then
      tail -n 120 -f "$log_file"
    else
      tail -n 120 "$log_file"
    fi
  }

  show_logs() {
    local group="${1:-all}"
    local follow_flag="${2:-0}"
    local log_args=(logs --tail 200)
    require_runtime_files
    resolve_ci_image_refs
    if [[ "$follow_flag" == "1" ]]; then
      if [[ "$group" == "all" ]]; then
        echo "Follow one group at a time: backend, frontend, or caddy." >&2
        exit 1
      fi
      log_args+=(--follow)
    fi
    case "$group" in
      all)
        "${backend_compose[@]}" "${log_args[@]}"
        "${frontend_compose[@]}" "${log_args[@]}"
        "${caddy_compose[@]}" "${log_args[@]}"
        ;;
      backend)
        "${backend_compose[@]}" "${log_args[@]}"
        ;;
      frontend)
        "${frontend_compose[@]}" "${log_args[@]}"
        ;;
      caddy)
        "${caddy_compose[@]}" "${log_args[@]}"
        ;;
      *)
        echo "Unknown log group: $group" >&2
        exit 1
        ;;
    esac
  }

  show_status() {
    require_repositories
    require_runtime_files
    resolve_ci_image_refs
    local lock_file
    lock_file="$(resolve_lock_file)"
    if command -v flock >/dev/null 2>&1 && [[ -f "$lock_file" ]]; then
      if (exec 8<"$lock_file" && ! flock -n 8) 2>/dev/null; then
        echo "Deploy lock: ACTIVE ($lock_file)"
      else
        echo "Deploy lock: idle"
      fi
    fi
    echo "Resource profile:  $PRODUCTION_RESOURCE_PROFILE"
    echo "Backend revision:  $(git -C "$BACKEND_ROOT" rev-parse HEAD)"
    echo "Frontend revision: $(git -C "$FRONTEND_ROOT" rev-parse HEAD)"
    echo "Backend container:  $(service_image app "${backend_compose[@]}")"
    echo "Worker container:   $(service_image task-worker "${backend_compose[@]}")"
    echo "Frontend container: $(service_image frontend "${frontend_compose[@]}")"
    if [[ -f "$BACKUP_ROOT/releases/current.env" ]]; then
      echo "Ledger current:    $(read_env_value "$BACKUP_ROOT/releases/current.env" "RELEASE_ID")"
    fi
    if [[ -f "$BACKUP_ROOT/releases/previous.env" ]]; then
      echo "Ledger previous:   $(read_env_value "$BACKUP_ROOT/releases/previous.env" "RELEASE_ID")"
    fi
    local latest_dump=""
    latest_dump="$(ls -1t "$BACKUP_ROOT"/postgres-*.dump 2>/dev/null | head -n 1 || true)"
    [[ -n "$latest_dump" ]] && echo "Latest DB backup:  $latest_dump"
    warn_if_initial_admin_file_present

    "${backend_compose[@]}" ps --all
    "${frontend_compose[@]}" ps
    "${caddy_compose[@]}" ps
    df -h /
    if command -v free >/dev/null 2>&1; then
      free -h
    fi
    docker system df
    load_readiness_target
    if ! all_stack_containers_healthy; then
      echo "One or more production containers are missing or unhealthy." >&2
      return 1
    fi
    probe_gateway
    echo "All 7 services healthy. Gateway live, ready and frontend returned HTTP 2xx."
  }

  start_existing_images() {
    require_repositories
    require_runtime_files
    resolve_ci_image_refs
    validate_edge_network
    local app worker frontend caddy
    app="$("${backend_compose[@]}" ps --all -q app)"
    worker="$("${backend_compose[@]}" ps --all -q task-worker)"
    frontend="$("${frontend_compose[@]}" ps --all -q frontend)"
    caddy="$("${caddy_compose[@]}" ps --all -q caddy)"
    if [[ -z "$app" || -z "$worker" || -z "$frontend" || -z "$caddy" ]]; then
      echo "Missing application containers. Use rollback current or deploy to recreate them." >&2
      exit 1
    fi
    start_dependencies
    # Only start existing containers. Compose up would reselect Git HEAD
    # and run migrations, silently undoing a previous application rollback.
    docker start "$app" "$worker" "$frontend" "$caddy"
    wait_for_readiness
  }

  stop_stack() {
    require_runtime_files
    resolve_ci_image_refs
    "${caddy_compose[@]}" stop
    "${frontend_compose[@]}" stop
    "${backend_compose[@]}" stop
    echo "Production containers stopped. Named volumes were preserved."
  }

  doctor() {
    for command_name in git docker openssl sha256sum curl awk flock tar tee; do
      require_command "$command_name"
    done
    require_repositories
    require_runtime_files
    check_disk_space
    validate_config
    validate_caddyfile
    warn_if_initial_admin_file_present
    git -C "$BACKEND_ROOT" status --short --branch
    git -C "$FRONTEND_ROOT" status --short --branch
    docker --version
    docker compose version
    df -h /
    if command -v free >/dev/null 2>&1; then
      free -h
    fi
    echo "Production deployment prerequisites, Caddyfile, and Compose overlays are valid (profile=$PRODUCTION_RESOURCE_PROFILE)."
  }

  # Never let a rejected command hide the log of an active deployment.
  case "$COMMAND" in
    bootstrap|deploy|update|rollback|restore|prune|reload-caddy|start)
      acquire_mutation_lock
      run_with_operation_log "$@"
      ;;
    backup|stop) acquire_mutation_lock ;;
  esac

  case "$COMMAND" in
    bootstrap)    bootstrap ;;
    deploy)       deploy_current_revisions ;;
    update)       update_repositories_and_deploy "${@:2}" ;;
    rollback)     rollback_release "${2:-previous}" ;;
    releases)     list_releases ;;
    reload-caddy) reload_caddy_gateway ;;
    doctor)       doctor ;;
    config)
      validate_config
      echo "All production Compose configurations are valid (profile=$PRODUCTION_RESOURCE_PROFILE)."
      ;;
    status)       show_status ;;
    logs)         show_logs "${2:-all}" 0 ;;
    follow)       show_logs "${2:-all}" 1 ;;
    deploy-log)   show_deploy_log "${2:-}" ;;
    backup)       create_backup "${2:-$BACKUP_ROOT}" ;;
    restore)      restore_backup "${2:-}" "${3:-}" ;;
    prune)        prune_resources ;;
    stop)         stop_stack ;;
    start)        start_existing_images ;;
    help|-h|--help) usage ;;
    *)
      echo "Unknown command: $COMMAND" >&2
      usage >&2
      exit 1
      ;;
  esac
}

main "$@"

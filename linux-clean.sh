#!/usr/bin/env bash
set -Eeuo pipefail

readonly SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_FILE="${CONFIG_FILE:-${SCRIPT_DIR}/linux-clean.conf}"
DRY_RUN=0
ARTIFACTS_ONLY=0
VERBOSE=0

usage() {
  cat <<'USAGE'
用法: linux-clean.sh [选项]

选项:
  --dry-run       预览将执行的操作，不实际清理
  --artifacts-only 只检查/清理登记的数据库副本和备份
  --config FILE   指定配置文件
  --verbose       输出更详细日志
  -h, --help      显示帮助
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --artifacts-only)
      ARTIFACTS_ONLY=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --config)
      CONFIG_FILE="${2:?缺少配置文件路径}"
      shift 2
      ;;
    --verbose)
      VERBOSE=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "未知参数: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -r "$CONFIG_FILE" ]]; then
  # shellcheck source=/dev/null
  source "$CONFIG_FILE"
else
  echo "配置文件不可读: $CONFIG_FILE" >&2
  exit 1
fi

LOG_DIR="${LOG_DIR:-/var/log/linux-clean}"
if [[ "$DRY_RUN" -eq 0 ]]; then
  mkdir -p "$LOG_DIR"
  exec > >(tee -a "${LOG_DIR}/linux-clean-$(date +%F).log") 2>&1
fi

log() {
  printf '[%s] %s\n' "$(date '+%F %T')" "$*"
}

debug() {
  if [[ "$VERBOSE" -eq 1 ]]; then
    log "$*"
  fi
}

run() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    printf '[DRY-RUN]'
    printf ' %q' "$@"
    printf '\n'
    return 0
  fi
  debug "执行: $*"
  "$@"
}

exists_cmd() {
  command -v "$1" >/dev/null 2>&1
}

size_of() {
  du -sh "$@" 2>/dev/null || true
}

safe_rm_path() {
  local path="$1"
  [[ -e "$path" ]] || return 0

  case "$path" in
    /root/.cache/*|/root/.npm/_cacache|/root/.npm/_npx|/root/.codex/backup/*|/home/*/*/.next/dev)
      log "删除: $path ($(size_of "$path" | awk '{print $1}'))"
      run rm -rf -- "$path"
      ;;
    *)
      log "跳过不在安全白名单内的路径: $path"
      ;;
  esac
}

clean_apt() {
  [[ "${CLEAN_APT:-0}" == "1" ]] || return 0
  exists_cmd apt-get || return 0
  log "清理 apt 缓存"
  run apt-get clean
  run rm -rf -- /var/lib/apt/lists/partial/* /var/cache/apt/archives/*.deb
}

clean_npm() {
  [[ "${CLEAN_NPM:-0}" == "1" ]] || return 0
  if exists_cmd npm; then
    log "清理 npm 缓存"
    run npm cache clean --force
  else
    safe_rm_path "/root/.npm/_cacache"
  fi
  safe_rm_path "/root/.npm/_npx"
}

clean_pip() {
  [[ "${CLEAN_PIP:-0}" == "1" ]] || return 0
  log "清理 pip 缓存"
  safe_rm_path "/root/.cache/pip"
}

clean_go_cache() {
  [[ "${CLEAN_GO_CACHE:-0}" == "1" ]] || return 0
  if exists_cmd go; then
    log "清理 Go build/test 缓存"
    run go clean -cache -testcache
  else
    safe_rm_path "/root/.cache/go-build"
  fi
  safe_rm_path "/tmp/go-build"
}

clean_journal() {
  local size="${JOURNAL_VACUUM_SIZE:-}"
  [[ -n "$size" ]] || return 0
  exists_cmd journalctl || return 0
  log "压缩 systemd journal 到: $size"
  run journalctl --vacuum-size="$size"
}

clean_docker_builder() {
  [[ "${CLEAN_DOCKER_BUILDER:-0}" == "1" ]] || return 0
  exists_cmd docker || return 0
  log "清理 Docker build cache"
  run docker builder prune -af
}

clean_docker_images() {
  [[ "${CLEAN_DOCKER_IMAGES:-0}" == "1" ]] || return 0
  exists_cmd docker || return 0
  local until="${DOCKER_IMAGE_PRUNE_UNTIL:-168h}"
  log "清理未使用 Docker 镜像，过滤: until=$until"
  run docker image prune -af --filter "until=$until"
}

clean_docker_system() {
  [[ "${CLEAN_DOCKER_SYSTEM:-0}" == "1" ]] || return 0
  exists_cmd docker || return 0
  local until="${DOCKER_SYSTEM_PRUNE_UNTIL:-168h}"
  log "清理未使用 Docker 资源，不清理 volume，过滤: until=$until"
  run docker system prune -af --filter "until=$until"
}

clean_docker_volumes() {
  [[ "${CLEAN_DOCKER_VOLUMES:-0}" == "1" ]] || return 0
  exists_cmd docker || return 0
  log "清理未使用 Docker volume，过滤: label!=keep"
  run docker volume prune -f --filter "label!=keep"
}

truncate_docker_logs() {
  local threshold_mb="${DOCKER_LOG_TRUNCATE_OVER_MB:-0}"
  [[ "$threshold_mb" =~ ^[0-9]+$ ]] || return 0
  [[ "$threshold_mb" -gt 0 ]] || return 0
  [[ -d /var/lib/docker/containers ]] || return 0

  local threshold_bytes=$((threshold_mb * 1024 * 1024))
  log "截断超过 ${threshold_mb}MB 的 Docker json 日志"
  while IFS= read -r -d '' file; do
    local bytes
    bytes="$(stat -c '%s' "$file" 2>/dev/null || echo 0)"
    if [[ "$bytes" -gt "$threshold_bytes" ]]; then
      log "截断: $file ($((bytes / 1024 / 1024))MB)"
      if [[ "$DRY_RUN" -eq 1 ]]; then
        printf '[DRY-RUN] : > %q\n' "$file"
      else
        : > "$file"
      fi
    fi
  done < <(find /var/lib/docker/containers -type f -name '*-json.log' -print0 2>/dev/null)
}

truncate_files_by_size() {
  local threshold_mb="$1"
  shift
  [[ "$threshold_mb" =~ ^[0-9]+$ ]] || return 0
  [[ "$threshold_mb" -gt 0 ]] || return 0

  local threshold_bytes=$((threshold_mb * 1024 * 1024))
  local file bytes
  shopt -s nullglob globstar
  for pattern in "$@"; do
    for file in $pattern; do
      [[ -f "$file" ]] || continue
      bytes="$(stat -c '%s' "$file" 2>/dev/null || echo 0)"
      if [[ "$bytes" -gt "$threshold_bytes" ]]; then
        log "截断: $file ($((bytes / 1024 / 1024))MB)"
        if [[ "$DRY_RUN" -eq 1 ]]; then
          printf '[DRY-RUN] : > %q\n' "$file"
        else
          : > "$file"
        fi
      fi
    done
  done
  shopt -u nullglob globstar
}

clean_tmp_by_age() {
  if [[ "${TMP_RETENTION_DAYS:-0}" != "0" ]]; then
    log "拒绝全局 /tmp 清理：旧功能已移除；请使用登记清单，保护 MySQL/PHP socket"
  fi
}

clean_globs() {
  shopt -s nullglob globstar
  local item
  for pattern in "${CLEAN_GLOBS[@]:-}"; do
    for item in $pattern; do
      safe_rm_path "$item"
    done
  done
  for pattern in "${EXTRA_CLEAN_GLOBS[@]:-}"; do
    for item in $pattern; do
      safe_rm_path "$item"
    done
  done
  shopt -u nullglob globstar
}

clean_codex_backups() {
  local keep="${CODEX_BACKUP_KEEP_LATEST:-0}"
  local dir="${CODEX_BACKUP_DIR:-/root/.codex/backup}"
  [[ "$keep" =~ ^[0-9]+$ ]] || return 0
  [[ "$keep" -gt 0 ]] || return 0
  [[ -d "$dir" ]] || return 0

  log "清理 Codex 旧备份，保留最近 ${keep} 个: $dir"
  mapfile -t backups < <(find "$dir" -mindepth 1 -maxdepth 1 -type d -printf '%T@\t%p\n' 2>/dev/null | sort -nr | cut -f2-)
  local index=0
  local backup
  for backup in "${backups[@]}"; do
    index=$((index + 1))
    if [[ "$index" -gt "$keep" ]]; then
      safe_rm_path "$backup"
    fi
  done
}

clean_codex_logs() {
  local threshold_mb="${CODEX_LOG_TRUNCATE_OVER_MB:-0}"
  [[ "$threshold_mb" =~ ^[0-9]+$ ]] || return 0
  [[ "$threshold_mb" -gt 0 ]] || return 0
  log "截断超过 ${threshold_mb}MB 的 Codex 日志"
  truncate_files_by_size "$threshold_mb" "${CODEX_LOG_GLOBS[@]:-}"
}

vacuum_codex_sqlite() {
  [[ "${CODEX_SQLITE_VACUUM:-0}" == "1" ]] || return 0
  exists_cmd sqlite3 || {
    log "跳过 Codex sqlite 压缩：未安装 sqlite3"
    return 0
  }

  local threshold_mb="${CODEX_SQLITE_VACUUM_OVER_MB:-0}"
  [[ "$threshold_mb" =~ ^[0-9]+$ ]] || return 0
  [[ "$threshold_mb" -gt 0 ]] || return 0

  local threshold_bytes=$((threshold_mb * 1024 * 1024))
  local db bytes
  shopt -s nullglob globstar
  log "压缩超过 ${threshold_mb}MB 的 Codex sqlite 数据库"
  for pattern in "${CODEX_SQLITE_GLOBS[@]:-}"; do
    for db in $pattern; do
      [[ -f "$db" ]] || continue
      bytes="$(stat -c '%s' "$db" 2>/dev/null || echo 0)"
      if [[ "$bytes" -gt "$threshold_bytes" ]]; then
        log "VACUUM: $db ($((bytes / 1024 / 1024))MB)"
        run sqlite3 "$db" "PRAGMA busy_timeout=5000; PRAGMA optimize; VACUUM;"
      fi
    done
  done
  shopt -u nullglob globstar
}

clean_codex_sessions() {
  local days="${CODEX_SESSION_RETENTION_DAYS:-0}"
  local dir="${CODEX_SESSION_DIR:-/root/.codex/sessions}"
  [[ "$days" =~ ^[0-9]+$ ]] || return 0
  [[ "$days" -gt 0 ]] || return 0
  [[ -d "$dir" ]] || return 0

  log "清理超过 ${days} 天的 Codex 会话历史: $dir"
  run find "$dir" -type f -name '*.jsonl' -mtime "+$days" -delete
  run find "$dir" -type d -empty -delete
}

clean_old_backups() {
  if [[ "${BACKUP_RETENTION_DAYS:-0}" != "0" ]]; then
    log "旧 BACKUP_GLOBS 清理接口已停用；请迁入 artifact-policy.json，校验最新备份后再清理"
  fi
}

clean_registered_artifacts() {
  [[ "${ARTIFACT_CLEAN_ENABLED:-0}" == "1" ]] || return 0
  local policy="${ARTIFACT_POLICY_FILE:-${SCRIPT_DIR}/artifact-policy.json}"
  local audit_dir="${ARTIFACT_AUDIT_DIR:-/var/log/linux-clean/artifacts}"
  if ! exists_cmd python3; then
    log "登记清理失败：未安装 python3"
    return 1
  fi
  local args=("${SCRIPT_DIR}/artifact-cleaner.py" --policy "$policy" --audit-dir "$audit_dir")
  if [[ "$DRY_RUN" -eq 0 ]]; then args+=(--apply); fi
  log "按登记清单检查数据库副本和备份"
  python3 "${args[@]}"
}

report_disk() {
  log "磁盘概况"
  df -h / || true
}

main() {
  log "linux-clean 开始，配置: $CONFIG_FILE，dry-run: $DRY_RUN"
  report_disk
  if [[ "$ARTIFACTS_ONLY" -eq 1 ]]; then
    clean_registered_artifacts
    report_disk
    log "登记清理完成"
    return
  fi
  clean_registered_artifacts
  clean_apt
  clean_npm
  clean_pip
  clean_go_cache
  clean_journal
  truncate_docker_logs
  clean_docker_builder
  clean_docker_images
  clean_docker_system
  clean_docker_volumes
  clean_globs
  clean_tmp_by_age
  clean_codex_backups
  clean_codex_logs
  vacuum_codex_sqlite
  clean_codex_sessions
  clean_old_backups
  report_disk
  log "linux-clean 完成"
}

main "$@"

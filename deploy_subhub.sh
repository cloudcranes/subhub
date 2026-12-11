#!/usr/bin/env bash
# SubHub 上线脚本 —— 需以 root 执行：sudo bash deploy_subhub.sh
#
# 首选路径：应用中心标准安装/升级（appcenter-cli install-fpk），自动处理启停/数据迁移/回滚。
# 备选路径：--manual 直接把干净代码精确铺进 APPDEST 再重启（脚本自带快照+备份+回滚）。
#
# 用法：
#   sudo bash deploy_subhub.sh                # 首选：install-fpk 标准升级
#   sudo bash deploy_subhub.sh --manual       # 备选：手动铺代码
set -uo pipefail

FPK_DIR="/vol3/1000/code/movies/fpk"
FPK_FILE="$FPK_DIR/subhub.fpk"
APPDEST="/vol1/@appcenter/subhub"
PKGVAR="/vol1/@appdata/subhub"
STAMP="$(date +%Y%m%d-%H%M%S)"
SNAP_TAG="deploy-$STAMP"
BACKUP="/vol1/@appdata/subhub-backup/deploy-$STAMP"
PORT="$(grep -E '^[[:space:]]*(export[[:space:]]+)?PORT[[:space:]]*=' "$PKGVAR/.env" 2>/dev/null | tail -1 | sed -E 's/^[^=]*=//' | tr -d '[:space:]\"')"; PORT="${PORT:-8788}"
HEALTH="http://127.0.0.1:${PORT}/api/health"

log(){ echo "[deploy] $*"; }
die(){ echo "[deploy] ERROR: $*" >&2; exit 1; }
[ "$(id -u)" = "0" ] || die "必须以 root 运行：sudo bash $0"

snapshot_and_backup(){
  log "btrfs 快照 $SNAP_TAG"
  btrfs subvolume show "$PKGVAR" >/dev/null 2>&1 && \
    btrfs subvolume snapshot -r "$PKGVAR" "${PKGVAR}-snap-$SNAP_TAG" && log "快照=${PKGVAR}-snap-$SNAP_TAG" || \
    log "⚠ 非独立 subvolume，跳过 btrfs"
  log "数据备份 → $BACKUP"
  mkdir -p "$BACKUP"
  # D-4：配置/令牌直接 cp；数据库改用 SQLite 在线备份 API（sqlite3 .backup），
  # 避免服务仍在运行时 cp 正在写入的 subhub.db+wal+shm 得到不一致快照。
  for f in .env access_token.txt; do
    [ -e "$PKGVAR/$f" ] && cp -a "$PKGVAR/$f" "$BACKUP/" 2>/dev/null || true
  done
  if [ -e "$PKGVAR/subhub.db" ]; then
    if command -v sqlite3 >/dev/null 2>&1; then
      sqlite3 "$PKGVAR/subhub.db" ".backup '$BACKUP/subhub.db'" 2>/dev/null \
        && log "数据库已用 sqlite3 .backup 一致性备份" \
        || { cp -a "$PKGVAR/subhub.db" "$BACKUP/" 2>/dev/null || true; log "⚠ sqlite3 .backup 失败，回退 cp（可能不一致）"; }
    else
      cp -a "$PKGVAR/subhub.db" "$PKGVAR/subhub.db-wal" "$PKGVAR/subhub.db-shm" "$BACKUP/" 2>/dev/null || true
      log "⚠ 无 sqlite3，回退 cp 数据库文件（可能不一致）"
    fi
  fi
  [ -d "$PKGVAR/data" ] && cp -a "$PKGVAR/data" "$BACKUP/data" 2>/dev/null || true
  log "已备份：$(ls -1 "$BACKUP" 2>/dev/null | tr '\n' ' ')"
}

verify_health(){
  local body=""
  for i in $(seq 1 20); do
    body="$(curl -fsS -m 3 "$HEALTH" 2>/dev/null || true)"
    echo "$body" | grep -q '"ok": *true' && { log "✅ 健康：$body"; return 0; }
    sleep 2
  done
  log "❌ 健康校验失败（最后响应：${body:-<空>}）"
  return 1
}

# ═══════════════════════════════════════════════════════════════════════════
# 首选：应用中心 install-fpk 标准升级
# ═══════════════════════════════════════════════════════════════════════════
if [ "${1:-}" != "--manual" ]; then
  [ -f "$FPK_FILE" ] || die "找不到 fpk：$FPK_FILE（先跑 python3 $FPK_DIR/build_clean.py）"
  snapshot_and_backup
  log "应用中心安装：appcenter-cli install-fpk $FPK_FILE"
  OUT="$(appcenter-cli install-fpk "$FPK_FILE" 2>&1)"; RC=$?
  echo "$OUT"
  if [ $RC -ne 0 ]; then
    if echo "$OUT" | grep -q "manual install"; then
      log "需先启用手动安装：appcenter-cli manual-install enable"
      appcenter-cli manual-install enable || die "开启手动安装失败"
      appcenter-cli install-fpk "$FPK_FILE" || die "install-fpk 仍失败，已备份，可回滚 ${PKGVAR}-snap-$SNAP_TAG"
    else
      die "install-fpk 失败，已备份，可回滚 ${PKGVAR}-snap-$SNAP_TAG"
    fi
  elif echo "$OUT" | grep -q "is installed"; then
    # 实测：应用中心对「已安装」应用只校验版本，不替换文件、不重启（manifest 版本 bump 也不行）。
    log "⚠ 应用中心回了 is installed —— 很可能并未升级；若健康校验失败请改用 --manual"
  fi
  verify_health || die "安装完成但健康校验失败（若上面提示 is installed，请改用 sudo bash $0 --manual）；快照 ${PKGVAR}-snap-$SNAP_TAG"
  log "上线成功（install-fpk）。代码=${APPDEST} 数据=${PKGVAR}"
  exit 0
fi

# ═══════════════════════════════════════════════════════════════════════════
# 备选：--manual 手动精确铺代码（不 --delete 运行时资产）
# ═══════════════════════════════════════════════════════════════════════════
log "== 手动铺代码模式 =="
[ -d "$FPK_DIR/app" ] || die "源码目录不存在：$FPK_DIR/app"
snapshot_and_backup


# A-17：只保留最近 3 份备份（deploy-<stamp>），避免多次部署吃满磁盘。
_prune_backups(){
  local dir; dir="$(dirname "$BACKUP")"
  ls -1dt "$dir"/deploy-* 2>/dev/null | tail -n +4 | while read -r old; do
    log "清理旧备份 ${old}"; rm -rf "$old" 2>/dev/null || true
  done
}
_prune_backups
log "备份当前代码 → $BACKUP/app.old"
mkdir -p "$BACKUP/app.old"; rsync -a "$APPDEST/" "$BACKUP/app.old/"

# 运行时资产排除（绝不覆盖/删除）
EXC=( --exclude='.env' --exclude='.env.example' --exclude='*.db' --exclude='*.db-wal' --exclude='*.db-shm' --exclude='*.db-*'
      --exclude='access_token.txt' --exclude='app.log*' --exclude='*.log' --exclude='*.log.lock'
      --exclude='*token*.json' --exclude='*cookie*.json' --exclude='*.login.json'
      --exclude='data/' --exclude='data.*' --exclude='*.sock' --exclude='*.lock'
      --exclude='__pycache__' --exclude='*.pyc' --exclude='.pytest_cache' --exclude='reports/' --exclude='tests/' )

# D-7：错开部署窗口与运行中的转存任务——停服前等待正在跑的 job 自然收尾（有界），
# 避免把进行中的转存一刀切断（续传可能失败/留下半套文件）。可用 DEPLOY_DRAIN_SECONDS 调整上限。
drain_inflight(){
  local max="${DEPLOY_DRAIN_SECONDS:-120}" waited=0 n=0
  [ -e "$PKGVAR/subhub.db" ] || return 0
  command -v sqlite3 >/dev/null 2>&1 || { log "⚠ 无 sqlite3，跳过在途任务排空检查"; return 0; }
  while [ "$waited" -lt "$max" ]; do
    n="$(sqlite3 "$PKGVAR/subhub.db" "SELECT count(*) FROM job WHERE status='running';" 2>/dev/null || echo 0)"
    n="${n:-0}"
    [ "$n" -eq 0 ] && { log "在途任务已排空（等待 ${waited}s）"; return 0; }
    log "在途任务 ${n} 个，等待收尾…（${waited}s/${max}s）"
    sleep 5; waited=$((waited+5))
  done
  log "⚠ 仍有 ${n} 个任务在跑，超时 ${max}s，继续部署（这些任务会被中断）"
}
drain_inflight
log "停服（应用中心）"
appcenter-cli stop subhub 2>/dev/null || { [ -f "$PKGVAR/app.pid" ] && kill -TERM "$(cat "$PKGVAR/app.pid")" 2>/dev/null; sleep 3; }

log "同步新代码 $FPK_DIR/app → $APPDEST"
# A-8：rsync 失败必须中止（此前不查退出码，半同步部署会被健康门误判「上线成功」）。
if ! rsync -a "${EXC[@]}" "$FPK_DIR/app/" "$APPDEST/"; then
  log "❌ rsync 同步 app 失败（退出码非 0），中止部署并回滚"
  appcenter-cli start subhub 2>/dev/null || true
  exit 1
fi
if [ -d "$FPK_DIR/config" ]; then
  mkdir -p "$APPDEST/config"
  if ! rsync -a "${EXC[@]}" "$FPK_DIR/config/" "$APPDEST/config/"; then
    log "❌ rsync 同步 config 失败，中止部署"
    exit 1
  fi
fi

# rsync -a 保留源码属主（Harness），必须归一到 root:root + 常规权限，否则应用中心拉起可能读不到。
log "修正属主与权限"
chown -R root:root "$APPDEST" 2>/dev/null || true
find "$APPDEST" -path "$APPDEST/venv" -prune -o -name '*.py' -exec chmod 644 {} + 2>/dev/null || true
find "$APPDEST" -path "$APPDEST/venv" -prune -o -type d -exec chmod 755 {} + 2>/dev/null || true

log "起服（应用中心）"
appcenter-cli start subhub 2>/dev/null || {
  ( cd "$APPDEST" && env SUBHUB_ENV="$PKGVAR/.env" SUBHUB_DB="$PKGVAR/subhub.db" SUBHUB_PREFIX="/app/subhub" PORT="$PORT" \
      "$PKGVAR/venv/bin/python" "$APPDEST/app.py" >> "$PKGVAR/subhub.log" 2>&1 & echo $! > "$PKGVAR/app.pid" )
}

if ! verify_health; then
  log "回滚代码…"
  appcenter-cli stop subhub 2>/dev/null || true; sleep 1
  rsync -a --delete "$BACKUP/app.old/" "$APPDEST/"
  appcenter-cli start subhub 2>/dev/null || true
  die "已回滚代码。数据回滚：cp -a $BACKUP/subhub.db* $PKGVAR/ 或快照 ${PKGVAR}-snap-$SNAP_TAG"
fi
log "上线成功（manual）。快照=${PKGVAR}-snap-$SNAP_TAG 备份=$BACKUP"

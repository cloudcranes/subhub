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
PORT="$(grep -E '^[[:space:]]*(export[[:space:]]+)?PORT[[:space:]]*=' "$PKGVAR/.env" 2>/dev/null | tail -1 | sed -E 's/^[^=]*=//; s/#.*$//' | tr -d '[:space:]\"')"

log(){ echo "[deploy] $*"; }
die(){ echo "[deploy] ERROR: $*" >&2; exit 1; }
[ "$(id -u)" = "0" ] || die "必须以 root 运行：sudo bash $0"

# R4-D P1-13：行尾注释/引号必须剥掉（已在上方 sed 里处理），且必须落在合法端口区间；
# 否则健康门会打错端口，把「服务其实正常」误判成失败并触发假回滚。
case "$PORT" in
  ''|*[!0-9]*) log "⚠ .env 里的 PORT 非数字（${PORT:-<空>}），回退 8788"; PORT=8788 ;;
esac
if [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
  log "⚠ PORT=$PORT 超出 1-65535，回退 8788"; PORT=8788
fi
HEALTH="http://127.0.0.1:${PORT}/api/health"

# 一致性备份/在途任务统计都要 python（venv 优先，其次系统 python3）。
_find_py(){
  if [ -x "${PKGVAR}/venv/bin/python" ]; then echo "${PKGVAR}/venv/bin/python"; return 0; fi
  if command -v python3 >/dev/null 2>&1; then command -v python3; return 0; fi
  return 1
}

snapshot_and_backup(){
  log "btrfs 快照 $SNAP_TAG"
  btrfs subvolume show "$PKGVAR" >/dev/null 2>&1 && \
    btrfs subvolume snapshot -r "$PKGVAR" "${PKGVAR}-snap-$SNAP_TAG" && log "快照=${PKGVAR}-snap-$SNAP_TAG" || \
    log "⚠ 非独立 subvolume，跳过 btrfs"
  log "数据备份 → $BACKUP"
  mkdir -p "$BACKUP" || die "无法创建备份目录 $BACKUP"
  # R4-D P1-1：数据库必须做一致性备份（python sqlite3.backup + PRAGMA integrity_check），
  # 失败即中止部署——不再用「cp 热拷贝 + || true」把不一致快照当成功（实测本机无 sqlite3，
  # 旧路径每次都退化成热拷贝 WAL）。
  # 配置/令牌/cookie 一并纳入备份（R4-D P2-2），保证回滚清单完整。
  local f _py
  for f in .env access_token.txt .pan123_device.json; do
    if [ -e "$PKGVAR/$f" ]; then
      cp -a "$PKGVAR/$f" "$BACKUP/" || die "备份 $f 失败，中止部署"
    fi
  done
  for f in "$PKGVAR"/*token*.json "$PKGVAR"/*cookie*.json "$PKGVAR"/*.login.json; do
    [ -e "$f" ] || continue
    cp -a "$f" "$BACKUP/" || die "备份 $(basename "$f") 失败，中止部署"
  done
  if [ -e "$PKGVAR/subhub.db" ]; then
    _py="$(_find_py)" || _py=""
    [ -n "$_py" ] || die "找不到可用 python（${PKGVAR}/venv/bin/python 或 python3），无法做一致性数据库备份；中止部署"
    if "$_py" - "$PKGVAR/subhub.db" "$BACKUP/subhub.db" <<'PYEOF'
import sqlite3, sys
src, dst = sys.argv[1], sys.argv[2]
s = sqlite3.connect(src)
try:
    d = sqlite3.connect(dst)
    try:
        s.backup(d)
    finally:
        d.close()
finally:
    s.close()
c = sqlite3.connect(dst)
try:
    ok = c.execute("PRAGMA integrity_check").fetchone()[0]
finally:
    c.close()
print("integrity_check=%s" % ok)
sys.exit(0 if ok == "ok" else 3)
PYEOF
    then
      log "数据库已一致性备份并通过 integrity_check"
    else
      rm -f "$BACKUP/subhub.db" 2>/dev/null || true
      die "数据库一致性备份失败或 integrity_check 未通过，已中止部署（服务未动）"
    fi
  fi
  if [ -d "$PKGVAR/data" ]; then
    cp -a "$PKGVAR/data" "$BACKUP/data" || die "备份 data/ 失败，中止部署"
  fi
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
      --exclude='__pycache__' --exclude='*.pyc' --exclude='.pytest_cache' --exclude='reports/' --exclude='tests/'
      # R4-B P2-4：补齐私钥/证书/备份/派生 env，避免把开发树的敏感副本铺进 APPDEST。
      --exclude='.env.*' --exclude='*.pem' --exclude='*.key' --exclude='id_rsa*'
      --exclude='*.bak' --exclude='*.crt' --exclude='*.cer' )

# R4-D P1-5/P1-6：任何同步失败或健康失败都必须「先回滚代码、再起服」，并复核健康；
# 旧实现 config 分支既不起服也不回滚（服务被留在停机态），回滚 rsync 也不查退出码。
_rollback_code(){
  log "回滚代码到 $BACKUP/app.old"
  appcenter-cli stop subhub 2>/dev/null || true; sleep 1
  if ! rsync -a --delete "$BACKUP/app.old/" "$APPDEST/"; then
    log "❌ 回滚 rsync 失败，APPDEST 可能处于新旧混合状态，需人工介入"
    return 1
  fi
  chown -R root:root "$APPDEST" 2>/dev/null || true
  find "$APPDEST" -path "$APPDEST/venv" -prune -o -name '*.py' -exec chmod 644 {} + 2>/dev/null || true
  find "$APPDEST" -path "$APPDEST/venv" -prune -o -type d -exec chmod 755 {} + 2>/dev/null || true
  appcenter-cli start subhub 2>/dev/null || true
  return 0
}

# D-7：错开部署窗口与运行中的转存任务——停服前等待正在跑的 job 自然收尾（有界），
# 避免把进行中的转存一刀切断（续传可能失败/留下半套文件）。可用 DEPLOY_DRAIN_SECONDS 调整上限。
drain_inflight(){
  local max="${DEPLOY_DRAIN_SECONDS:-120}" waited=0 n=0 _py
  [ -e "$PKGVAR/subhub.db" ] || return 0
  # R4-D P1-3：本机无 sqlite3 时旧实现直接跳过排空（D-7 在本机等于没生效）。
  # 改用 python 读库；读失败必须如实告警并放弃检查，不能当成 0 立刻宣布「已排空」。
  _py="$(_find_py)" || { log "⚠ 找不到 python，无法统计在途任务；跳过排空（在途转存会被中断）"; return 0; }
  while [ "$waited" -lt "$max" ]; do
    if ! n="$("$_py" -c 'import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
try:
    print(c.execute("SELECT count(*) FROM job WHERE status=?", ("running",)).fetchone()[0])
finally:
    c.close()' "$PKGVAR/subhub.db" 2>/dev/null)"; then
      log "⚠ 读取在途任务数失败（DB 忙或表结构变化），放弃排空检查并继续部署（在途转存会被中断）"
      return 0
    fi
    case "$n" in
      ''|*[!0-9]*) log "⚠ 在途任务数返回异常值「$n」，放弃排空检查并继续部署"; return 0 ;;
    esac
    [ "$n" -eq 0 ] && { log "在途任务已排空（等待 ${waited}s）"; return 0; }
    log "在途任务 ${n} 个，等待收尾…（${waited}s/${max}s）"
    sleep 5; waited=$((waited+5))
  done
  log "⚠ 仍有 ${n} 个任务在跑，超时 ${max}s，继续部署（这些任务会被中断）"
}
drain_inflight
log "停服（应用中心）"
appcenter-cli stop subhub 2>/dev/null || { [ -f "$PKGVAR/app.pid" ] && kill -TERM "$(cat "$PKGVAR/app.pid")" 2>/dev/null; sleep 3; }
# R4-D P1-4：停服后必须确认端口真的释放，否则 rsync 会把新代码铺进仍在运行的服务目录
# （半新半旧的代码树 + 双实例）。
_wait_i=0
while [ "$_wait_i" -lt 30 ]; do
  if ! (exec 3<>"/dev/tcp/127.0.0.1/$PORT") 2>/dev/null; then break; fi
  sleep 1; _wait_i=$((_wait_i+1))
done
if [ "$_wait_i" -ge 30 ]; then
  log "❌ 停服后端口 $PORT 仍在监听（等了 30s），中止部署并恢复服务"
  appcenter-cli start subhub 2>/dev/null || true
  exit 1
fi
log "已确认服务停止（端口 $PORT 不再监听，等待 ${_wait_i}s）"

log "同步新代码 $FPK_DIR/app → $APPDEST"
# A-8：rsync 失败必须中止（此前不查退出码，半同步部署会被健康门误判「上线成功」）。
if ! rsync -a "${EXC[@]}" "$FPK_DIR/app/" "$APPDEST/"; then
  log "❌ rsync 同步 app 失败（退出码非 0），回滚代码后中止部署"
  _rollback_code || true
  verify_health || log "⚠ 回滚后健康校验失败，需人工介入"
  exit 1
fi
if [ -d "$FPK_DIR/config" ]; then
  mkdir -p "$APPDEST/config"
  if ! rsync -a "${EXC[@]}" "$FPK_DIR/config/" "$APPDEST/config/"; then
    log "❌ rsync 同步 config 失败，回滚代码后中止部署"
    _rollback_code || true
    verify_health || log "⚠ 回滚后健康校验失败，需人工介入"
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
  log "健康校验失败，回滚代码…"
  if _rollback_code; then
    if verify_health; then
      log "✅ 已回滚并恢复健康"
    else
      log "❌ 回滚后健康校验仍失败，需人工介入（APPDEST=$APPDEST）"
    fi
  fi
  die "已回滚代码。数据回滚：cp -a $BACKUP/subhub.db* $PKGVAR/ 或快照 ${PKGVAR}-snap-$SNAP_TAG"
fi
log "上线成功（manual）。快照=${PKGVAR}-snap-$SNAP_TAG 备份=$BACKUP"

"""SQLite 存储：网盘订阅 + 任务日志。"""
import sqlite3, os, time, json, threading

from core import log
from contextlib import contextmanager


def _resolve_db_path():
    """数据库路径必须由 SUBHUB_DB 显式给出。

    历史版本在缺失时回退到 app/subhub.db（APPDEST 内），手动 `python3 app.py`
    或测试会分裂出第二个库，且 appcenter 升级即丢。这里改为：
    - 有 SUBHUB_DB → 用它；
    - 否则用 SUBHUB_ENV 同目录的 subhub.db（PKGVAR，升级不丢）；
    - 都没有（裸跑无环境）→ 抛错，由调用方给出清晰提示，绝不静默落 APPDEST。
    """
    p = (os.environ.get("SUBHUB_DB") or "").strip()
    if p:
        return p
    env = (os.environ.get("SUBHUB_ENV") or "").strip()
    if env:
        d = os.path.dirname(os.path.abspath(env))
        if d and d != "/":
            return os.path.join(d, "subhub.db")
    raise RuntimeError(
        "SUBHUB_DB 未设置：拒绝回退到 APPDEST/app/subhub.db（升级即丢）。"
        "请显式设置 SUBHUB_DB（或至少 SUBHUB_ENV）指向持久化目录。")


_DB = _resolve_db_path()
_SCHEMA_VERSION = 1  # PRAGMA user_version：init() 完成后写入，用于判断库是否已初始化
# R3-P0-4：本进程启动时刻（wall clock）。cleanup_orphan_runs 用它跳过「本进程启动之后才创建的
# running job」——这些 job 必然由本进程在跑，绝不该被当成上次崩溃遗留而误杀（D1-P2-6 周期化回归）。
_BOOT_TS = time.time()
_lock = threading.Lock()
_TLS = threading.local()  # 线程本地连接复用 + 事务深度（见 _tls_conn / connx）

def _apply_conn_pragmas(c):
    """D6-P2-3：所有连接（含 downloader 自建）统一同一套 PRAGMA，避免两套连接策略。"""
    for _sql in (
        "PRAGMA busy_timeout=30000",
        # WAL 下 synchronous=NORMAL 是官方推荐：崩溃最多丢最后一个事务，不会损坏库，
        # 写入快很多；此前自建连接未设，默认 FULL 每次提交都 fsync。
        "PRAGMA synchronous=NORMAL",
        "PRAGMA foreign_keys=ON",
    ):
        try:
            c.execute(_sql)
        except Exception:
            pass
    return c


def conn():
    # timeout/busy_timeout：并发写时排队等锁，而不是立刻抛 "database is locked"
    c = sqlite3.connect(_DB, timeout=30, check_same_thread=False)
    c.row_factory = sqlite3.Row
    return _apply_conn_pragmas(c)


def _db_file_id():
    """当前 DB 文件的 (dev, ino) 标识；文件不存在返回 None（用于检测测试重置/替换）。"""
    try:
        st = os.stat(_DB)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def _tls_conn():
    """取本线程复用的连接；若底层 DB 文件已被替换/删除（如测试 fresh_db 重置）则重建。"""
    c = getattr(_TLS, "c", None)
    fid = _db_file_id()
    if c is not None and fid is not None and getattr(_TLS, "fid", None) == fid:
        return c
    if c is not None:
        try:
            c.close()
        except Exception:
            pass
    c = conn()
    _TLS.c = c
    _TLS.fid = _db_file_id()
    return c


@contextmanager
def connx():
    """事务上下文（线程本地连接复用 + 深度感知 SAVEPOINT 嵌套事务）。

    - 同一线程复用同一连接；最外层（depth==0）用 BEGIN/COMMIT/ROLLBACK。
    - 嵌套（depth>0）用 SAVEPOINT/RELEASE/ROLLBACK TO：内层异常只回滚到自身存档点，
      不再提前提交、也不会破坏外层事务；是否最终提交仍由最外层决定（A-10）。
    - 不再在 finally 关闭连接（复用）；需要独占连接的调用方（如 downloader）请直接用 conn()。
    - 若底层 DB 文件被替换/删除（测试 fresh_db），_tls_conn 自动重建连接，保证隔离。
    """
    c = _tls_conn()
    depth = getattr(_TLS, "depth", 0)
    _TLS.depth = depth + 1
    if depth == 0:
        # 最外层：确保有一个显式事务，供内层 SAVEPOINT 挂靠；RELEASE 内层存档点不会提交。
        try:
            if not c.in_transaction:
                c.execute("BEGIN")
        except Exception:
            pass
        try:
            yield c
            c.commit()
        except Exception:
            try:
                c.rollback()
            except Exception:
                pass
            raise
        finally:
            _TLS.depth = depth
    else:
        sp = "sp_%d" % depth
        try:
            # A-23：SAVEPOINT 创建移入 try —— 即便创建本身失败，finally 也会把 _TLS.depth
            # 恢复回进入时的值，避免深度计数器泄漏导致后续事务全部错位。
            c.execute("SAVEPOINT " + sp)
            yield c
            c.execute("RELEASE " + sp)
        except Exception:
            try:
                c.execute("ROLLBACK TO " + sp)
                c.execute("RELEASE " + sp)
            except Exception:
                pass
            raise
        finally:
            _TLS.depth = depth


def _proc_start_time(pid):
    """读取进程启动时刻（/proc/<pid>/stat 第 22 字段，单位 clock tick），用于检测 pid 复用。"""
    try:
        with open("/proc/%d/stat" % int(pid), "r") as f:
            data = f.read()
        rest = data[data.rfind(")") + 2:].split()
        return rest[19] if len(rest) > 19 else None
    except Exception:
        return None


def current_owner():
    """当前进程的租约 owner 标识：pid + 启动时刻，二者合用可识别 pid 复用（R-01）。"""
    pid = os.getpid()
    st = _proc_start_time(pid)
    return "pid:%d:%s" % (pid, st or "")


def _pid_alive(owner):
    """判断租约 owner 对应的进程是否仍存活。

    兼容三种格式：'pid:<pid>'（旧版）、'pid:<pid>:<starttime>'（新版）、裸 '<pid>'。
    若记录了启动时刻，则即便 pid 仍在但启动时刻不同也视为已死（pid 被复用，原进程已退出），
    避免重启时把"活着的另一个进程"的租约当作有效而残留，或把已死进程的租约当作有效而卡死。
    """
    s = str(owner or "").strip()
    if s.startswith("pid:"):
        s = s[4:]
    parts = s.split(":")
    try:
        pid = int(parts[0])
    except Exception:
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except Exception:
        return False
    recorded = parts[1] if len(parts) > 1 else None
    if recorded:
        actual = _proc_start_time(pid)
        if actual is not None and actual != recorded:
            return False  # pid 被复用，原进程已退出
    return True


def cleanup_orphan_runs():
    """启动孤儿清理：释放上次进程崩溃/被杀留下的 running 租约，并复位残留中间态。

    - 只清理 run_owner 进程已不存在的行，避免误清仍在运行的另一个进程的租约。
    - 复位没有租约却停在 running/stopping 的残留状态（例如 stop 对未运行订阅误置）。
    - 把上次进程遗留的 running 任务（job）标记为 interrupted，避免任务中心永久"运行中"。
    """
    try:
        with _lock, connx() as c:
            rows = c.execute("SELECT id, run_owner FROM pan_sub WHERE run_started_at IS NOT NULL").fetchall()
            for r in rows:
                if not _pid_alive(r["run_owner"]):
                    c.execute(
                        "UPDATE pan_sub SET run_started_at=NULL, run_owner=NULL, "
                        "last_status=CASE WHEN last_status IN ('running','stopping') THEN 'interrupted' ELSE last_status END "
                        "WHERE id=?", (r["id"],))
            # 无租约的残留中间态复位：running→interrupted（曾运行被中断），stopping→空（从未真正运行）
            c.execute("UPDATE pan_sub SET last_status='interrupted' "
                      "WHERE run_started_at IS NULL AND last_status='running'")
            c.execute("UPDATE pan_sub SET last_status='' "
                      "WHERE run_started_at IS NULL AND last_status='stopping'")
            # A-09：只中断「归属进程已不存在」的 running job，避免多进程部署下误杀
            # 其它存活进程正在跑的任务。pan_run job 有 sid → 依据该订阅当前租约 owner
            # 是否存活判定；无 sid 的后台 job（如 reap_*，其守护线程已随进程终止）按旧语义中断。
            jrows = c.execute("SELECT id, sid, owner, remote_id, ts FROM job WHERE status='running'").fetchall()
            for jr in jrows:
                # R3-P0-4：本进程启动之后才建的 job 一定由本进程自己持有（ts 用 wall clock 的
                # "YYYY-MM-DD HH:MM:SS" 字符串，秒级精度），不可能是「上次进程遗留」→ 直接跳过，
                # 避免 D1-P2-6 周期化清理误杀正在跑的任务。留 60s 余量：job ts 是秒级截断且可能
                # 等于/略早于 _BOOT_TS 的小数秒，只有早于启动 60s 以上才算遗留。解析失败视为旧 job。
                try:
                    _jts = time.mktime(time.strptime(str(jr["ts"]), "%Y-%m-%d %H:%M:%S"))
                except Exception:
                    _jts = 0.0
                if _jts >= _BOOT_TS - 60:
                    continue
                _jsid = jr["sid"]
                try:
                    _jowner = jr["owner"]
                except Exception:
                    _jowner = ""
                try:
                    _jremote = (jr["remote_id"] or "")
                except Exception:
                    _jremote = ""
                _alive_owner = False
                if _jsid:
                    pr = c.execute("SELECT run_owner FROM pan_sub WHERE id=?", (_jsid,)).fetchone()
                    if pr and pr["run_owner"]:
                        try:
                            _alive_owner = bool(_pid_alive(pr["run_owner"]))
                        except Exception:
                            _alive_owner = False
                else:
                    # D-07：sid=0 的后台任务（本机 qBittorrent 磁力/CD2）没有订阅租约，改用 job.owner 判定。
                    # 只有记录归属进程已退出时才处理；仍存活的其它进程任务保持 running（reattach）。
                    if _jowner:
                        try:
                            _alive_owner = bool(_pid_alive(_jowner))
                        except Exception:
                            _alive_owner = False
                if _alive_owner:
                    continue
                # 有 remote_id 说明远端可能仍在运行（qbt/CD2/123 离线），标 orphaned 而非 interrupted，
                # 提示"远端可能仍在运行"，避免用户误以为已停而重复下载。
                if _jremote:
                    c.execute("UPDATE job SET status='orphaned', stage='failed', "
                              "message=CASE WHEN message IS NULL OR message='' THEN '进程重启失联，远端可能仍在运行' "
                              "ELSE message || '（进程重启失联，远端可能仍在运行）' END WHERE id=?", (jr["id"],))
                else:
                    c.execute("UPDATE job SET status='interrupted', "
                              "message=CASE WHEN message IS NULL OR message='' THEN '进程重启中断' "
                              "ELSE message || '（进程重启中断）' END WHERE id=?", (jr["id"],))
            # R5C-06：queued 行（预建后、worker 回写 running 前进程被杀，或批量投递中途崩溃）
            # 不在上面 running 扫描范围内，会永久停在「排队中」。ts 早于本次启动 60s 以上、
            # 且归属进程已不在（有 sid 看订阅租约，无 sid 看 job.owner）才判失败。
            qrows = c.execute("SELECT id, sid, owner, ts FROM job WHERE status='queued'").fetchall()
            for qr in qrows:
                try:
                    _qts = time.mktime(time.strptime(str(qr["ts"]), "%Y-%m-%d %H:%M:%S"))
                except Exception:
                    _qts = 0.0
                if _qts >= _BOOT_TS - 60:
                    continue
                _qsid = qr["sid"]
                _qowner = qr["owner"] or ""
                _qalive = False
                if _qsid:
                    pr = c.execute("SELECT run_owner FROM pan_sub WHERE id=?", (_qsid,)).fetchone()
                    if pr and pr["run_owner"]:
                        try:
                            _qalive = bool(_pid_alive(pr["run_owner"]))
                        except Exception:
                            _qalive = False
                elif _qowner:
                    try:
                        _qalive = bool(_pid_alive(_qowner))
                    except Exception:
                        _qalive = False
                if _qalive:
                    continue
                c.execute("UPDATE job SET status='fail', stage='failed', "
                          "message=CASE WHEN message IS NULL OR message='' THEN '重启前排队未执行' "
                          "ELSE message || '（重启前排队未执行）' END "
                          "WHERE id=? AND status='queued'", (qr["id"],))
    except Exception as e:
        # D1-P2-6：不再静默吞异常——孤儿清理失败需可观测，否则故障被掩盖。
        try:
            log.warn("db.cleanup_orphan_runs", e)
        except Exception:
            pass


def touch_pan_sub_run(sid, owner):
    """心跳续约：长任务运行期间定期刷新 run_started_at，避免租约过期被他人抢占。"""
    with _lock, connx() as c:
        c.execute("UPDATE pan_sub SET run_started_at=? WHERE id=? AND run_owner=?",
                  (time.time(), int(sid), str(owner or "")))


def init():
    # C-P2-21：读 user_version 与 _SCHEMA_VERSION 比较，做 schema 漂移检测（此前只写不读，
    # 每次 init 都全量跑迁移、无法发现版本不一致）。仅告警，不阻断（迁移本身仍幂等执行）。
    try:
        with connx() as _vc:
            _uv = int((_vc.execute("PRAGMA user_version").fetchone() or [0])[0] or 0)
        if _uv not in (0, _SCHEMA_VERSION):
            log.warn("db.init.schema_version", "user_version=%d != _SCHEMA_VERSION=%d（继续幂等迁移）" % (_uv, _SCHEMA_VERSION))
    except Exception as e:
        log.warn("db.init.schema_version_probe", e)
    # 包 _lock：init 会是唯一未持锁的写事务，与其他线程并发写会导致迁移与建表交错。
    with _lock, connx() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS pan_sub (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT, keyword TEXT, category TEXT, media_type TEXT DEFAULT 'tv',
            enabled INTEGER DEFAULT 1, interval_hours INTEGER DEFAULT 3,
            quality TEXT DEFAULT '2160p',
            last_run TEXT, last_status TEXT, created TEXT
        );
        CREATE TABLE IF NOT EXISTS job (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, kind TEXT, target TEXT, status TEXT, message TEXT, detail TEXT
        );
        CREATE TABLE IF NOT EXISTS download_task (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created TEXT, updated TEXT,
            source TEXT DEFAULT 'quark',
            share_id TEXT, stoken TEXT, fid TEXT, share_fid_token TEXT,
            file_name TEXT, size INTEGER DEFAULT 0, save_path TEXT,
            status TEXT DEFAULT 'queued',
            downloaded INTEGER DEFAULT 0, speed INTEGER DEFAULT 0, eta INTEGER DEFAULT 0,
            err TEXT, msg TEXT
        );
        CREATE TABLE IF NOT EXISTS notif (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, level TEXT, text TEXT, kind TEXT, target TEXT,
            read INTEGER DEFAULT 0
        );
        -- 阶段 A：文件级幂等台账（transferred_item）
        -- 作用：记录"哪个分享的哪个规范名已落到哪个 cd2 路径"，作为已入库的审计与跨分类查重依据。
        -- 注意：台账不替代 stat。台账命中但目标文件不存在时，按"被删需重入"处理并更新 ts。
        CREATE TABLE IF NOT EXISTS transferred_item (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            share_hash TEXT NOT NULL,
            source TEXT DEFAULT '',
            sid INTEGER DEFAULT 0,
            name TEXT NOT NULL,
            raw_name TEXT DEFAULT '',
            season INTEGER DEFAULT 0,
            episode INTEGER DEFAULT 0,
            category TEXT DEFAULT '',
            cd2_path TEXT DEFAULT '',
            file_id TEXT DEFAULT '',
            UNIQUE(share_hash, name)
        );
        CREATE INDEX IF NOT EXISTS idx_ti_path ON transferred_item(cd2_path);
        CREATE INDEX IF NOT EXISTS idx_ti_sid ON transferred_item(sid);
        CREATE INDEX IF NOT EXISTS idx_ti_name ON transferred_item(name);
        -- 订阅磁力补集幂等台账（magnet_ledger）
        -- 作用：记录「某订阅提交过哪个 info_hash」，避免同一磁力在下载未落库时
        -- 每轮重投（重复提交会被本机 qBittorrent 拒绝并让订阅永久失败）。
        CREATE TABLE IF NOT EXISTS magnet_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            sid INTEGER DEFAULT 0,
            info_hash TEXT NOT NULL,
            title TEXT DEFAULT '',
            status TEXT DEFAULT 'submitted',
            season INTEGER DEFAULT 0,
            episode INTEGER DEFAULT 0,
            job_id INTEGER DEFAULT 0,
            UNIQUE(sid, info_hash)
        );
        CREATE INDEX IF NOT EXISTS idx_ml_hash ON magnet_ledger(info_hash);
        CREATE INDEX IF NOT EXISTS idx_ml_sid ON magnet_ledger(sid);
        -- v2.42.0：人工集号纠偏记忆（媒体库改名 / 人工复核 → 后续自动换算复用）
        CREATE TABLE IF NOT EXISTS episode_correction (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            show_key TEXT NOT NULL,
            show_name TEXT DEFAULT '',
            season INTEGER DEFAULT 0,
            from_episode INTEGER DEFAULT 0,
            to_season INTEGER DEFAULT 0,
            to_episode INTEGER DEFAULT 0,
            source TEXT DEFAULT '',
            hits INTEGER DEFAULT 1,
            enabled INTEGER DEFAULT 1,
            UNIQUE(show_key, season, from_episode)
        );
        CREATE INDEX IF NOT EXISTS idx_ec_show ON episode_correction(show_key);
        """)
        # 兼容 2.42.x 旧库：纠偏记录增加启用开关（停用后不再参与自动换算）。
        try:
            _ecols = {r[1] for r in c.execute("PRAGMA table_info(episode_correction)")}
            if "enabled" not in _ecols:
                c.execute("ALTER TABLE episode_correction ADD COLUMN enabled INTEGER DEFAULT 1")
        except Exception as e:
            log.err("db.init.ec_enabled", e)
        try:  # WAL：读写并发更顺，降低「database is locked」
            c.execute("PRAGMA journal_mode=WAL")
        except Exception as e:
            log.warn("db.wal_pragma", e)
        # 阶段 A 尾巴：transferred_item 增加 job_id（关联产生该台账行的 job），幂等迁移 + 索引
        _tcols = {r[1] for r in c.execute("PRAGMA table_info(transferred_item)")}
        if "job_id" not in _tcols:
            try:
                c.execute("ALTER TABLE transferred_item ADD COLUMN job_id INTEGER DEFAULT 0")
            except Exception as e:
                log.warn("db.init.ti_job_id", e)
        try:
            c.execute("CREATE INDEX IF NOT EXISTS idx_ti_job ON transferred_item(job_id)")
        except Exception as e:
            log.warn("db.init.idx_ti_job", e)
        # 兼容旧库：job 增加 sid 列，便于按订阅精确查运行历史（U3-06）
        jcols = {r[1] for r in c.execute("PRAGMA table_info(job)")}
        if "sid" not in jcols:
            try:
                c.execute("ALTER TABLE job ADD COLUMN sid INTEGER DEFAULT 0")
            except Exception as e:
                log.warn("db.init.job_sid", e)
        # 阶段 A：job 增加 stage（4 态编排）与 review（人工复核标记）
        # stage: queued → running → organizing → done；失败分支 failed / manual_review
        if "stage" not in jcols:
            try:
                c.execute("ALTER TABLE job ADD COLUMN stage TEXT DEFAULT ''")
            except Exception as e:
                log.warn("db.init.job_stage", e)
        if "review" not in jcols:
            try:
                c.execute("ALTER TABLE job ADD COLUMN review INTEGER DEFAULT 0")
            except Exception as e:
                log.warn("db.init.job_review", e)
        # D-07：job 增加 remote_id（qbt hash / cd2 slot / 123 task id）与 owner（进程租约），
        # 供重启时对 sid=0 的后台下载任务 reattach / 标记 orphaned，避免"显示中断但远端仍在跑"。
        if "remote_id" not in jcols:
            try:
                c.execute("ALTER TABLE job ADD COLUMN remote_id TEXT DEFAULT ''")
            except Exception as e:
                log.warn("db.init.job_remote_id", e)
        if "owner" not in jcols:
            try:
                c.execute("ALTER TABLE job ADD COLUMN owner TEXT DEFAULT ''")
            except Exception as e:
                log.warn("db.init.job_owner", e)
        # A-23：补齐高频过滤/排序索引（幂等）。list_jobs(按 sid/status/kind)、
        # list_notifs(按 ts)、download_task(按 status) 均受益，避免全表扫描。
        for _ddl in (
            "CREATE INDEX IF NOT EXISTS idx_job_sid ON job(sid)",
            "CREATE INDEX IF NOT EXISTS idx_job_status ON job(status)",
            "CREATE INDEX IF NOT EXISTS idx_job_kind ON job(kind)",
            "CREATE INDEX IF NOT EXISTS idx_notif_ts ON notif(ts)",
            "CREATE INDEX IF NOT EXISTS idx_dt_status ON download_task(status)",
        ):
            try:
                c.execute(_ddl)
            except Exception as e:
                log.warn("db.init.index", e, _ddl)
        # 阶段 A 存量迁移：按 status 幂等回填 stage。
        # 关键修复（FIX-P1-1）：旧实现只补 stage 为空的行，导致历史上 status=skip/interrupted
        # 等未映射状态、却被 add_job 置为 'queued' 的行永远卡在 queued（实测 40 条脏数据）。
        # 现改为「所有终态/可映射状态一律按 status 覆盖 stage」，把卡住的行纠正到正确阶段。
        # D1-P2-26：先用一次廉价探测确认「是否存在需要纠正的行」，无则跳过整表重写，
        # 避免每次启动都全表 UPDATE；脏数据仍能在运行期被纠正。
        try:
            _need = c.execute(
                "SELECT 1 FROM job WHERE "
                "(status IN ('done','ok','uptodate','partial','dry') AND stage IS NOT 'done') OR "
                "(status IN ('fail','error','timeout','stopped','interrupted','nosource') AND stage IS NOT 'failed') OR "
                "(status='skip' AND stage IS NOT 'skipped') OR "
                "(status='pending' AND stage IS NOT 'queued') OR "
                "(status='manual_review' AND stage IS NOT 'manual_review') "
                "LIMIT 1").fetchone()
        except Exception as e:
            log.warn("db.init.stage_probe", e)
            _need = True  # 探测失败保守起见照常回填
        if _need:
            try:
                _term = ("done", "ok", "uptodate", "partial", "dry",
                         "fail", "error", "timeout", "stopped", "interrupted", "nosource",
                         "skip", "pending", "manual_review")
                c.execute(
                    "UPDATE job SET stage = CASE "
                    "WHEN status IN ('done','ok','uptodate','partial','dry') THEN 'done' "
                    "WHEN status IN ('fail','error','timeout','stopped','interrupted','nosource') THEN 'failed' "
                    "WHEN status='skip' THEN 'skipped' "
                    "WHEN status='pending' THEN 'queued' "
                    "WHEN status='manual_review' THEN 'manual_review' "
                    "ELSE stage END "
                    "WHERE status IN (%s)" % ",".join("?" * len(_term)),
                    _term)
            except Exception as e:
                log.warn("db.init.stage_backfill", e)
        # D-14：running 的 stage 跟随 status 归 'running'（含历史被写成 queued 的行就地修正，零迁移）。
        try:
            c.execute("UPDATE job SET stage='running' WHERE status='running' AND (stage IS NULL OR stage='' OR stage='queued')")
        except Exception as e:
            log.warn("db.init.running_stage", e)
        # 兼容旧库：补充「重命名正则 / 替换模板」列（用户可自定义改名规则）
        cols = {r[1] for r in c.execute("PRAGMA table_info(pan_sub)")}

        def _add_pan_col(name, decl):
            # FIX-P1-4：每个 ALTER 独立 try/except，避免并发/重复 init 时单条失败影响其余列迁移。
            if name in cols:
                return
            try:
                c.execute("ALTER TABLE pan_sub ADD COLUMN %s %s" % (name, decl))
            except Exception as e:
                # A-22：列迁移失败不再静默，记录以便排查 schema 漂移。
                log.err("db.init.add_pan_col", e, name)

        _add_pan_col("rename_regex", "TEXT")
        _add_pan_col("rename_repl", "TEXT")
        _add_pan_col("ep_template", "TEXT")
        _add_pan_col("last_moved", "INTEGER")
        # P1：cron 计划 / 失败计数 / 下次重试时间
        _add_pan_col("cron", "TEXT")
        _add_pan_col("fail_count", "INTEGER DEFAULT 0")
        _add_pan_col("next_retry", "TEXT")
        _add_pan_col("quality", "TEXT DEFAULT '2160p'")
        # P1：单次运行集数上限 / 跨进程运行租约
        _add_pan_col("max_episodes_per_run", "INTEGER DEFAULT 0")
        _add_pan_col("episode_offset", "INTEGER DEFAULT 0")
        _add_pan_col("season_map", "TEXT DEFAULT ''")
        _add_pan_col("run_started_at", "REAL")
        _add_pan_col("run_owner", "TEXT")
    if "season" not in cols:
        try:
            with connx() as c:
                c.execute("ALTER TABLE pan_sub ADD COLUMN season INTEGER DEFAULT 0")
        except Exception as e:
            log.warn("db.init.pan_season", e)
    if "archived" not in cols:
        try:
            with connx() as c:
                c.execute("ALTER TABLE pan_sub ADD COLUMN archived INTEGER DEFAULT 0")
        except Exception as e:
            log.warn("db.init.pan_archived", e)
    if "tmdb_id" not in cols:
        try:
            with connx() as c:
                c.execute("ALTER TABLE pan_sub ADD COLUMN tmdb_id INTEGER DEFAULT 0")
        except Exception as e:
            log.warn("db.init.pan_tmdb_id", e)
    # P0-2：按订阅的规则集布尔过滤表达式（影子模式接入；默认空 = 不过滤）
    if "filter_expr" not in cols:
        try:
            with connx() as c:
                c.execute("ALTER TABLE pan_sub ADD COLUMN filter_expr TEXT DEFAULT ''")
        except Exception as e:
            log.warn("db.init.pan_filter_expr", e)
    # A-04：download_task 增加跨进程抢占 / 租约列（owner + 心跳时间戳），供下载调度 CAS 抢占。
    try:
        with connx() as _c:
            _dcols = {r[1] for r in _c.execute("PRAGMA table_info(download_task)").fetchall()}
    except Exception as e:
        log.warn("db.init.dl_cols_probe", e)
        _dcols = set()
    for _dn, _dd in (("run_owner", "TEXT"), ("run_started_at", "REAL")):
        if _dn not in _dcols:
            try:
                with connx() as c:
                    c.execute("ALTER TABLE download_task ADD COLUMN %s %s" % (_dn, _dd))
            except Exception as e:
                log.err("db.init.add_dl_col", e, _dn)
    cleanup_orphan_runs()
    try:
        with _lock, connx() as c:
            c.execute("PRAGMA user_version=%d" % _SCHEMA_VERSION)
    except Exception as e:
        log.err("db.init.user_version", e)


def backup(dest=None):
    """在线备份当前库到 dest（默认 PERSIST 目录下 backups/subhub-<ts>.db）。

    用 sqlite3 的 backup API（WAL 安全，无需停机），并在备份后做 integrity_check。
    返回 {ok, path, bytes, integrity}；失败 ok=False。
    """
    import datetime
    src_path = _DB
    if not dest:
        base = os.path.dirname(os.path.abspath(src_path)) or "."
        bdir = os.path.join(base, "backups")
        try:
            os.makedirs(bdir, exist_ok=True)
        except Exception:
            bdir = "."
        dest = os.path.join(bdir, "subhub-%s.db" % datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    res = {"ok": False, "path": dest, "bytes": 0, "integrity": ""}
    try:
        # R4-C P1-12：在线备份不持进程级 _lock。sqlite3 backup API 对源库是只读操作、
        # WAL 下本身并发安全；持 _lock 会让整个进程的所有 DB 写在大库备份期间
        # （可达数十秒到数分钟）全部阻塞，表现为「整个应用卡住」。
        src = conn()
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst)
            try:
                dst.execute("PRAGMA journal_mode=DELETE")
            except Exception:
                pass
        finally:
            dst.close()
            try:
                src.close()
            except Exception:
                pass
        try:
            res["bytes"] = os.path.getsize(dest)
        except Exception:
            pass
        chk = sqlite3.connect(dest)
        try:
            row = chk.execute("PRAGMA integrity_check").fetchone()
            res["integrity"] = str(row[0]) if row else ""
        finally:
            chk.close()
        res["ok"] = (res["integrity"] == "ok")
    except Exception as e:
        res["error"] = str(e)
        log.err("db.backup", e)
    return res


def integrity_check():
    """在线完整性检查（返回 'ok' 或错误文本）。"""
    try:
        # R4-C P1-12：同 backup —— 只读检查不持进程级 _lock，避免全库扫描期间阻塞所有写入。
        with connx() as c:
            row = c.execute("PRAGMA integrity_check").fetchone()
            return str(row[0]) if row else ""
    except Exception as e:
        return "error: %s" % e


def prune_backups(keep=7, bdir=None):
    """只保留最近 keep 份备份（默认 <db目录>/backups）。返回删除数量。"""
    base = bdir or os.path.join(os.path.dirname(os.path.abspath(_DB)) or ".", "backups")
    try:
        files = [os.path.join(base, f) for f in os.listdir(base)
                 if f.startswith("subhub-") and f.endswith(".db")]
    except Exception:
        return 0
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    n = 0
    for f in files[int(keep):]:
        try:
            os.remove(f)
            n += 1
        except Exception:
            pass
    return n


def prune_history(job_keep=2000, notif_keep=1000):
    """D6-P2：保留策略——裁剪历史通知与已终结 job，防止无界增长。

    只删「已完成/失败/跳过」等终态 job 与已读旧通知；不触碰台账
    (transferred_item / magnet_ledger) 与仍在 queued/running 的 job。
    返回 {jobs, notifs} 删除数量。
    """
    res = {"jobs": 0, "notifs": 0}
    try:
        _job_keep = max(100, int(job_keep or 2000))
        _notif_keep = max(100, int(notif_keep or 1000))
    except Exception:
        _job_keep, _notif_keep = 2000, 1000
    try:
        with _lock, connx() as c:
            # 只保留最新 N 条终态 job；排队/运行中的绝不删。
            # R4-C P1-12：待人工复核（review=1）的 job 不裁剪——review 队列按 job 行展示，
            # 删掉 job 行会让待复核条目失去归属、resolve_review 也无从关闭。
            cur = c.execute(
                "DELETE FROM job WHERE status NOT IN ('queued','running','downloading') "
                "AND COALESCE(review, 0) = 0 "
                "AND id NOT IN (SELECT id FROM job ORDER BY id DESC LIMIT ?)",
                (_job_keep,))
            res["jobs"] = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            cur = c.execute(
                "DELETE FROM notif WHERE id NOT IN "
                "(SELECT id FROM notif ORDER BY id DESC LIMIT ?)",
                (_notif_keep,))
            res["notifs"] = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    except Exception as e:
        try:
            log.warn("db.prune_history", e)
        except Exception:
            pass
    return res


def add_pan_sub(name, keyword, category, media_type="tv", interval_hours=3,
                rename_regex=None, rename_repl=None, ep_template=None, cron=None,
                quality="2160p", max_episodes_per_run=0, season=0, archived=0, tmdb_id=0,
                filter_expr="", episode_offset=0, season_map=""):
    with _lock, connx() as c:
        cur = c.execute("INSERT INTO pan_sub(name,keyword,category,media_type,interval_hours,created,rename_regex,rename_repl,ep_template,cron,quality,max_episodes_per_run,season,archived,tmdb_id,filter_expr,episode_offset,season_map) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (name, keyword, category, media_type, interval_hours, now(), rename_regex, rename_repl, ep_template, cron, quality, int(max_episodes_per_run or 0), int(season or 0), int(archived or 0), int(tmdb_id or 0), str(filter_expr or ""), int(episode_offset or 0), str(season_map or "")))
        return cur.lastrowid


def add_pan_sub_once(check, name, keyword, category, media_type="tv", interval_hours=3,
                     rename_regex=None, rename_repl=None, ep_template=None, cron=None,
                     quality="2160p", max_episodes_per_run=0, season=0, archived=0,
                     tmdb_id=0, filter_expr="", episode_offset=0, season_map=""):
    """单事务检查并创建订阅（跨进程幂等）。

    check(subs) 在 BEGIN IMMEDIATE 写锁内收到当前全部订阅行；返回 None/0 表示可创建，
    返回 (existing_id, tag) 表示已存在、不插入。返回 (sid, created, tag)。
    """
    with _lock:
        c = _tls_conn()
        outer = not bool(getattr(_TLS, "depth", 0)) and not c.in_transaction
        try:
            if outer:
                c.execute("BEGIN IMMEDIATE")
            rows = [dict(r) for r in c.execute("SELECT * FROM pan_sub ORDER BY id DESC")]
            hit = check(rows)
            if hit:
                if isinstance(hit, (tuple, list)) and len(hit) >= 2:
                    existing_id, tag = hit[0], hit[1]
                else:
                    existing_id, tag = hit, "existing"
                if outer:
                    c.commit()
                return int(existing_id or 0), False, str(tag or "existing")
            cur = c.execute(
                "INSERT INTO pan_sub(name,keyword,category,media_type,interval_hours,created,"
                "rename_regex,rename_repl,ep_template,cron,quality,max_episodes_per_run,season,"
                "archived,tmdb_id,filter_expr,episode_offset,season_map) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (name, keyword, category, media_type, interval_hours, now(), rename_regex,
                 rename_repl, ep_template, cron, quality, int(max_episodes_per_run or 0),
                 int(season or 0), int(archived or 0), int(tmdb_id or 0),
                 str(filter_expr or ""), int(episode_offset or 0), str(season_map or "")))
            sid = cur.lastrowid
            if outer:
                c.commit()
            return sid, True, ""
        except Exception:
            if outer:
                try:
                    c.rollback()
                except Exception:
                    pass
            raise

def update_pan_sub(sid, **fields):
    allowed = {"name", "keyword", "category", "media_type", "enabled",
               "interval_hours", "rename_regex", "rename_repl", "ep_template", "cron", "quality",
               "max_episodes_per_run", "season", "archived", "tmdb_id", "filter_expr",
               "episode_offset", "season_map"}
    kv = {k: v for k, v in fields.items() if k in allowed}
    if not kv:
        return
    with _lock, connx() as c:
        sets = ",".join("%s=?" % k for k in kv)
        c.execute("UPDATE pan_sub SET %s WHERE id=?" % sets, list(kv.values()) + [sid])


def add_episode_correction(show_key, show_name="", season=0, from_episode=0,
                           to_season=0, to_episode=0, source=""):
    """写入/更新一条人工集号纠偏（同 show_key+season+from_episode 幂等累加 hits）。"""
    key = str(show_key or "").strip()
    if not key:
        return False
    try:
        sn = int(season or 0)
        fe = int(from_episode or 0)
        ts = int(to_season or 0)
        te = int(to_episode or 0)
    except Exception:
        return False
    if sn < 0 or fe <= 0 or te <= 0:
        return False
    if ts <= 0:
        ts = sn
    with _lock, connx() as c:
        c.execute(
            "INSERT INTO episode_correction(ts,show_key,show_name,season,from_episode,"
            "to_season,to_episode,source,hits) VALUES(?,?,?,?,?,?,?,?,1) "
            "ON CONFLICT(show_key,season,from_episode) DO UPDATE SET "
            "ts=excluded.ts, show_name=excluded.show_name, to_season=excluded.to_season, "
            "to_episode=excluded.to_episode, source=excluded.source, "
            "hits=COALESCE(episode_correction.hits,0)+1",
            (now(), key, str(show_name or ""), sn, fe, ts, te, str(source or "")))
    return True


def find_episode_corrections(show_keys):
    """按剧名键列表取已启用的人工纠偏规则（优先高命中/最新）。"""
    keys = [str(k).strip() for k in (show_keys or []) if str(k or "").strip()]
    if not keys:
        return []
    try:
        with connx() as c:
            q = "SELECT * FROM episode_correction WHERE show_key IN (%s) " \
                "AND COALESCE(enabled,1)=1 " \
                "ORDER BY hits DESC, ts DESC, id DESC" % ",".join("?" * len(keys))
            return [dict(r) for r in c.execute(q, keys)]
    except Exception:
        return []


def list_episode_corrections(limit=200, query="", source="", enabled=None,
                             show_key=""):
    """列出纠偏记录；query 匹配剧名/键，source 精确匹配，enabled=None 表示全部。"""
    try:
        n = max(1, min(1000, int(limit or 200)))
    except Exception:
        n = 200
    where, args = [], []
    q = str(query or "").strip()
    if q:
        where.append("(show_name LIKE ? OR show_key LIKE ?)")
        args.extend(["%" + q + "%", "%" + q + "%"])
    src = str(source or "").strip()
    if src:
        where.append("source=?")
        args.append(src)
    if enabled is not None:
        where.append("COALESCE(enabled,1)=?")
        args.append(1 if enabled else 0)
    key = str(show_key or "").strip()
    if key:
        where.append("show_key=?")
        args.append(key)
    sql = "SELECT * FROM episode_correction"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY COALESCE(enabled,1) DESC, hits DESC, ts DESC, id DESC LIMIT ?"
    args.append(n)
    try:
        with connx() as c:
            return [dict(r) for r in c.execute(sql, args)]
    except Exception:
        return []


def episode_correction_facets():
    """纠偏面板统计：总数/启用/停用/命中合计/来源分布。"""
    out = {"total": 0, "enabled": 0, "disabled": 0, "hits": 0,
           "shows": 0, "sources": []}
    try:
        with connx() as c:
            row = c.execute(
                "SELECT COUNT(*) AS total, "
                "COALESCE(SUM(CASE WHEN COALESCE(enabled,1)=1 THEN 1 ELSE 0 END),0) AS enabled, "
                "COALESCE(SUM(CASE WHEN COALESCE(enabled,1)=0 THEN 1 ELSE 0 END),0) AS disabled, "
                "COALESCE(SUM(hits),0) AS hits, "
                "COUNT(DISTINCT show_key) AS shows "
                "FROM episode_correction").fetchone()
            if row:
                out.update({k: int(row[k] or 0) for k in
                            ("total", "enabled", "disabled", "hits", "shows")})
            out["sources"] = [{"source": r[0] or "", "count": int(r[1] or 0)}
                              for r in c.execute(
                                  "SELECT source, COUNT(*) FROM episode_correction "
                                  "GROUP BY source ORDER BY COUNT(*) DESC, source")]
    except Exception:
        pass
    return out


def set_episode_correction_enabled(cid, enabled):
    try:
        cid = int(cid)
    except Exception:
        return False
    try:
        with _lock, connx() as c:
            cur = c.execute("UPDATE episode_correction SET enabled=? WHERE id=?",
                            (1 if enabled else 0, cid))
            return bool(cur.rowcount)
    except Exception:
        return False


def del_episode_correction(cid):
    try:
        cid = int(cid)
    except Exception:
        return False
    try:
        with _lock, connx() as c:
            cur = c.execute("DELETE FROM episode_correction WHERE id=?", (cid,))
            return bool(cur.rowcount)
    except Exception:
        return False


def find_pan_sub_dups(name="", category="", media_type="", tmdb_id=0, exclude_id=0, season=None):
    """查找与给定订阅"同一部剧同一季"的既有订阅（用于创建期去重）。

    判定口径（命中任一即视为重复）：
    - tmdb_id 相同且 >0（最强信号）；
    - name+category+media_type 完全相同（去首尾空白后逐字比较）。
    **必须同时 season 相同**：同一部剧常按季拆成多条订阅（如银魂 season 3..11），
    只按剧名分组会把它们全判成重复 → 归档掉就等于停掉后面几季的补集。
    season 传 None 表示不参与比较（兼容旧调用）；0 与 0 视为同季。
    返回 dict 列表（含 id/name/category/media_type/tmdb_id/enabled/archived/last_run）。
    """
    nm = str(name or "").strip()
    cat = str(category or "").strip()
    mt = str(media_type or "").strip()
    try:
        tid = int(tmdb_id or 0)
    except Exception:
        tid = 0
    try:
        ex = int(exclude_id or 0)
    except Exception:
        ex = 0
    try:
        sn = None if season is None else int(season or 0)
    except Exception:
        sn = None
    if not nm and not tid:
        return []
    with connx() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM pan_sub")]
    out = []
    for r in rows:
        if ex and int(r.get("id") or 0) == ex:
            continue
        if sn is not None:
            try:
                _rs = int(r.get("season") or 0)
            except Exception:
                _rs = 0
            if _rs != sn:
                continue
        _tid = 0
        try:
            _tid = int(r.get("tmdb_id") or 0)
        except Exception:
            _tid = 0
        if tid and _tid and tid == _tid:
            out.append(r)
            continue
        if nm and str(r.get("name") or "").strip() == nm:
            if cat and str(r.get("category") or "").strip() != cat:
                continue
            if mt and str(r.get("media_type") or "").strip() != mt:
                continue
            out.append(r)
    return out


def set_all_pan_interval(hours):
    """Bulk-set every subscription's interval_hours; returns affected row count."""
    h = max(1, min(168, int(hours or 3)))
    with _lock, connx() as c:
        cur = c.execute("UPDATE pan_sub SET interval_hours=?", (h,))
        return cur.rowcount


def list_pan_subs(order="id DESC"):
    """List subscriptions; scheduler uses a safe explicit order for fairness."""
    if order not in ("id DESC", "COALESCE(last_run,'') ASC, id ASC"):
        order = "id DESC"
    with connx() as c:
        return [dict(r) for r in c.execute("SELECT * FROM pan_sub ORDER BY " + order)]

def claim_pan_sub_run(sid, owner, lease_seconds=7200):
    """Atomically acquire a cross-process run lease for one subscription."""
    now_ts = time.time()
    cutoff = now_ts - max(60, int(lease_seconds or 7200))
    with _lock, connx() as c:
        cur = c.execute(
            "UPDATE pan_sub SET run_started_at=?, run_owner=? "
            "WHERE id=? AND (run_started_at IS NULL OR run_started_at < ? OR run_owner=?)",
            (now_ts, str(owner or ""), int(sid), cutoff, str(owner or "")))
        return cur.rowcount > 0

def release_pan_sub_run(sid, owner=None):
    with _lock, connx() as c:
        if owner:
            c.execute("UPDATE pan_sub SET run_started_at=NULL, run_owner=NULL WHERE id=? AND run_owner=?",
                      (int(sid), str(owner)))
        else:
            c.execute("UPDATE pan_sub SET run_started_at=NULL, run_owner=NULL WHERE id=?", (int(sid),))

def get_pan_sub(sid):
    with connx() as c:
        r = c.execute("SELECT * FROM pan_sub WHERE id=?", (sid,)).fetchone()
        return dict(r) if r else None

def del_pan_sub(sid):
    with _lock, connx() as c:
        c.execute("DELETE FROM pan_sub WHERE id=?", (sid,))


def set_pan_subs_enabled(ids, enabled):
    """事务化批量启用/停用订阅：单事务 executemany，任一异常整体回滚。

    返回实际处理（转换为 int 成功）的 id 条数；非法 id 跳过。响应结构由调用方组装。
    """
    _ids = []
    for i in (ids or []):
        try:
            _ids.append(int(i))
        except Exception:
            continue
    if not _ids:
        return 0
    _on = int(enabled or 0)
    with _lock, connx() as c:
        if _on:
            # 显式启用 = 用户要它重新跑：同时取消归档，否则 archived=1 仍会被
            # 调度层与列表层过滤，出现"已启用但永远不跑"的幽灵状态。
            c.executemany("UPDATE pan_sub SET enabled=1, archived=0 WHERE id=?",
                          [(i,) for i in _ids])
        else:
            c.executemany("UPDATE pan_sub SET enabled=0 WHERE id=?", [(i,) for i in _ids])
    return len(_ids)


def delete_pan_subs(ids):
    """事务化批量删除订阅：单事务 executemany，任一异常整体回滚。

    返回实际处理（转换为 int 成功）的 id 条数；非法 id 跳过。
    """
    _ids = []
    for i in (ids or []):
        try:
            _ids.append(int(i))
        except Exception:
            continue
    if not _ids:
        return 0
    with _lock, connx() as c:
        c.executemany("DELETE FROM pan_sub WHERE id=?", [(i,) for i in _ids])
    return len(_ids)


def add_pan_run_jobs(items):
    """单事务批量创建 pan_run 排队任务行（status='queued', stage='queued'）。

    items = [(sid, name), ...]。任一异常整体回滚并 raise；成功按入参顺序返回
    [(sid, job_id), ...]。供批量执行「先建行后逐项投递」使用，保证全成或全不成
    （任一失败则无残留 job 行、不启动任何线程）。
    """
    items = list(items or [])
    out = []
    if not items:
        return out
    with _lock, connx() as c:
        for sid, name in items:
            cur = c.execute(
                "INSERT INTO job(ts,kind,target,status,message,detail,sid,stage) "
                "VALUES(?, 'pan_run', ?, 'queued', '排队中', NULL, ?, 'queued')",
                (now(), str(name or ""), int(sid or 0)))
            out.append((int(sid or 0), cur.lastrowid))
    return out


def delete_jobs(jids):
    """单事务批量删除 job 行（投递失败/异常补偿用）。返回尝试删除的条数。"""
    _js = []
    for j in (jids or []):
        try:
            _js.append(int(j))
        except Exception:
            continue
    if not _js:
        return 0
    with _lock, connx() as c:
        c.executemany("DELETE FROM job WHERE id=?", [(j,) for j in _js])
    return len(_js)

def set_pan_sub_run(sid, status, moved=None):
    with _lock, connx() as c:
        if moved is None:
            c.execute("UPDATE pan_sub SET last_run=?, last_status=? WHERE id=?", (now(), status, sid))
        else:
            try:
                moved = int(moved)
            except Exception:
                moved = None
            c.execute("UPDATE pan_sub SET last_run=?, last_status=?, last_moved=? WHERE id=?",
                      (now(), status, moved, sid))

def set_pan_sched(sid, **fields):
    """P1：更新调度相关字段（last_run/last_status/last_moved/fail_count/next_retry 等）。"""
    allowed = {"last_run", "last_status", "last_moved", "fail_count", "next_retry"}
    kv = {k: v for k, v in fields.items() if k in allowed}
    if not kv:
        return
    with _lock, connx() as c:
        sets = ",".join("%s=?" % k for k in kv)
        c.execute("UPDATE pan_sub SET %s WHERE id=?" % sets, list(kv.values()) + [sid])


def bump_fail_count(sid):
    """D1-P2-20：原子自增 fail_count，返回新值。避免基于入口快照自增导致并发/重试下计数失真。"""
    with _lock, connx() as c:
        c.execute("UPDATE pan_sub SET fail_count=COALESCE(fail_count,0)+1 WHERE id=?", (int(sid),))
        r = c.execute("SELECT fail_count FROM pan_sub WHERE id=?", (int(sid),)).fetchone()
        return int((r["fail_count"] if r and r["fail_count"] is not None else 1))


_STAGE_BY_STATUS = {
    "running": "running",
    "done": "done",
    "ok": "done",
    "uptodate": "done",
    "partial": "done",
    "dry": "done",
    "fail": "failed",
    "error": "failed",
    "timeout": "failed",
    "stopped": "stopped",
    "interrupted": "failed",
    "orphaned": "orphaned",
    "nosource": "failed",
    "skip": "skipped",
    "skipped": "skipped",
    # R4-C-11：download_task 侧用 cancelled（services/magnet_download.py、sub_magnet.py 会写
    # job.status="skipped"），此前 cancelled 未映射 → stage 兜底 failed，与 status 语义相反。
    "cancelled": "skipped",
    "pending": "queued",
    "queued": "queued",
    "manual_review": "manual_review",
}


def add_job(kind, target, status, message, detail=None, sid=0, stage="",
            remote_id="", owner=""):
    """新建 job。stage 是编排阶段（queued/running/organizing/done/failed/manual_review），
    与 status 分开：status 表示成败，stage 表示流水线位置；未显式给定时按 status 推导，
    保证旧调用点不传 stage 也有合理值（避免平行状态机双写）。
    remote_id/owner（D-07）：远端任务标识与归属进程租约，供重启后 reattach/orphaned 判定。"""
    st = str(stage or "").strip() or _STAGE_BY_STATUS.get(status, "")
    with _lock, connx() as c:
        cur = c.execute("INSERT INTO job(ts,kind,target,status,message,detail,sid,stage,remote_id,owner) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (now(), kind, target, status, message, json.dumps(detail, ensure_ascii=False) if detail is not None else None, int(sid or 0), st,
                         str(remote_id or ""), str(owner or "")))
        return cur.lastrowid


def set_job_remote(jid, remote_id=None, owner=None):
    """更新 job 的远端标识 / 归属进程租约（D-07）。None 表示该字段不变。"""
    sets = []
    vals = []
    if remote_id is not None:
        sets.append("remote_id=?")
        vals.append(str(remote_id or ""))
    if owner is not None:
        sets.append("owner=?")
        vals.append(str(owner or ""))
    if not sets:
        return
    vals.append(int(jid))
    with _lock, connx() as c:
        c.execute("UPDATE job SET %s WHERE id=?" % ",".join(sets), vals)

def update_job(jid, status, message, detail=None, guard=None):
    """更新 job 状态；stage 由 status 自动映射并「一律回写」，人工复核状态同时置 review=1。

    旧实现只有映射命中才写 stage（if stage:），导致 status=skip/interrupted 等未映射状态
    的 job 永久卡在 queued（历史脏数据 40 条），污染 jobs_stage 统计。现改为终态一律回写：
    映射命中用映射值；未知状态兜底 failed，绝不保留旧 stage。

    R4-C-01（detail 覆盖复核线索）：
      - detail=None 表示「本次不涉及明细」，不再把 detail 清成 NULL——原先无条件回写会把
        flag_review 写入的 raw_name/category/path 抹掉，人工复核卡片随之失去关联线索。
      - detail 为 dict 且 job 处于 review=1 时，新 detail 缺 raw_name/category/path 的键
        从旧 detail 补齐，保证收尾 update_job(jid, 终态, msg, res) 不覆盖复核线索。

    R5C-01（guard）：可选回调 (当前 status, 新 status) -> bool，True 表示保留当前状态、不写。
    「读当前 status → 判定 → 写」在同一把 _lock、同一个连接事务内完成，消除调用方
    「先 get_job 再 update_job」的读-判定-写窗口（超时回调与收尾线程互相覆盖终态）。
    返回 True=已写，False=被 guard 拦下。
    """
    stage = _STAGE_BY_STATUS.get(status) or "failed"
    with _lock, connx() as c:
        if guard is not None:
            try:
                _row = c.execute("SELECT status FROM job WHERE id=?", (int(jid),)).fetchone()
                _cur = str((_row["status"] if _row is not None else "") or "")
            except Exception:
                _cur = ""
            try:
                if _cur and guard(_cur, str(status)):
                    return False
            except Exception:
                pass
        if detail is None:
            c.execute("UPDATE job SET status=?, message=?, stage=? WHERE id=?",
                      (status, message, stage, jid))
        else:
            det = detail
            if isinstance(det, dict):
                try:
                    row = c.execute("SELECT review, detail FROM job WHERE id=?", (int(jid),)).fetchone()
                except Exception:
                    row = None
                if row is not None and int(row["review"] or 0) == 1:
                    old = _review_detail(dict(row))
                    filled = None
                    for k in ("raw_name", "category", "path"):
                        if not det.get(k) and old.get(k):
                            if filled is None:
                                filled = dict(det)
                            filled[k] = old[k]
                    if filled is not None:
                        det = filled
            c.execute("UPDATE job SET status=?, message=?, detail=?, stage=? WHERE id=?",
                      (status, message, json.dumps(det, ensure_ascii=False) if det is not None else None,
                       stage, jid))
        if status == "manual_review":
            c.execute("UPDATE job SET review=1 WHERE id=?", (jid,))
        return True


# ── 阶段 A：transferred_item 文件级幂等台账 ──────────────────────────────
def record_item(share_hash, name, source="", sid=0, raw_name="", season=0, episode=0,
                category="", cd2_path="", file_id="", job_id=0):
    """写入或刷新一条已入库记录（唯一键 share_hash+name）。

    返回 True 表示首次入库；False 表示同一分享同一规范名的重复落账（已刷新 ts/路径）。
    台账只做审计与跨分类查重，跳过的判定仍以目标目录 stat 为准。
    """
    share_hash = str(share_hash or "").strip()
    name = str(name or "").strip()
    if not share_hash or not name:
        return False
    try:
        season = int(season or 0)
    except Exception:
        season = 0
    try:
        episode = int(episode or 0)
    except Exception:
        episode = 0
    try:
        job_id = int(job_id or 0)
    except Exception:
        job_id = 0
    with _lock, connx() as c:
        old = c.execute("SELECT * FROM transferred_item WHERE share_hash=? AND name=?",
                        (share_hash, name)).fetchone()
        if old:
            # 刷新语义是"合并"：本次没有的字段保留原值，避免后续只带路径的落账把
            # 集号/source/file_id 等追溯信息清空（列表页与命中率分析依赖这些字段）。
            c.execute("UPDATE transferred_item SET ts=?, source=?, sid=?, raw_name=?, season=?, "
                      "episode=?, category=?, cd2_path=?, file_id=?, job_id=? WHERE id=?",
                      (now(),
                       str(source or old["source"] or ""),
                       int(sid or 0) if int(sid or 0) > 0 else int(old["sid"] or 0),
                       str(raw_name or old["raw_name"] or ""),
                       season if season > 0 else int(old["season"] or 0),
                       episode if episode > 0 else int(old["episode"] or 0),
                       str(category or old["category"] or ""),
                       str(cd2_path or old["cd2_path"] or ""),
                       str(file_id or old["file_id"] or ""),
                       job_id if job_id > 0 else int(old["job_id"] or 0),
                       old["id"]))
            return False
        cur = c.execute("INSERT OR IGNORE INTO transferred_item(ts,share_hash,source,sid,name,raw_name,"
                        "season,episode,category,cd2_path,file_id,job_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (now(), share_hash, str(source or ""), int(sid or 0), name, str(raw_name or ""),
                         season, episode, str(category or ""), str(cd2_path or ""), str(file_id or ""),
                         job_id))
        if cur.rowcount and cur.rowcount > 0:
            return True
        # 跨进程竞态兜底：另一进程已插入同一 (share_hash,name)，INSERT OR IGNORE 被忽略
        # （rowcount==0）。回退为合并更新，避免 UNIQUE 冲突抛 IntegrityError。
        row = c.execute("SELECT * FROM transferred_item WHERE share_hash=? AND name=?",
                        (share_hash, name)).fetchone()
        if row:
            c.execute("UPDATE transferred_item SET ts=?, source=?, sid=?, raw_name=?, season=?, "
                      "episode=?, category=?, cd2_path=?, file_id=?, job_id=? WHERE id=?",
                      (now(),
                       str(source or row["source"] or ""),
                       int(sid or 0) if int(sid or 0) > 0 else int(row["sid"] or 0),
                       str(raw_name or row["raw_name"] or ""),
                       season if season > 0 else int(row["season"] or 0),
                       episode if episode > 0 else int(row["episode"] or 0),
                       str(category or row["category"] or ""),
                       str(cd2_path or row["cd2_path"] or ""),
                       str(file_id or row["file_id"] or ""),
                       job_id if job_id > 0 else int(row["job_id"] or 0),
                       row["id"]))
        return False


def item_get(share_hash, name):
    with connx() as c:
        r = c.execute("SELECT * FROM transferred_item WHERE share_hash=? AND name=?",
                      (str(share_hash or ""), str(name or ""))).fetchone()
        return dict(r) if r else None


def item_stats():
    """台账概览：总数 / 覆盖订阅数 / 最近落账时间 / 今日新增入库数。"""
    today = now()[:10]
    with connx() as c:
        r = c.execute("SELECT COUNT(*) n, COUNT(DISTINCT sid) s, MAX(ts) last FROM transferred_item").fetchone()
        t = c.execute("SELECT COUNT(*) n FROM transferred_item WHERE ts LIKE ?", (today + "%",)).fetchone()
        return {"total": int(r["n"] or 0), "subs": int(r["s"] or 0),
                "last_ts": r["last"] or "", "today": int(t["n"] or 0)}


# ── 订阅磁力补集幂等台账（magnet_ledger）──────────────────────────────────
# 背景：磁力补集每轮重新规划，同一 info_hash 在下载尚未落库时会被反复提交；
# 本机 qBittorrent 对重复 add 直接回 error（"InfoHash ... is already registered"），
# 被当成硬失败后 fail_count 单调上升并进入指数退避死循环。
# 台账只记录「提交过什么、结果如何」，跳过判定仍以库内 existing 为准。
MAGNET_OK_TTL_H = 720  # 已确认入库记录的有效期（小时）：库内文件被删后仍可重补
MAGNET_MOVED_TTL_H = 12  # 已移入转移目录、等待 CD2 上传的冷却（小时）
# 磁力子任务落到这些“非成功终态”说明本次 submitted 不会再产生文件；
# magnet_seen 读到 submitted 且关联 job 处于这些状态时应立即放行。
# 不含 done（成功）与 queued/running/pending（仍在执行）。
_MAGNET_DEAD_JOB_STATUSES = frozenset((
    "fail", "error", "skip", "skipped", "cancelled", "stopped",
    "timeout", "interrupted", "orphaned",
))
def magnet_mark(sid, info_hash, title="", status="submitted", season=0, episode=0, job_id=0):
    """写入/刷新一条磁力提交记录（唯一键 sid+info_hash）。返回 True 表示首次。"""
    sid = int(sid or 0)
    info_hash = str(info_hash or "").strip().lower()
    if not sid or not info_hash:
        return False
    try:
        season = int(season or 0)
    except Exception:
        season = 0
    try:
        episode = int(episode or 0)
    except Exception:
        episode = 0
    try:
        job_id = int(job_id or 0)
    except Exception:
        job_id = 0
    status = str(status or "submitted")[:16]
    try:
        return _magnet_mark_locked(sid, info_hash, title, status, season, episode, job_id)
    except sqlite3.OperationalError:
        # 旧库未迁移（无 magnet_ledger 表）或库只读：降级为"未记录"，
        # 让订阅继续按旧逻辑跑，不要因为台账写失败把整轮转存打断。
        return False


def _magnet_mark_locked(sid, info_hash, title, status, season, episode, job_id):
    with _lock, connx() as c:
        old = c.execute("SELECT id, status FROM magnet_ledger WHERE sid=? AND info_hash=?",
                        (sid, info_hash)).fetchone()
        if old:
            # 已 ok 的记录不被后续 submitted 覆盖，避免成功结果被重投抹掉。
            new_status = "ok" if str(old["status"] or "") == "ok" else status
            c.execute("UPDATE magnet_ledger SET ts=?, title=?, status=?, season=?, "
                      "episode=?, job_id=? WHERE id=?",
                      (now(), str(title or ""), new_status, season, episode, job_id, old["id"]))
            return False
        c.execute("INSERT OR IGNORE INTO magnet_ledger(ts,sid,info_hash,title,status,"
                  "season,episode,job_id) VALUES(?,?,?,?,?,?,?,?)",
                  (now(), sid, info_hash, str(title or ""), status, season, episode, job_id))
        return True


def magnet_seen(sid, info_hash, ttl_hours=24, ok_ttl_hours=MAGNET_OK_TTL_H,
                infra_ttl_hours=1, moved_ttl_hours=MAGNET_MOVED_TTL_H):
    """判断该订阅是否已在冷却窗口内提交过该 info_hash。

    返回 (seen, status)：
    - status='ok'：ok_ttl_hours 内跳过（已确认入库，成功也设上限，避免库内文件被删后永远补不回来）；
    - status='moved'：已下载并移入转移目录、等待 CD2 上传，moved_ttl_hours 内跳过；
      超时仍未在库内出现则允许重新下载，不能按 ok 的 720h 冷却，否则 CD2 上传失败
      后 30 天内都不会重试；
    - status='submitted'/'fail'：ttl_hours 内跳过，过期允许重试；
      其中 submitted 若 job_id>0 且 job 表中对应行已存在并处于非成功终态
      （skipped/stopped/fail/interrupted/orphaned/timeout/cancelled/error 等），
      说明本次提交不会再落库，立即放行；但 orphaned/interrupted 的远端若带非 qbt:
      的 remote_id（如 xunlei:<tid>），远端可能仍在下载，不放行，保持原 ttl 行为；
      job_id=0 或 job 行不存在（已被 prune_history 裁剪）时保持原 ttl 行为；
    - status='cancelled'/'stopped'：用户停止/取消，本次提交未落库，立即放行；
    - status='infra'：环境故障（磁盘满/权限/网络），infra_ttl_hours 后即可重试，
      不能按 24h 冷却，否则磁盘清理完仍要等一天。
    ttl_hours<=0 表示不看时间（仅 submitted/fail 场景下等同于不跳过）。
    """
    sid = int(sid or 0)
    info_hash = str(info_hash or "").strip().lower()
    if not sid or not info_hash:
        return False, ""
    try:
        ttl = int(ttl_hours)
    except Exception:
        ttl = 24
    try:
        ok_ttl = int(ok_ttl_hours)
    except Exception:
        ok_ttl = MAGNET_OK_TTL_H
    try:
        infra_ttl = int(infra_ttl_hours)
    except Exception:
        infra_ttl = 1
    try:
        moved_ttl = int(moved_ttl_hours)
    except Exception:
        moved_ttl = MAGNET_MOVED_TTL_H
    try:
        with connx() as c:
            try:
                r = c.execute("SELECT ts, status, job_id FROM magnet_ledger "
                              "WHERE sid=? AND info_hash=?",
                              (sid, info_hash)).fetchone()
                _has_jid = True
            except sqlite3.OperationalError:
                # 极旧库的 magnet_ledger 无 job_id 列：退化为不关联 job 的旧判定。
                r = c.execute("SELECT ts, status FROM magnet_ledger "
                              "WHERE sid=? AND info_hash=?",
                              (sid, info_hash)).fetchone()
                _has_jid = False
            _dead_job = False
            if r is not None and _has_jid and str(r["status"] or "") == "submitted":
                try:
                    _jid = int(r["job_id"] or 0)
                except Exception:
                    _jid = 0
                if _jid > 0:
                    try:
                        _jr = c.execute("SELECT status, remote_id FROM job WHERE id=?",
                                        (_jid,)).fetchone()
                    except sqlite3.OperationalError:
                        _jr = None
                    if _jr is not None:
                        _js = str(_jr["status"] or "")
                        if _js in _MAGNET_DEAD_JOB_STATUSES:
                            if _js in ("orphaned", "interrupted"):
                                # 失联任务的远端可能仍在运行：仅本机 qB 种子（qbt:<hash>
                                # 或空 remote_id，可由 qbt_local 接管）才立即放行；
                                # xunlei:<tid> 等远端任务保持冷却，避免重复下载。
                                try:
                                    _rid = str(_jr["remote_id"] or "").strip().lower()
                                except Exception:
                                    _rid = ""
                                _dead_job = (not _rid) or _rid.startswith("qbt:")
                            else:
                                _dead_job = True
    except sqlite3.OperationalError:
        # 旧库未迁移：当作"没记录过"，退化为升级前的行为（每轮都会重投），
        # 但绝不能因此抛异常打断订阅运行。
        return False, ""
    if not r:
        return False, ""
    st = str(r["status"] or "")
    if st in ("cancelled", "stopped") or _dead_job:
        return False, st
    if st == "ok":
        win = ok_ttl
    elif st == "moved":
        win = moved_ttl
    elif st == "infra":
        win = infra_ttl
    else:
        win = ttl
    if win <= 0:
        return False, st
    try:
        ts = time.mktime(time.strptime(str(r["ts"] or ""), "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return False, st
    return (time.time() - ts) < win * 3600, st


def magnet_stats(sid=0, limit=50):
    """台账概览：总数 / 各状态计数 / 最近若干条（sid=0 表示全库）。"""
    with connx() as c:
        if sid:
            rows = c.execute("SELECT status, COUNT(*) n FROM magnet_ledger WHERE sid=? "
                             "GROUP BY status", (int(sid),)).fetchall()
            recent = c.execute("SELECT * FROM magnet_ledger WHERE sid=? ORDER BY id DESC LIMIT ?",
                               (int(sid), int(limit))).fetchall()
        else:
            rows = c.execute("SELECT status, COUNT(*) n FROM magnet_ledger GROUP BY status").fetchall()
            recent = c.execute("SELECT * FROM magnet_ledger ORDER BY id DESC LIMIT ?",
                               (int(limit),)).fetchall()
    return {"by_status": {str(r["status"] or ""): int(r["n"] or 0) for r in rows},
            "recent": [dict(x) for x in recent]}


def job_stage_counts(active_only=False):
    """按编排阶段统计 job 数量。

    默认（active_only=False）保留全量分组语义：queued/running/organizing/done/failed/
    skipped/manual_review，另用空字符串键统计尚未回填的历史 job。兼容既有测试与看板。
    active_only=True 仅统计「非终态」阶段（queued/running/organizing），供仪表盘
    计算「编排进行中」，不受历史终态数据干扰。
    """
    out = {}
    with connx() as c:
        if active_only:
            rows = c.execute("SELECT stage, COUNT(*) n FROM job "
                             "WHERE stage IN ('queued','running','organizing') GROUP BY stage")
        else:
            rows = c.execute("SELECT stage, COUNT(*) n FROM job GROUP BY stage")
        for r in rows:
            out[str(r["stage"] or "")] = int(r["n"] or 0)
    return out


def job_stage_all():
    """全量 stage 分组（等价 job_stage_counts(active_only=False)），语义显式化。"""
    return job_stage_counts(active_only=False)


def review_count():
    """待人工复核的 job 数（review=1）。"""
    with connx() as c:
        r = c.execute("SELECT COUNT(*) n FROM job WHERE review=1").fetchone()
        return int(r["n"] or 0)


def list_items(limit=100, sid=0):
    q = "SELECT * FROM transferred_item"
    args = []
    if int(sid or 0) > 0:
        q += " WHERE sid=?"
        args.append(int(sid))
    q += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(1000, int(limit or 100))))
    with connx() as c:
        return [dict(r) for r in c.execute(q, args)]


# ── 阶段 A：job.stage / 人工复核 ────────────────────────────────────────
# D1-P2（P2-4）：终态 stage 集合。已进入终态的 job 不允许孤儿线程/迟到 worker
# 再把 stage 改回 organizing 等中间态，避免 status 与 stage 不一致污染统计。
# R4-C-11：skipped/cancelled 此前不在终态集合里 → set_job_stage 可把已跳过/已取消的 job
# 改回 organizing 等中间态，cleanup_orphan_runs 也不认它们。一并纳入终态。
_TERMINAL_STAGES = ("done", "failed", "skipped")
_TERMINAL_STATUSES = ("done", "fail", "skip", "skipped", "cancelled",
                      "stopped", "timeout", "interrupted", "orphaned")


def set_job_stage(jid, stage):
    """编排阶段：queued / running / organizing / done / failed / manual_review。

    D1-P2（P2-4）：若该 job 已是终态（status 终态 或 stage 已是 done/failed），
    拒绝把它改回中间态（如 organizing），防止孤儿线程回改终态 job。
    """
    stage = str(stage or "")
    with _lock, connx() as c:
        row = c.execute("SELECT status, stage FROM job WHERE id=?", (int(jid),)).fetchone()
        if row is not None:
            cur_status = str(row["status"] or "")
            cur_stage = str(row["stage"] or "")
            if (cur_status in _TERMINAL_STATUSES or cur_stage in _TERMINAL_STAGES) \
                    and stage not in _TERMINAL_STAGES:
                log.warn("db.set_job_stage.ignored",
                         "jid=%s status=%s stage=%s->%s" % (jid, cur_status, cur_stage, stage))
                return
        c.execute("UPDATE job SET stage=? WHERE id=?", (stage, int(jid)))


def flag_review(jid, message=None, detail=None):
    """标记人工复核：review=1，stage=manual_review。命名不确定时调用，不阻断其它文件。"""
    with _lock, connx() as c:
        c.execute("UPDATE job SET review=1, stage='manual_review' WHERE id=?", (int(jid),))
        if message:
            c.execute("UPDATE job SET message=? WHERE id=?", (str(message), int(jid)))
        if detail is not None:
            c.execute("UPDATE job SET detail=? WHERE id=?",
                      (json.dumps(detail, ensure_ascii=False), int(jid)))


def review_jobs(limit=50):
    with connx() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM job WHERE review=1 ORDER BY id DESC LIMIT ?",
            (max(1, min(500, int(limit or 50))),))]


def _review_detail(j):
    """解析 job.detail 为 dict（容错字符串/None/非法 JSON）。"""
    det = j.get("detail")
    try:
        det = json.loads(det) if isinstance(det, str) and det else det
    except Exception:
        det = None
    return det if isinstance(det, dict) else {}


def _find_review_item(c, sid, raw_name, path, job_id=0):
    """按 detail.raw_name / detail.path / job_id 关联 transferred_item（无外键）。

    优先级：raw_name+job_id（最精确）→ raw_name+sid → raw_name → name==raw_name
            → cd2_path==path → job_id 兜底。

    R4-C-02：原实现 job_id 优先（`WHERE job_id=? ORDER BY id DESC LIMIT 1`），命中的是
    「该 job 最后落账的那一行」；同一 job 转存多个文件时，人工复核的修正会写到错误的台账行。
    改为以 raw_name（复核明细里唯一指向具体文件的键）为主、job_id 只做组合与兜底。
    """
    item = None
    jid = int(job_id or 0)
    if raw_name:
        if jid > 0:
            item = c.execute("SELECT * FROM transferred_item WHERE raw_name=? AND job_id=? "
                             "ORDER BY id DESC LIMIT 1", (raw_name, jid)).fetchone()
        if item is None and int(sid or 0) > 0:
            item = c.execute("SELECT * FROM transferred_item WHERE raw_name=? AND sid=? "
                             "ORDER BY id DESC LIMIT 1", (raw_name, int(sid))).fetchone()
        if item is None:
            item = c.execute("SELECT * FROM transferred_item WHERE raw_name=? "
                             "ORDER BY id DESC LIMIT 1", (raw_name,)).fetchone()
        if item is None:
            item = c.execute("SELECT * FROM transferred_item WHERE name=? "
                             "ORDER BY id DESC LIMIT 1", (raw_name,)).fetchone()
    if item is None and path:
        item = c.execute("SELECT * FROM transferred_item WHERE cd2_path=? "
                         "ORDER BY id DESC LIMIT 1", (path,)).fetchone()
    if item is None and jid > 0:
        item = c.execute("SELECT * FROM transferred_item WHERE job_id=? "
                         "ORDER BY id DESC LIMIT 1", (jid,)).fetchone()
    return dict(item) if item else None


def get_review_item(job_id):
    """取复核 job 关联的台账行；用于处置前对 123 实体文件真实改名。

    与 list_review_items 共用同一套 job→transferred_item 关联规则；找不到返回 None。
    """
    try:
        jid = int(job_id or 0)
    except Exception:
        jid = 0
    if jid <= 0:
        return None
    with connx() as c:
        row = c.execute("SELECT * FROM job WHERE id=?", (jid,)).fetchone()
        if not row:
            return None
        j = dict(row)
        det = _review_detail(j)
        item = _find_review_item(
            c, int(j.get("sid") or 0), str(det.get("raw_name") or ""),
            str(det.get("path") or ""), job_id=jid)
        if not item:
            return None
        return {
            "job_id": jid,
            "item_id": int(item.get("id") or 0),
            "name": item.get("name") or "",
            "raw_name": item.get("raw_name") or "",
            "season": int(item.get("season") or 0),
            "episode": int(item.get("episode") or 0),
            "category": item.get("category") or "",
            "cd2_path": item.get("cd2_path") or "",
            "file_id": item.get("file_id") or "",
            "share_hash": item.get("share_hash") or "",
        }


def list_review_items(limit=100):
    """待人工复核列表：review=1 的 job 明细 + 关联 transferred_item 字段。

    job 与 transferred_item 无直接外键，用 detail.raw_name / detail.path 关联。
    每条返回 job 关键字段 + item 便捷字段（season/episode/name/cd2_path/category），
    便于前端直接编辑后经 resolve_review 写回。
    """
    out = []
    with connx() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM job WHERE review=1 ORDER BY id DESC LIMIT ?",
            (max(1, min(500, int(limit or 100))),))]
        for j in rows:
            det = _review_detail(j)
            sid = int(j.get("sid") or 0)
            raw_name = str(det.get("raw_name") or "")
            path = str(det.get("path") or "")
            item = _find_review_item(c, sid, raw_name, path, job_id=int(j.get("id") or 0))
            rec = {
                "job_id": int(j.get("id") or 0),
                "ts": j.get("ts"),
                "kind": j.get("kind"),
                "status": j.get("status"),
                "message": j.get("message"),
                "target": j.get("target"),
                "sid": sid,
                "raw_name": raw_name,
                "path": path,
            }
            if item:
                rec["item_id"] = int(item.get("id") or 0)
                rec["id"] = int(item.get("id") or 0)   # transferred_item.id 别名（对齐接口字段）
                rec["name"] = item.get("name") or ""
                rec["season"] = int(item.get("season") or 0)
                rec["episode"] = int(item.get("episode") or 0)
                rec["category"] = str(item.get("category") or det.get("category") or "")
                rec["cd2_path"] = item.get("cd2_path") or ""
                rec["share_hash"] = item.get("share_hash") or ""
                rec["file_id"] = item.get("file_id") or ""
                rec["item_job_id"] = int(item.get("job_id") or 0)
            else:
                rec["item_id"] = 0
                rec["id"] = 0
                rec["name"] = ""
                rec["season"] = 0
                rec["episode"] = 0
                rec["category"] = str(det.get("category") or "")
                rec["cd2_path"] = ""
                rec["share_hash"] = ""
                rec["file_id"] = ""
                rec["item_job_id"] = 0
            out.append(rec)
    return out


def resolve_review(job_id, season=None, episode=None, name=None, path=None):
    """人工复核处置：写回关联 transferred_item 的集号/名称/路径，并解除 job 复核。

    返回 {ok, job_id, updated}；job 不存在返回 None。重名（UNIQUE(share_hash,name)）时
    跳过名称更新、仍写回集号/路径，避免整事务回滚。

    找不到关联台账行（或台账行在读写之间消失）时：
      - 未提交任何修正 → 视为「确认无台账，直接关闭复核」，updated=0 且解除复核；
      - 提交了修正 → 修正无处落盘，返回 ok=False 且**保留** review=1，
        避免用户修正被静默丢弃、复核项从列表永久消失且无重试入口。
    """
    wants_fix = bool(season is not None or episode is not None
                     or (name is not None and str(name).strip())
                     or (path is not None and str(path).strip()))
    with _lock, connx() as c:
        jr = c.execute("SELECT * FROM job WHERE id=?", (int(job_id),)).fetchone()
        if not jr:
            return None
        j = dict(jr)
        det = _review_detail(j)
        sid = int(j.get("sid") or 0)
        raw_name = str(det.get("raw_name") or "")
        dpath = str(det.get("path") or "")
        item = _find_review_item(c, sid, raw_name, dpath, job_id=int(j.get("id") or 0))
        updated = 0
        if item is not None:
            base_sets, base_args = [], []
            if season is not None:
                base_sets.append("season=?"); base_args.append(int(season or 0))
            if episode is not None:
                base_sets.append("episode=?"); base_args.append(int(episode or 0))
            if path is not None and str(path).strip():
                base_sets.append("cd2_path=?"); base_args.append(str(path).strip())
            nm = str(name).strip() if name is not None else ""
            try:
                sets, args = list(base_sets), list(base_args)
                if nm:
                    sets.append("name=?"); args.append(nm)
                if sets:
                    args.append(int(item["id"]))
                    cur = c.execute("UPDATE transferred_item SET " + ", ".join(sets) + " WHERE id=?", args)
                    updated = int(cur.rowcount or 0)
            except sqlite3.IntegrityError:
                # 名称与前一条撞 UNIQUE：仅写回集号/路径，name 保持不变
                if base_sets:
                    args = list(base_args); args.append(int(item["id"]))
                    cur = c.execute("UPDATE transferred_item SET " + ", ".join(base_sets) + " WHERE id=?", args)
                    updated = int(cur.rowcount or 0)
        if wants_fix and updated <= 0:
            # 修正无处落盘：保留复核态，让用户能重试而不是静默丢数据
            return {"ok": False, "job_id": int(job_id), "updated": 0,
                    "code": "no_ledger_item",
                    "error": "未找到可写回的台账行，修正未保存；复核保持开启，可重试"}
        # 复核处置完成即终态：同时把 job.status 置 done（stage/review 一并收口）
        # C-P2-20：只排除「正在重跑」的非终态，防与并发状态交错覆盖。
        # R4-A P1-1 / R4-C-02：原白名单写成 'failed'（真实状态名是 'fail'）且不含 'done'，
        # 而 flag_review 不改 status、收尾还会把 job 写成 done/fail → 生产里这条 UPDATE
        # 命中 0 行却仍返回 ok=True：复核永不解除、接口假成功。改为以 review=1 为准，
        # 只排除 running/queued/pending，并按 rowcount 如实返回。
        cur = c.execute("UPDATE job SET review=0, stage='done', status='done' "
                        "WHERE id=? AND review=1 "
                        "AND status NOT IN ('running','queued','pending')",
                        (int(job_id),))
        closed = int(getattr(cur, "rowcount", 0) or 0)
        if closed <= 0:
            return {"ok": False, "job_id": int(job_id), "updated": updated,
                    "code": "review_not_cleared",
                    "error": "复核未解除：job 已不在复核态，或正在重跑（running/queued/pending）；"
                             "台账修正已写入，可稍后重试关闭"}
        return {"ok": True, "job_id": int(job_id), "updated": updated}


def list_jobs(limit=100, offset=0, before_id=None, since=None, kind=None, status=None,
              review=None):
    """M-10：任务分页查询。limit 上限 500，支持 before_id(游标)/since(时间下界)/
    kind/status 过滤与 offset 偏移；默认按 id 倒序。向后兼容旧的 list_jobs(200) 位置参数。

    status 可为单个状态、逗号分隔的多个状态（status IN）或列表/元组；
    review 为真值时只取 review=1（待人工复核）的任务。
    """
    try:
        _limit = max(1, min(int(limit), 500))
    except Exception:
        _limit = 100
    try:
        _offset = max(0, int(offset or 0))
    except Exception:
        _offset = 0
    where, args = [], []
    if before_id is not None:
        try:
            where.append("id < ?"); args.append(int(before_id))
        except Exception:
            pass
    if since is not None:
        try:
            # A-23：ts 以本地时间文本存储，直接用数值比较会失效（文本 vs 数值）。
            # 将 since(epoch) 转成同格式文本做比较，兼容旧库 TEXT 存储、无需迁移数据。
            _sv = float(since)
            where.append("ts >= ?")
            args.append(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(_sv)))
        except Exception:
            try:
                where.append("ts >= ?")
                args.append(str(since))
            except Exception:
                pass
    if kind:
        where.append("kind = ?"); args.append(str(kind))
    if status:
        _st = status if isinstance(status, (list, tuple, set)) else str(status).split(",")
        _st = [str(x).strip() for x in _st if str(x).strip()]
        if len(_st) == 1:
            where.append("status = ?"); args.append(_st[0])
        elif _st:
            where.append("status IN (%s)" % ",".join("?" * len(_st))); args.extend(_st)
    if review:
        where.append("review = 1")
    sql = "SELECT * FROM job"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
    args.extend([_limit, _offset])
    with connx() as c:
        return [dict(r) for r in c.execute(sql, tuple(args))]


def get_job(jid):
    """M-10：按 id 精确取单条任务，避免 /api/jobs/<id> 全表扫描。"""
    try:
        _id = int(jid)
    except Exception:
        return None
    with connx() as c:
        r = c.execute("SELECT * FROM job WHERE id=?", (_id,)).fetchone()
        return dict(r) if r else None


# 轻量投影：不含 detail（批量预演快照单行可达 120KB，pan_run 约 12KB）。
_JOB_LIGHT_COLS = ("id, kind, target, status, ts, message, sid, stage, "
                   "owner, remote_id")


def list_jobs_light(limit=2000, since=None, statuses=None, kind=None):
    """轻量任务查询：只取状态/文案列，**不取 detail**，limit 上限 5000。

    用途：通知派生、概要统计等只看 status/ts/message 的场景。
    list_jobs() 内部把 limit 夹到 500 且 `SELECT *`，用它做「近 24h 派生通知」
    会静默只覆盖最近 500 条（实测 24h 内有 539 条 → 最早的失败通知丢失），
    并且每次都要读出数百 KB 的 detail。
    """
    try:
        _limit = max(1, min(int(limit), 5000))
    except Exception:
        _limit = 500
    where, args = [], []
    if since is not None:
        try:
            _sv = float(since)
            where.append("ts >= ?")
            args.append(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(_sv)))
        except Exception:
            try:
                where.append("ts >= ?")
                args.append(str(since))
            except Exception:
                pass
    if kind:
        where.append("kind = ?"); args.append(str(kind))
    if statuses:
        _st = [str(x) for x in statuses if str(x)]
        if _st:
            where.append("status IN (%s)" % ",".join("?" * len(_st)))
            args.extend(_st)
    sql = "SELECT %s FROM job" % _JOB_LIGHT_COLS
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(_limit)
    try:
        with connx() as c:
            return [dict(r) for r in c.execute(sql, tuple(args))]
    except Exception:
        return []


def job_status_counts(since=None):
    """按 status 聚合计数（不取任何行内容），供运行态快照 /api/runtime 与概要统计使用。

    D1-P2：原先存在两份同名实现（无参死代码 + 本带 since 版本），已合并为本函数，
    并让异常分支可观测（log 而非静默返回 {}）。
    """
    sql = "SELECT status, COUNT(*) AS n FROM job"
    args = []
    if since is not None:
        try:
            args.append(time.strftime("%Y-%m-%d %H:%M:%S",
                                      time.localtime(float(since))))
            sql += " WHERE ts >= ?"
        except Exception:
            args = []
    sql += " GROUP BY status"
    try:
        with connx() as c:
            return {str(r["status"] or ""): int(r["n"]) for r in c.execute(sql, tuple(args))}
    except Exception as e:
        log.warn("db.job_status_counts", e)
        return {}


def list_jobs_by_sid(sid, limit=20):
    with connx() as c:
        return [dict(r) for r in c.execute("SELECT * FROM job WHERE sid=? ORDER BY id DESC LIMIT ?", (int(sid), limit))]


def add_notif(level, text, kind="", target=""):
    with _lock, connx() as c:
        c.execute("INSERT INTO notif(ts,level,text,kind,target,read) VALUES(?,?,?,?,?,0)",
                  (now(), level, text, kind, target))


def list_notifs(limit=80, offset=0, kind=None, before_ts=None, before_id=None):
    """P2-12 / A-20：通知分页（limit 上限 500，支持 offset 深页 + kind 过滤 +
    (ts,id) 游标 before_ts/before_id 取严格更旧者），避免一次性全量拉取。"""
    try:
        limit = max(1, min(500, int(limit)))
    except Exception:
        limit = 80
    try:
        offset = max(0, int(offset))
    except Exception:
        offset = 0
    where, args = [], []
    if kind:
        where.append("kind = ?")
        args.append(str(kind))
    if before_ts:
        try:
            _bid = int(before_id or 0)
        except Exception:
            _bid = 0
        # 严格更旧：ts < before_ts，或 ts 相同但 id < before_id（与 ORDER BY ts DESC, id DESC 一致）。
        where.append("(ts < ? OR (ts = ? AND id < ?))")
        args.extend([str(before_ts), str(before_ts), _bid])
    sql = "SELECT * FROM notif"
    if where:
        sql += " WHERE " + " AND ".join(where)
    # A-14/A-20：按 (ts,id) 降序，保证"最新在前"且与游标 (ts,id) 语义一致
    # （旧实现只按 id DESC，当 ts 与 id 反相关时会取错窗口、第二页取空）。
    sql += " ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?"
    args.extend([limit, offset])
    with connx() as c:
        return [dict(r) for r in c.execute(sql, tuple(args))]


def notif_unread(kind=None):
    """A-20：未读通知数；kind 非空时仅统计该类型。"""
    with connx() as c:
        if kind:
            r = c.execute("SELECT COUNT(*) FROM notif WHERE read=0 AND kind=?",
                          (str(kind),)).fetchone()
        else:
            r = c.execute("SELECT COUNT(*) FROM notif WHERE read=0").fetchone()
        return int(r[0]) if r else 0


def mark_notifs_read():
    with _lock, connx() as c:
        c.execute("UPDATE notif SET read=1 WHERE read=0")

def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")

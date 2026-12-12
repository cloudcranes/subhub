"""pytest 全局配置：把 SUBHUB_DB 指向临时库，避免污染生产/工作区数据库。"""
import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="subhub_tests_")
os.environ["SUBHUB_DB"] = os.path.join(_TMP, "test.db")
os.environ.setdefault("SUBHUB_PREFIX", "/app/subhub")
# 关键：把 SUBHUB_ENV 也钉到临时目录。core.state.PERSIST_DIR / core.log / accesstoken
# 都以 SUBHUB_ENV/SUBHUB_DB 同级目录为持久化根；若 SUBHUB_ENV 未设，测试会经
# SUBHUB_DB 的临时目录兜底，但显式设置可避免测试读到工作区真实 app/.env（含开发凭据）。
os.environ.setdefault("SUBHUB_ENV", os.path.join(_TMP, ".env"))
os.environ.setdefault("SUBHUB_TOKEN_DISCLOSURE", "loopback")

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_config_env():
    """每个测试前后快照/还原 config.ENV 与 os.environ，消除跨测试污染。

    背景：设置保存链路（api/settings.py POST）在成功时会直接改写 config.ENV 与
    os.environ 并 config.reload()（这是给 live 用的正确行为），但 monkeypatch 无法撤销
    这类「被测代码自己做的直接赋值」。于是诸如 test_aria2_settings_v2231 保存
    ARIA2_VPS_ENABLED=1 后，会把该值泄漏给后续 magnet 路由测试，造成与收集顺序相关的
    假失败。这里用 autouse fixture 在每个用例前后整体快照/还原，保证用例间隔离；
    不改变任何生产语义。
    """
    from core import config
    env_snap = dict(config.ENV)
    os_snap = dict(os.environ)
    try:
        yield
    finally:
        try:
            config.ENV.clear()
            config.ENV.update(env_snap)
        except Exception:
            pass
        try:
            # 还原 os.environ（删掉测试期间新增/改动的键，恢复被删键）
            for k in list(os.environ.keys()):
                if k not in os_snap:
                    os.environ.pop(k, None)
            for k, v in os_snap.items():
                if os.environ.get(k) != v:
                    os.environ[k] = v
        except Exception:
            pass


@pytest.fixture()
def fresh_db():
    """重置测试库并 init（含迁移/孤儿清理），返回 core.db 模块。

    先关闭本线程复用的 TLS 连接，避免删除 -wal/-shm 时旧连接仍持锁导致
    偶发 `sqlite3.OperationalError: database is locked`（后台 worker 线程若仍存活，
    其连接无法从本线程关；删除 DB 文件后 `_tls_conn()` 会因 inode 变更自动重建，
    故只需处理本线程连接 + 对删除加小重试）。
    """
    from core import db
    # 关闭本线程复用的连接（若有），防止 remove 与活跃句柄冲突。
    try:
        _c = getattr(db._TLS, "c", None)
        if _c is not None:
            _c.close()
    except Exception:
        pass
    try:
        db._TLS.c = None
        db._TLS.fid = None
    except Exception:
        pass
    path = os.environ["SUBHUB_DB"]
    import time as _time
    _left = []
    for suf in ("", "-wal", "-shm"):
        fp = path + suf
        for _try in range(5):
            try:
                os.remove(fp)
                break
            except FileNotFoundError:
                break
            except PermissionError:
                # Windows 句柄未释放：短暂退避后重试（旧实现被前面的 except OSError
                # 截获，重试分支永远不可达，删库失败被静默吞掉 → 跨用例污染）。
                _time.sleep(0.02)
            except OSError:
                break
        else:
            if os.path.exists(fp):
                _left.append(fp)
    if _left:
        # 仍被后台线程占用（Windows 不允许删除已打开文件）：换一个全新临时库继续，
        # 既不在旧库上跑（跨用例污染），也不让整个本地套件因平台句柄语义报错。
        newp = path + ".fresh%d" % int(_time.time() * 1000)
        os.environ["SUBHUB_DB"] = newp
        try:
            db._DB = newp
        except Exception:
            pytest.fail("fresh_db 无法删除旧临时库且无法切换新库：%s" % _left[0])
    else:
        # 上一轮可能切换到过 .fresh* 库；本轮删除成功后必须切回标准路径，
        # 否则后续用例继续读上一轮的旧库（跨用例污染）。
        try:
            os.environ["SUBHUB_DB"] = path
            db._DB = path
        except Exception:
            pytest.fail("fresh_db 无法恢复测试库路径：%s" % path)
    db.init()
    return db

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
    """重置测试库并 init（含迁移/孤儿清理），返回 core.db 模块。"""
    path = os.environ["SUBHUB_DB"]
    for suf in ("", "-wal", "-shm"):
        try:
            os.remove(path + suf)
        except OSError:
            pass
    from core import db
    db.init()
    return db

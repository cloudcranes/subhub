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

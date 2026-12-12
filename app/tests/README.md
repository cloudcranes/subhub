# SubHub 后端测试骨架

零依赖单测（pytest，stdlib 为主），`conftest.py` 把 `SUBHUB_DB` 指向临时库，不污染生产。

运行（本仓库布局是 `app/`；根目录也可 `make test`）：
```
cd app && ./run_tests.sh                # 或 python3 -m pytest tests
```

覆盖（护栏）：
- `test_schedule.py`：cron 语法校验、Vixie dom∨dow 语义、稀疏 cron 正向推算（年/闰日/每月）
- `test_cache.py`：LRUDict 淘汰与访问顺序
- `test_metrics.py`：计数器/计时器快照
- `test_normalize.py`：中文数字、季/清晰度解析、集号解析边界（年份/分辨率不误判）
- `test_db.py`：pan_sub CRUD、job 按 sid 查询、通知已读、孤儿租约清理
- `test_cancel.py`：取消 token 命名空间（r:/j:）+ 取消请求计数
- `test_api_subs.py`：创建订阅参数校验（缺字段/非法 cron → 400，正常 → 200）

CI 已执行 `make test`（根目录 `.gitea/workflows/ci.yml`）；本地同样可用
`python3 -m pytest tests -q` 作为合并前门槛。

# tools/ —— 运维脚本（仅入 git 备份，不进 fpk 产物）

`build_clean.py` 的 `EXCLUDE_DIRS` 已包含 `tools`，所以这些脚本**不会**被打进
`subhub.fpk`。它们留在仓库里只是为了：机器/卷出问题时能恢复、变更可审计。

所有脚本都写死了本机路径（`/vol3/1000/code/movies`、`/vol1/@appdata/subhub`），
换机器需先改路径再跑。

| 脚本 | 用途 | 依赖 / 注意 |
|---|---|---|
| `migrate.py` | 迁移/整理核心逻辑（82 KB，SubHub 早期主力） | 读 SmartStrm `config.yaml` 取 WebDAV 凭据（不写死）；`/api/reap/*` 通过 `MIGRATE_PY` 以 root 子进程调用（`py:` 通道默认被 `SUBHUB_ALLOW_PY` 禁用） |
| `ingest.py` | 123 分享转存入库管线（PanSou 搜索 → CloudSaver 转存） | **需 `export CS_USER=… CS_PASS=…`**（历史版本把口令写死，入库前已移除，缺凭据直接退出 2） |
| `strm_selfheal.py` | strm 每日自愈：SmartStrm 00:00 全量同步后比对云端与本地，只补不删 | **root cron `40 0 * * *` 在跑**；从 `/vol1/@appcenter/subhub/access_token.txt` 读 token，不含明文 |
| `strm_relink.py` | strm 重链 | 手动 |
| `uparlib.py` | 库相关辅助 | 手动 |
| `watch2.py` | 等两批 CD2 复制完成 → 收尾整理 → 出片 → 验收 | 跑在 root 下（`py:` 通道 setsid 启动）；`JY`/`WG` 是 CD2 任务 ID，非凭据 |
| `watch_job383.py` | 单任务守护（job 383） | 同上 |
| `ui_dev_server.py` / `ui_strip_dead_css.py` | 前端本地调试 / 清理死 CSS | 开发用 |

## 恢复方式

```bash
git clone https://github.com/cloudcranes/subhub.git
cp -a subhub/tools /vol3/1000/code/movies/   # 或按需单个脚本
```

`strm_selfheal.py` 的 cron 指向 `/vol3/1000/code/movies/tools/strm_selfheal.py`，
恢复后确认 `/etc/cron.d` 或 root crontab 里那条 `40 0 * * *` 还在。

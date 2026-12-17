# SubHub

SubHub 是运行在飞牛 fnOS 上的影视订阅与入库控制台，整合 123 云盘、MoviePilot、SmartStrm、飞牛影视与本机 qBittorrent 磁力下载链路。

## 功能

- 影视订阅、缺失集检测与 123 云盘补全
- 123 云盘分享/离线下载、教父磁力搜索；磁力由本机 qBittorrent 下载后移入转移专用目录，由 CD2 上传 123 云盘；qBittorrent 获取元数据超时判定死链时，可回退 NAS 本机迅雷容器下载（默认开启，XUNLEI_LOCAL_ENABLED=0 可关闭；不经迅雷云盘）
- 订阅批量计划、重试与状态统计
- 片源智能优选：候选画质/编码/HDR/中字/做种打分、渠道健康与失败冷却
- 追更日历与开播调度：按 TMDB 每集播出时间生成排期与缺集清单，开播窗口加密轮询、停更期休眠
- 电影上映窗口守卫：按 TMDB 院线/数字/实体发行日期休眠待上映电影，窗口期加密轮询并通知，支持手动覆盖上映日期
- 上下季自动续订：本季补齐后自动创建下一季订阅；连载中/季间暂缓归档，完结后再归档
- 智能巡检与报告：定时汇总订阅、追更日历、季结构、纠偏、任务、片源与磁盘状态，生成分级异常清单与一键处理入口，并推送巡检摘要
- STRM 生成、媒体库整理与飞牛影视索引修复
- 基于 TMDB 的媒体库审计、重复版本识别与可回滚整理

## 目录

```text
app/                 Python 应用（API、services、integrations、static、tests）
cmd/                 飞牛套件生命周期脚本
config/              套件权限与资源声明
i18n/                套件国际化文案
wizard/              安装向导
manifest             套件元数据
build_clean.py       构建 .fpk 安装包
```

## 本地开发

```bash
cd app
python3 -m pytest -q
python3 app.py
```

应用默认监听回环地址，首次运行前复制 `app/.env.example` 为 `app/.env` 并按需填写配置。不要提交 `.env`、token、Cookie、数据库或运行日志。

## 构建

```bash
python3 build_clean.py
```

构建产物为 `subhub.fpk`，不纳入版本控制。

## 自动发布与应用内更新

- `.github/workflows/release.yml` 在每次推送 `main` 后安装 fnpack 1.2.3、执行
  `build_clean.py`，并把 `subhub.fpk`、`subhub.fpk.sha256`、`version.json` 上传到
  `v<version>` Release；版本取自 `app/core/version.py`，Release 不存在时自动创建。
- 设置页「应用更新」读取
  `https://github.com/<UPDATE_GH_REPO>/releases/latest/download/version.json`，下载并
  校验 SHA256 后由 `cmd/self_update` 停服、备份、覆盖代码、起服并做版本健康校验；
  失败自动回滚到旧版本。日志在应用数据目录的 `self-update.log`。
- 国内网络访问 GitHub 失败时，检查更新会直接报错，不影响应用其它功能。

## 配置与安全

- 默认启用访问认证并只监听 `127.0.0.1`。
- 123 云盘、教父、TMDB、CD2 等凭据通过设置页或环境变量注入，不写入源码。
- 库整理默认 dry-run；应用前需要显式确认，并生成可回滚 manifest。

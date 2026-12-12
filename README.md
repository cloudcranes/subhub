# SubHub

SubHub 是运行在飞牛 fnOS 上的影视订阅与入库控制台，整合 123 云盘、MoviePilot、SmartStrm、飞牛影视与本机 qBittorrent 磁力下载链路。

## 功能

- 影视订阅、缺失集检测与 123 云盘补全
- 123 云盘分享/离线下载、教父磁力搜索；磁力由本机 qBittorrent 下载后移入转移专用目录，由 CD2 上传 123 云盘
- 订阅批量计划、重试与状态统计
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

## 配置与安全

- 默认启用访问认证并只监听 `127.0.0.1`。
- 123 云盘、教父、TMDB、CD2 等凭据通过设置页或环境变量注入，不写入源码。
- 库整理默认 dry-run；应用前需要显式确认，并生成可回滚 manifest。

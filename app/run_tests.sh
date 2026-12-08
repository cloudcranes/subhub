#!/usr/bin/env bash
# SubHub 后端单元测试骨架：纯标准库 + pytest，使用临时库，不影响生产/工作区数据。
cd "$(dirname "$0")"
exec python3 -m pytest tests "$@"

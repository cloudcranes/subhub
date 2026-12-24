# SubHub 开发/CI 入口
PY ?= python3
APP := app

.PHONY: help test test-v compile lint

help:
	@echo "make test      # 运行后端单元测试 (pytest, 临时库)"
	@echo "make test-v    # 详细模式"
	@echo "make compile   # 全量 py_compile 语法检查（含 tests/、build_clean.py）"
	@echo "make lint      # ruff 静态检查（pyflakes 规则，见 ruff.toml）"

test:
	cd $(APP) && $(PY) -m pytest tests

test-v:
	cd $(APP) && $(PY) -m pytest tests -v

# 静态检查：仅启用 pyflakes（F）规则，F401 因 facade re-export 暂豁免（见 ruff.toml）。
lint:
	$(PY) -m ruff check .

# 语法检查覆盖运行时代码 + 测试 + 打包脚本，避免测试/构建脚本自身的语法错误漏网。
compile:
	cd $(APP) && $(PY) -m py_compile app.py core/*.py services/*.py services/clouds/*.py integrations/*.py api/*.py tests/*.py conftest.py && echo "py_compile OK"
	$(PY) -m py_compile build_clean.py && echo "build_clean py_compile OK"

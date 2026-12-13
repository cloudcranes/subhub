#!/usr/bin/env python3
"""SubHub fpk 干净打包器。

问题背景：`fnpack build -d fpk` 会原样打包 `fpk/app`，把开发环境的 `.env`（真实
token/密码）、`.pan123_token.json`、`pan123_token.json`、`access_token.txt`、
`aliyun_token.json`、`jiaofu_cookies.json`、`subhub.db`、`app.log*`、`.pytest_cache`、
`__pycache__`、`tests/`、`data/` 一并塞进 `subhub.fpk` 的 `app.tgz`，干净安装会
种下开发/废弃迅雷配置并泄露密钥。

本脚本把 `fpk` 复制到临时 staging 目录（源目录只读、绝不修改），按排除清单剔除
敏感/无用文件后调用 `fnpack build`，校验产物内确实没有禁用文件，再把生成的
`subhub.fpk` 原子替换回仓库根。

用法（从仓库根执行，与 README/CI 一致）：
  python3 build_clean.py --check      # 只打印选择清单与断言，不打包
  python3 build_clean.py              # staging 构建 + 产物校验 + 原子替换
  python3 build_clean.py --root DIR   # 指定源目录（默认脚本所在目录）
  python3 build_clean.py --no-verify  # 跳过产物内容校验（不推荐）
"""
import argparse
import fnmatch
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

# 任意层级都整目录排除
def _is_excluded_dir(name):
    """目录级排除：命中 EXCLUDE_DIRS，或是 data 的派生目录（data.root.bak 这类备份）。"""
    return name in EXCLUDE_DIRS or name == "data" or name.startswith("data.")


EXCLUDE_DIRS = {
    "__pycache__",
    ".pytest_cache",
    ".git",
    ".idea",
    ".vscode",
    "tests",
    "data",
    "node_modules",
    # 运维脚本（migrate/ingest/strm_selfheal 等）只入 git 备份，绝不进 fpk 产物：
    # 它们含本机绝对路径与 root-only 依赖，装到别的机器上既无用又可能误导。
    "tools",
    # R5-G-03：内部审查报告与 CI 配置不属于运行产物。
    "reports",
    ".gitea",
    # 2.38.0：GitHub Actions 构建/发布配置同样不进 fpk。
    ".github",
}

# 按 basename 匹配排除（大小写敏感）；注意只排除 ".env" 本身，
# ".env.example" 必须保留，安装回调用它生成安全 .env。
EXCLUDE_FILE_PATTERNS = [
    ".env",
    # 注意：不能只写 "*.token.json"——".pan123_token.json" 里是 "_token.json"，
    # 不含 ".token.json" 子串，会漏网，所以统一用 "*token*.json"。
    "*token*.json",
    "*cookie*.json",
    "pan123_token.json",
    "access_token.txt",
    "aliyun_token.json",
    "jiaofu_cookies.json",
    "subhub.db",
    "*.db",
    "*.db-wal",
    "*.db-shm",
    "*.db-*",
    "*.sqlite",
    "*.sqlite3",
    "app.log*",
    "*.log",
    "*.log.lock",
    "*.pyc",
    "*.pyo",
    "*.fpk",
    "*.fpk.*",
    "*.bak",
    "*.pem",
    "*.key",
    "*.p12",
    "id_rsa*",
    "*.sock",
    "*.lock",
    # D-P2-2：测试脚手架与设备文件不得入包
    "conftest.py",
    "pytest.ini",
    "run_tests.sh",
    ".pan123_device.json",
    # B4-P1-6：与 FORBIDDEN_IN_ARTIFACT 对齐（原先只在禁用清单里，排除清单漏了，
    # 导致 select_files 仍会纳入 app/jiaofu_cookies.json.login.json，随后 verify_artifact
    # 命中禁用清单让构建 fail-closed 中止——安全上「宁停勿漏」，但会卡发布）。
    "*.login.json",
    ".env.*",
    "*.crt",
    "*.cer",
    # R5-G-03：开发/CI 文件不进产物。
    "Makefile",
    "requirements-dev.txt",
    ".gitignore",
]

# 必须保留的安全种子：即使命中 ".env.*" 排除规则也不排除（安装回调用它生成安全 .env）。
KEEP_FILES = {".env.example"}

# 打包产物中绝不允许出现的 basename 模式（校验用，比排除清单更严格）
FORBIDDEN_IN_ARTIFACT = [
    ".env",
    "*token*.json",
    "*cookie*.json",
    "pan123_token.json",
    "access_token.txt",
    "aliyun_token.json",
    "jiaofu_cookies.json",
    "subhub.db",
    "*.db",
    "*.db-wal",
    "*.db-shm",
    "*.db-*",
    "*.sqlite",
    "*.sqlite3",
    "app.log*",
    "*.log",
    "*.log.lock",
    "*.pyc",
    "*.pyo",
    # D-P2-1：补齐排除清单里已有、但禁用清单缺失的关键敏感/临时类型
    "*.sock",
    "*.lock",
    "*.pem",
    "*.key",
    "*.p12",
    "id_rsa*",
    "*.bak",
    "*login.json",
    # B4-P1-6：证书类与排除清单对齐（.env.* 不入禁用清单，否则会误伤必需的 .env.example）
    "*.crt",
    "*.cer",
    "*.fpk",
    "*.fpk.*",
    # D-P2-2：测试脚手架/设备文件
    "conftest.py",
    "pytest.ini",
    "run_tests.sh",
    ".pan123_device.json",
    # R5-G-03：开发/CI 文件不得出现在产物中。
    "Makefile",
    "requirements-dev.txt",
    ".gitignore",
]

# 打包产物中绝不允许出现的目录名（任意层级）
FORBIDDEN_DIRS_IN_ARTIFACT = {"__pycache__", ".pytest_cache", "tests", "data",
                              "reports", ".gitea", ".github"}

# 产物中必须存在的安全种子
REQUIRED_IN_ARTIFACT = [".env.example", "index.html"]

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROOT = HERE
FPK_NAME = "subhub.fpk"


def _rel(root, path):
    return os.path.relpath(path, root).replace(os.sep, "/")


def exclusion_reason(rel_path):
    """返回排除原因；不排除则返回空串。rel_path 用 / 分隔（目录以 / 结尾）。"""
    if rel_path.endswith("/"):
        return "dir:" + rel_path.rstrip("/").split("/")[-1]
    parts = rel_path.split("/")
    for seg in parts[:-1]:
        if _is_excluded_dir(seg):
            return "dir:" + seg
    base = parts[-1]
    # B4-P1-6：安全种子必须保留（".env.*" 排除规则会误伤 .env.example）
    if base in KEEP_FILES:
        return ""
    for pat in EXCLUDE_FILE_PATTERNS:
        if fnmatch.fnmatch(base, pat):
            return "file:" + pat
    return ""


def select_files(root):
    """遍历 root，返回 (included, excluded)。

    included: 相对路径列表（/ 分隔），已排除敏感/缓存/测试文件
    excluded: 相对路径列表
    不读取文件内容，不修改任何东西。
    """
    included, excluded = [], []
    for dirpath, dirnames, filenames in os.walk(root):
        for d in sorted(dirnames):
            if _is_excluded_dir(d):
                # 整目录剪枝，记一条目录级排除便于 --check 审计
                excluded.append(_rel(root, os.path.join(dirpath, d)) + "/")
        dirnames[:] = sorted(d for d in dirnames if not _is_excluded_dir(d))
        for fn in sorted(filenames):
            rel = _rel(root, os.path.join(dirpath, fn))
            if exclusion_reason(rel):
                excluded.append(rel)
            else:
                included.append(rel)
    return included, excluded


def _check_required_seed(root):
    seed = os.path.join(root, "app", ".env.example")
    if not os.path.isfile(seed):
        return ["缺少安全种子 app/.env.example"]
    return []


def _read_manifest_version(root):
    p = os.path.join(root, "manifest")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.match(r"\s*version\s*=\s*([0-9][0-9A-Za-z.\-]*)", line)
                if m:
                    return m.group(1)
    except Exception:
        return None
    return None


def _check_version_consistency(root):
    """R4-D P2-14：版本号单一事实源 = app/core/version.py。

    manifest（打包元数据）与 app/static/index.html 的 `var V='...'`（静态资源 busting）
    必须与之一致，否则拒绝打包 —— 镜像仓库曾出现 manifest 停在 2.32.2 而源码已 2.32.3。
    """
    ver_py = os.path.join(root, "app", "core", "version.py")
    if not os.path.isfile(ver_py):
        return ["缺少 app/core/version.py（版本号单一事实源）"]
    try:
        with open(ver_py, "r", encoding="utf-8", errors="replace") as f:
            src = f.read()
    except Exception as e:
        return ["读取 app/core/version.py 失败: %s" % str(e)[:120]]
    m = re.search(r"^\s*VERSION\s*=\s*[\"']([^\"']+)[\"']", src, re.M)
    if not m:
        return ["app/core/version.py 里解析不到 VERSION = \"x.y.z\""]
    ver = m.group(1)
    probs = []
    mv = _read_manifest_version(root)
    # R5-D-15：缺 version 行/缺首页此前被静默跳过，坏包仍能通过 --check。
    if mv is None:
        probs.append("manifest 缺少可解析的 version 行")
    elif mv != ver:
        probs.append("manifest version=%s 与 app/core/version.py VERSION=%s 不一致" % (mv, ver))
    idx = os.path.join(root, "app", "static", "index.html")
    if not os.path.isfile(idx):
        probs.append("缺少 app/static/index.html（前端首页）")
    else:
        try:
            with open(idx, "r", encoding="utf-8", errors="replace") as f:
                html = f.read()
        except Exception:
            html = ""
        if ("V='%s'" % ver) not in html and ('V="%s"' % ver) not in html:
            probs.append("app/static/index.html 的 var V 与 VERSION=%s 不一致" % ver)
    # R5-D-17：应用中心展示的 changelog 版本必须随 VERSION 更新（此前长期停在 1.0.0）。
    for loc in ("zh-CN", "en-US"):
        try:
            with open(os.path.join(root, "i18n", loc), "r", encoding="utf-8",
                      errors="replace") as f:
                txt = f.read()
        except OSError:
            continue
        mm = re.search(r"(?m)^\s*changelog\s*=\s*([0-9][^\s]*)", txt)
        if mm and mm.group(1) != ver:
            probs.append("i18n/%s changelog 版本=%s 与 VERSION=%s 不一致"
                         % (loc, mm.group(1), ver))
    return probs


def _verify_staging(root):
    """无产物时的等效校验：按打包同一规则复制到临时目录，再对副本成员做禁用断言。

    R4-D P1-8：CI 是全新 checkout、没有 subhub.fpk，旧实现
    `if check_artifact and os.path.isfile(art)` 会让「产物不含密钥/库/日志/测试」
    这条防泄露闸门在 CI 永远不执行（等于没有门）。这里对「即将被打包的内容」
    做同样的断言，CI 与本地行为一致。
    """
    staging = tempfile.mkdtemp(prefix="subhub-fpk-verify-")
    try:
        stage_root = os.path.join(staging, "fpk")
        _copy_selected(root, stage_root)
        names = []
        for dirpath, _dirnames, filenames in os.walk(stage_root):
            for fn in filenames:
                names.append(_rel(stage_root, os.path.join(dirpath, fn)))
        problems = []
        for name in names:
            parts = name.rstrip("/").split("/")
            if any(seg in FORBIDDEN_DIRS_IN_ARTIFACT for seg in parts[:-1]):
                problems.append("禁用目录: %s" % name)
                continue
            base = parts[-1]
            for pat in FORBIDDEN_IN_ARTIFACT:
                if fnmatch.fnmatch(base, pat):
                    problems.append("禁用文件: %s" % name)
                    break
        for need in REQUIRED_IN_ARTIFACT:
            if not any(n.rstrip("/").split("/")[-1] == need for n in names):
                problems.append("缺少必需文件: %s" % need)
        if problems:
            raise RuntimeError("staging 等效校验失败（%d 项）:\n  %s"
                               % (len(problems), "\n  ".join(problems[:30])))
        return len(names)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def check(root, check_artifact=False):
    """只做文件选择与断言，不打包。返回 (rc, report_dict)。"""
    included, excluded = select_files(root)
    problems = _check_required_seed(root)
    problems.extend(_check_version_consistency(root))
    leaks = [p for p in included if exclusion_reason(p)]
    if leaks:
        problems.append("入选清单含禁用文件: %s" % ", ".join(leaks[:10]))
    # D-P2-1：--check 不再只做「候选清单自证」（该断言恒为空、实为空转）。
    # 若已存在打包产物，则解包对其真实成员做断言，这才是防泄露闸门。
    art = os.path.join(root, FPK_NAME)
    if check_artifact:
        if os.path.isfile(art):
            try:
                n = verify_artifact(art)
                report_art = "OK（%d 项）" % n
            except Exception as e:
                problems.append("产物校验失败: %s" % str(e)[:300])
                report_art = "FAILED"
        else:
            # R4-D P1-8：无产物（CI 全新 checkout）时对 staging 副本做等效校验，
            # 否则这条闸门在 CI 永不执行。
            try:
                n = _verify_staging(root)
                report_art = "无产物，已对 staging 副本等效校验 OK（%d 项）" % n
            except Exception as e:
                problems.append("staging 等效校验失败: %s" % str(e)[:300])
                report_art = "FAILED"
    # 关键目录/文件必须入选
    for must in ("manifest", "app/app.py", "app/static/index.html", "cmd/install_callback"):
        if must not in included:
            problems.append("缺少必需文件: %s" % must)
    report = {
        "root": root,
        "included": included,
        "excluded": excluded,
        "problems": problems,
        "artifact": locals().get("report_art", "（无产物，跳过解包校验）"),
    }
    return (0 if not problems else 2), report


def _print_check(report):
    inc, exc = report["included"], report["excluded"]
    print("[build_clean] root=%s" % report["root"])
    print("[build_clean] 入选 %d 个文件，排除 %d 个文件" % (len(inc), len(exc)))
    print("[build_clean] 排除清单：")
    for rel in exc:
        print("  - %-52s <- %s" % (rel, exclusion_reason(rel)))
    print("[build_clean] 断言：入选清单不含任何禁用项 ... %s"
          % ("OK" if not [p for p in inc if exclusion_reason(p)] else "FAIL"))
    print("[build_clean] 产物解包校验 ... %s" % report.get("artifact", ""))
    for p in report["problems"]:
        print("[build_clean] PROBLEM: %s" % p)
    print("[build_clean] CHECK %s" % ("OK" if not report["problems"] else "FAILED"))


def _copy_selected(root, stage_root):
    """按 select_files 的同一规则复制到 staging，保留权限。"""
    os.makedirs(stage_root, exist_ok=True)
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not _is_excluded_dir(d))
        for fn in sorted(filenames):
            src = os.path.join(dirpath, fn)
            rel = _rel(root, src)
            if exclusion_reason(rel):
                continue
            dst = os.path.join(stage_root, *rel.split("/"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
            count += 1
    return count


def _artifact_members(fp):
    """打开 subhub.fpk（tar.gz），解出 app.tgz 并返回其成员名列表。"""
    with tarfile.open(fp, "r:*") as outer:
        member = None
        for m in outer.getmembers():
            if m.name.rstrip("/").endswith("app.tgz"):
                member = m
                break
        if member is None:
            raise RuntimeError("产物中未找到 app.tgz")
        f = outer.extractfile(member)
        if f is None:
            raise RuntimeError("无法读取 app.tgz")
        data = f.read()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as inner:
        return [m.name for m in inner.getmembers()]


def _outer_members(fp):
    """打开 subhub.fpk 外层 tar，返回除 app.tgz 外的成员名（cmd/manifest/wizard/config/i18n 等）。"""
    out = []
    with tarfile.open(fp, "r:*") as outer:
        for m in outer.getmembers():
            if m.name.rstrip("/").endswith("app.tgz"):
                continue
            out.append(m.name)
    return out


def verify_artifact(fp):
    """校验产物不含密钥/数据库/日志/缓存/测试，且包含 .env.example。

    D-P2-1：同时校验 app.tgz 成员与外层成员，避免只校验内层、外层携带敏感文件漏网。
    """
    names = _artifact_members(fp)
    names += _outer_members(fp)
    problems = []
    for name in names:
        parts = name.rstrip("/").split("/")
        if any(seg in FORBIDDEN_DIRS_IN_ARTIFACT for seg in parts[:-1]):
            problems.append("禁用目录: %s" % name)
            continue
        base = parts[-1]
        for pat in FORBIDDEN_IN_ARTIFACT:
            if fnmatch.fnmatch(base, pat):
                problems.append("禁用文件: %s" % name)
                break
    for need in REQUIRED_IN_ARTIFACT:
        if not any(n.rstrip("/").split("/")[-1] == need for n in names):
            problems.append("缺少必需文件: %s" % need)
    if problems:
        raise RuntimeError("产物校验失败（%d 项）:\n  %s"
                           % (len(problems), "\n  ".join(problems[:30])))
    return len(names)


def build(root, out=None, fnpack="fnpack", verify=True):
    """staging 构建，源目录只读；成功后原子替换 out（默认 root/subhub.fpk）。"""
    out = out or os.path.join(root, FPK_NAME)
    rc, report = check(root, check_artifact=False)  # 打包前只校验候选清单，产物校验在打包后做
    if rc != 0:
        _print_check(report)
        raise RuntimeError("文件选择检查未通过，拒绝打包")
    staging = tempfile.mkdtemp(prefix="subhub-fpk-build-")
    try:
        stage_root = os.path.join(staging, "fpk")
        copied = _copy_selected(root, stage_root)
        print("[build_clean] staging=%s 已复制 %d 个文件（源目录未修改）"
              % (stage_root, copied))
        # fnpack 把 subhub.fpk 写到「工作目录」而非 -d 指定目录，故 cwd 也设为 staging。
        proc = subprocess.run([fnpack, "build", "-d", stage_root],
                              cwd=stage_root, capture_output=True, text=True)
        sys.stdout.write(proc.stdout or "")
        sys.stderr.write(proc.stderr or "")
        if proc.returncode != 0:
            raise RuntimeError("fnpack build 失败 rc=%d" % proc.returncode)
        built = os.path.join(stage_root, FPK_NAME)
        if not os.path.isfile(built):
            raise RuntimeError("fnpack 未生成 %s" % FPK_NAME)
        if verify:
            n = verify_artifact(built)
            print("[build_clean] 产物校验 OK：app.tgz 共 %d 项，无 .env/token/db/log/cache/tests/data" % n)
        tmp = out + ".tmp"
        shutil.copy2(built, tmp)
        os.replace(tmp, out)
        print("[build_clean] 已原子替换 %s (%d bytes)" % (out, os.path.getsize(out)))
        return out
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description="SubHub fpk 干净打包（排除密钥/数据库/日志/缓存/测试）")
    ap.add_argument("--check", action="store_true", help="只做文件选择与断言，不打包")
    ap.add_argument("--root", default=DEFAULT_ROOT, help="fpk 目录（默认脚本所在目录）")
    ap.add_argument("--out", default="", help="输出 fpk 路径（默认 <root>/subhub.fpk）")
    ap.add_argument("--no-verify", action="store_true", help="跳过产物内容校验")
    args = ap.parse_args(argv)
    root = os.path.abspath(args.root)
    if args.check:
        rc, report = check(root, check_artifact=True)
        _print_check(report)
        return rc
    try:
        build(root, out=(os.path.abspath(args.out) if args.out else None),
              verify=not args.no_verify)
    except Exception as e:
        print("[build_clean] FAILED: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

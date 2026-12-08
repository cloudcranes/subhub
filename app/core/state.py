"""SubHub 全局状态与常量（被 services / api 共享）。

HERE 指向 app/ 目录（本文件位于 app/core/ 下，故取上两级）。
"""
import os

from core import config

# app/ 目录（本文件位于 app/core/ 下，取上两级）
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC = os.path.join(HERE, "static")
PORT = config.safe_int("PORT", 8788, 1, 65535)
AUTO = config.g("SUBHUB_AUTO", "0") == "1"   # 自动跑网盘订阅（默认关，可用 .env 开启）
AUTO_STATE = {"auto": AUTO}
MIGRATE_PY = os.environ.get("MIGRATE_PY", "/vol3/1000/code/movies/migrate.py")
CD2_TOKEN = config.g("CD2_TOKEN", "")
STRM_ROOT = config.g("STRM_ROOT", "/vol2/@team/Downloads/strm/123")

VIDEO_EXTS = {"mp4", "mkv", "mov", "avi", "flv", "m4v", "ts", "wmv", "rmvb",
              "webm", "mpg", "mpeg", "m2ts", "iso"}
_QMAP = [("4320p", "4320p"), ("2160p", "2160p"), ("4k", "2160p"), ("1080p", "1080p"),
         ("720p", "720p"), ("576p", "576p"), ("480p", "480p")]
_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8,
           "九": 9, "十": 10}

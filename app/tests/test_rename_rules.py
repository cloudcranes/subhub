"""重命名规则：显式集号免过滤 / 多集连写 / 中文集号 / 标题清洗 / 批量命名幂等。"""
import pytest

from services import normalize


# ---------- 集号解析 ----------

def test_explicit_sxxexx_bypasses_quality_and_year_filters():
    # 360/480/576/720 是清晰度数值，1900-2099 是年份保护区间；
    # 但带 SxxExx 前缀时它就是集号，不能被过滤掉（火影 360 集、柯南 1997 集）。
    assert normalize._parse_episode("火影忍者 S01E360 1080p.HHWEB.mkv") == 360
    assert normalize._parse_episode("火影忍者 S01E480 1080p.mkv") == 480
    assert normalize._parse_episode("名侦探柯南 (1996)- S01E1997 - 2160p.mkv") == 1997


def test_bare_numbers_still_filtered():
    # 模糊模式（裸数字）仍要过滤，否则电影年份/清晰度会被当成集号
    assert normalize._parse_episode("毕正明的证明 (2025) - 2160p.H265.AAC.mkv") is None
    assert normalize._parse_episode("片名 1080p.mkv") is None


def test_chinese_numeral_episode():
    assert normalize._cn2int("三百六十") == 360
    assert normalize._cn2int("十二") == 12
    assert normalize._cn2int("十") == 10
    assert normalize._cn2int("一千九百九十七") == 1997
    assert normalize._cn2int("两百") == 200
    assert normalize._cn2int("") == 0
    assert normalize._parse_episode("火影忍者 疾风传 第三百六十话 1080p.mkv") == 360
    assert normalize._parse_episode("第十二集.mkv") == 12
    # 显式「第N集」后缀不再套清晰度过滤
    assert normalize._parse_episode("第1080集.mkv") == 1080


def test_episode_range():
    assert normalize._parse_episode_range("剧名 - S01E02 - E03 - 1080p.mkv") == (2, 3)
    assert normalize._parse_episode_range("剧名 S03E21-E22 [1080p].mkv") == (21, 22)
    assert normalize._parse_episode_range("剧名 S01E104 - 2160p.mkv") is None
    assert normalize._parse_episode_range("剧名 S01E01 - 01 - 1080p.mkv") is None
    assert normalize._parse_episode_range("剧名 S01E01-E20.mkv") is None  # 跨度 > 12
    assert normalize._parse_episode_range("没有集号.mkv") is None


# ---------- 标题清洗 ----------

def test_ep_title_drops_subgroup_and_numeric_tails():
    assert normalize._ep_title("[LoliHouse] Some Show - 37 [WebRip 1080p HEVC-10bit].mkv") == ""
    assert normalize._ep_title("炼气十万年- S01E315 - 315 - 1080p.mkv") == ""
    assert normalize._ep_title("剧名 S01E05 真正的标题 1080p.mkv") == "真正的标题"
    assert normalize._ep_title("剧名 S01E05 [字幕组] 标题 [1080p].mkv") == "标题"
    # 没有显式 SxxExx 时不猜标题（避免把整串文件名当标题）
    assert normalize._ep_title("随便一个文件名 1080p.mkv") == ""


# ---------- 目标名生成 ----------

def test_std_name_with_episode_end():
    got = normalize._std_name("剧名 (2023)", 1, 2, "", "1080p", "mkv", episode_end=3)
    assert got == "剧名 (2023) - S01E02-E03 [1080p].mkv"
    # episode_end <= episode 时忽略
    assert normalize._std_name("剧名 (2023)", 1, 2, "", "1080p", "mkv", episode_end=2) == \
        "剧名 (2023) - S01E02 [1080p].mkv"


def test_std_name_season_zero_kept():
    got = normalize._std_name("剧名 (2023)", 0, 1, "", "1080p", "mkv")
    assert "S00E01" in got and "S01E01" not in got


def _item(fid, name, size=100, season=1, ep=1, ep_end=None, quality="1080p"):
    return {"file_id": fid, "name": name, "size": size, "season": season,
            "episode": ep, "episode_end": ep_end, "quality": quality,
            "ext": name.rsplit(".", 1)[-1]}


def test_assign_target_names_versions_are_idempotent():
    items = [_item("1", "沧元图 S01E104 2160p.MWeb.mkv", 444229164, ep=104, quality="2160p"),
             _item("2", "沧元图 (2023)- S01E104 - 2160p.mkv", 444229164, ep=104, quality="2160p")]
    first = normalize.assign_target_names("沧元图 (2023)", "2023", items)
    assert first["1"].endswith("(v2).mkv")
    assert not first["2"].endswith("(v2).mkv")
    # 改名后再跑一次（用新名 + 相同 size）必须得到相同结果，否则重跑会来回互换
    again = [_item("1", first["1"], 444229164, ep=104, quality="2160p"),
             _item("2", first["2"], 444229164, ep=104, quality="2160p")]
    assert normalize.assign_target_names("沧元图 (2023)", "2023", again) == first


def test_assign_target_names_multi_episode():
    got = normalize.assign_target_names(
        "辉夜大小姐想让我告白 (2019)", "2019",
        [_item("1", "辉夜大小姐想让我告白 (2019)- S01E02 - E03 - 1080p.mkv", ep=2, ep_end=3)])
    assert got["1"] == "辉夜大小姐想让我告白 (2019) - S01E02-E03 [1080p].mkv"

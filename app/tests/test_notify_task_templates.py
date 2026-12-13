"""任务通知模板：Markdown 给通用推送，纯文本给飞书/Telegram。

线上通知原先只有一句流水账；这里锁定模板的关键结构，避免改回无排版文本。
"""
import json
import os

from services import notify


def _cfg(monkeypatch, **over):
    vals = {
        "NOTIFY_PUSH_URL": "",
        "NOTIFY_PUSH_IMAGE_EXTRA": "",
        "NOTIFY_FEISHU_WEBHOOK": "",
        "NOTIFY_TG_TOKEN": "",
        "NOTIFY_TG_CHAT": "",
    }
    vals.update(over)
    monkeypatch.setattr(notify.config, "g", lambda k, d="": vals.get(k, d))


def test_task_md_has_status_fields_errors_and_footer():
    md = notify.task_md(
        "fail", "某剧", "源不可用",
        stats=[("新增", "0 集")],
        target="/123云盘/EMBY/某剧",
        retry="2026-12-13 20:00:00",
        attempt=3,
        errors=[{"title": "磁力A", "error": "无种子"}])
    assert md.startswith("**❌ 转存失败**")
    assert "- **订阅**：`某剧`" in md
    assert "- **次数**：第 3 次" in md
    assert "- **新增**：0 集" in md
    assert "- **详情**：源不可用" in md
    assert "  - **磁力A**：无种子" in md
    assert "- **目标**：`/123云盘/EMBY/某剧`" in md
    assert "- **重试**：2026-12-13 20:00:00" in md
    assert md.rstrip().endswith("*")


def test_task_text_is_plain_without_markdown_markers():
    txt = notify.task_text(
        "ok", "某剧", "完成",
        stats=[("新增", "12 集")], target="/123云盘/EMBY/某剧")
    assert "**" not in txt and "`" not in txt
    assert "订阅：某剧" in txt
    assert "新增：12 集" in txt
    assert "目标：/123云盘/EMBY/某剧" in txt


def test_task_md_truncates_error_list_after_five():
    errors = [{"title": "磁力%d" % i, "error": "失败"} for i in range(7)]
    md = notify.task_md("fail", "某剧", "", errors=errors)
    assert md.count("  - **磁力") == 5
    assert "…另有 2 条" in md


def test_task_md_escapes_control_chars_in_detail():
    md = notify.task_md("fail", "某剧", "标题 *重点* _下划线_ [链接]")
    assert r"标题 \*重点\* \_下划线\_ \[链接\]" in md


def test_task_md_shows_http_poster_at_top():
    md = notify.task_md("ok", "某剧", "", poster="https://image.tmdb.org/t/p/w500/a.jpg")
    assert md.startswith("![海报](https://image.tmdb.org/t/p/w500/a.jpg)\n")


def test_task_md_ignores_non_http_poster():
    md = notify.task_md("ok", "某剧", "", poster="javascript:alert(1)")
    assert "![海报]" not in md


def test_task_md_escapes_poster_url_brackets():
    md = notify.task_md("ok", "某剧", "", poster="https://x/a(1).jpg")
    assert "https://x/a%281%29.jpg" in md


def test_sub_poster_uses_subscription_tmdb_fields(monkeypatch):
    from services import transfer, tmdb
    seen = {}

    def _poster(name, media_type="tv", tmdb_id=0):
        seen.update(name=name, media_type=media_type, tmdb_id=tmdb_id)
        return "https://image.tmdb.org/t/p/w500/p.jpg"

    monkeypatch.setattr(tmdb, "poster_url", _poster)
    url = transfer._sub_poster({"name": "某剧", "media_type": "movie", "tmdb_id": 42})
    assert url.endswith("/p.jpg")
    assert seen == {"name": "某剧", "media_type": "movie", "tmdb_id": 42}


def test_task_title_uses_same_status_words():
    assert notify.task_title(
        "magnet", "某剧", "（12 集等待 CD2 上传）") == \
        "🧲 SubHub 磁力下载 · 某剧（12 集等待 CD2 上传）"
    assert notify.task_title("ok", "某剧", "（新增 1 集）") == \
        "✅ SubHub 转存完成 · 某剧（新增 1 集）"


def test_send_task_passes_markdown_and_plain_fallback(monkeypatch):
    seen = {}

    def _send(text, title="", on_done=None, md=None, image=""):
        seen.update(text=text, title=title, md=md, image=image)
        return {"ok": True, "queued": True}

    monkeypatch.setattr(notify, "send", _send)
    notify.send_task(
        "partial", "某剧", "已下载 10 集，失败 2 条",
        title_suffix="（新增 10 集，部分未完成）",
        stats=[("新增", "10 集")],
        errors=[{"title": "磁力B", "error": "超时"}])
    assert seen["title"].startswith("⚠️ SubHub 部分完成 · 某剧")
    assert "**" in seen["md"] and "  - **磁力B**：超时" in seen["md"]
    assert "**" not in seen["text"]
    assert "订阅：某剧" in seen["text"]


def test_send_sync_routes_markdown_to_push_and_plain_to_feishu(monkeypatch):
    _cfg(monkeypatch,
         NOTIFY_PUSH_URL="http://push.local/api/push/tok",
         NOTIFY_FEISHU_WEBHOOK="http://feishu.local/hook/tok")
    push, feishu = [], []

    monkeypatch.setattr(notify, "_get",
                        lambda url, params, timeout=8: push.append(params) or json.dumps({"success": True}))
    monkeypatch.setattr(notify, "_post_json",
                        lambda url, payload, timeout=8: feishu.append(payload) or json.dumps({"code": 0}))

    md = notify.task_md("ok", "某剧", "完成", stats=[("新增", "1 集")])
    txt = notify.task_text("ok", "某剧", "完成", stats=[("新增", "1 集")])
    r = notify._send_sync(txt, notify.task_title("ok", "某剧", "（新增 1 集）"), md=md)
    assert r["ok"] is True and r["sent"] == 2
    assert push[0]["type"] == "markdown" and push[0]["content"] == md
    assert feishu[0]["msg_type"] == "text"
    assert feishu[0]["content"]["text"].startswith("✅ SubHub 转存完成 · 某剧")
    assert "**" not in feishu[0]["content"]["text"]


def test_send_sync_posts_image_extra_before_text_card(monkeypatch):
    _cfg(monkeypatch,
         NOTIFY_PUSH_URL="http://push.local/api/push/tok",
         NOTIFY_PUSH_IMAGE_EXTRA='{"qqbot":{"channelType":"media","file_type":1,"url":"{url}"}}')
    posts, gets = [], []

    monkeypatch.setattr(notify, "_post_json",
                        lambda url, payload, timeout=8: posts.append(payload) or json.dumps({"success": True, "code": 200}))
    monkeypatch.setattr(notify, "_get",
                        lambda url, params, timeout=8: gets.append(params) or json.dumps({"success": True}))

    r = notify._send_sync("正文", "标题", md="**正文**",
                          image="https://image.tmdb.org/t/p/w500/a.jpg")
    assert r["ok"] is True and r["sent"] == 1
    assert posts[0]["content"] == "https://image.tmdb.org/t/p/w500/a.jpg"
    assert posts[0]["extraData"]["qqbot"]["channelType"] == "media"
    assert posts[0]["extraData"]["qqbot"]["url"].endswith("/a.jpg")
    assert gets[0]["content"] == "**正文**"


def test_send_sync_image_failure_keeps_text_push(monkeypatch):
    _cfg(monkeypatch,
         NOTIFY_PUSH_URL="http://push.local/api/push/tok",
         NOTIFY_PUSH_IMAGE_EXTRA='{"qqbot":{"channelType":"media","file_type":1,"url":"{url}"}}')
    monkeypatch.setattr(notify, "_post_json",
                        lambda url, payload, timeout=8: json.dumps({"success": False, "code": 500, "message": "upload failed"}))
    monkeypatch.setattr(notify, "_get", lambda url, params, timeout=8: json.dumps({"success": True}))

    r = notify._send_sync("正文", "标题", md="**正文**", image="https://x/a.jpg")
    assert r["ok"] is True and r["sent"] == 1
    assert any(e.startswith("push_image:") for e in r["errors"])


def test_send_task_separates_poster_when_image_extra_configured(monkeypatch):
    _cfg(monkeypatch,
         NOTIFY_PUSH_URL="http://push.local/api/push/tok",
         NOTIFY_PUSH_IMAGE_EXTRA='{"qqbot":{"channelType":"media","file_type":1,"url":"{url}"}}')
    seen = {}

    def _send(text, title="", on_done=None, md=None, image=""):
        seen.update(text=text, title=title, md=md, image=image)
        return {"ok": True, "queued": True}

    monkeypatch.setattr(notify, "send", _send)
    notify.send_task("ok", "某剧", "完成", stats=[("新增", "1 集")],
                     poster="https://image.tmdb.org/t/p/w500/p.jpg")
    assert seen["image"] == "https://image.tmdb.org/t/p/w500/p.jpg"
    assert "![海报]" not in seen["md"]


def test_send_task_keeps_markdown_poster_without_image_extra(monkeypatch):
    _cfg(monkeypatch)
    seen = {}

    def _send(text, title="", on_done=None, md=None, image=""):
        seen.update(text=text, title=title, md=md, image=image)
        return {"ok": True, "queued": True}

    monkeypatch.setattr(notify, "send", _send)
    notify.send_task("ok", "某剧", "完成", poster="https://image.tmdb.org/t/p/w500/p.jpg")
    assert seen["image"] == ""
    assert seen["md"].startswith("![海报](https://image.tmdb.org/t/p/w500/p.jpg)\n")


def test_send_task_skips_poster_for_skip_status(monkeypatch):
    _cfg(monkeypatch)
    seen = {}

    def _send(text, title="", on_done=None, md=None, image=""):
        seen.update(text=text, title=title, md=md, image=image)
        return {"ok": True, "queued": True}

    monkeypatch.setattr(notify, "send", _send)
    notify.send_task("skip", "某剧", "123 无可用候选",
                     poster="https://image.tmdb.org/t/p/w500/p.jpg")
    assert seen["image"] == ""
    assert "![海报]" not in seen["md"]


def test_transfer_task_notifications_go_through_template():
    """任务生命周期通知必须走 send_task；漏一处就会退回无排版文本。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "services", "transfer.py"), encoding="utf-8") as f:
        src = f.read()
    assert "notify.send(" not in src
    assert src.count("notify.send_task(") >= 9

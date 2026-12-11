#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ingest.py — 123 分享转存入库管线 (P2)
链路: PanSou 搜索 -> 解析 123 分享 -> CloudSaver share-info -> 转存到 123/EMBY/<分类>
用法:
  python3 ingest.py search  "凡人修仙传"            # PanSou 搜 123 分享
  python3 ingest.py folders --parent 6543013        # 列出某目录子项(含 cid)
  python3 ingest.py info    "<分享链接或 shareCode>" [--pwd VtmO]   # share-info, 不改动
  python3 ingest.py transfer "<分享链接或 shareCode>" [--pwd VtmO] --category 国漫 [--yes]
                                                      # 转存; 无 --yes 仅打印计划(dry-run)
  python3 ingest.py verify  <newCid>                # 校验目标目录已出现
说明:
  - CloudSaver 仅负责 123 转存(其搜索频道未配); 搜索走 PanSou.
  - 转存目标默认是 EMBY(6543013) 的分类子目录; --category 指定分类名, 或 --folder-cid 直指.
  - 全程只调 127.0.0.1 本机服务; 不批量、不预解析 CDN, 零风控.
"""
import os, sys, json, re, argparse, urllib.request, urllib.parse, urllib.error

CLOUDSAVER = "http://127.0.0.1:8008/api"
PANSOU     = "http://127.0.0.1:8889/api"
# CloudSaver 凭据只从环境变量取，禁止写死在本文件（入库仓库）。
#   export CS_USER=admin CS_PASS='<cloudsaver 口令>'
CS_USER    = os.environ.get("CS_USER", "")
CS_PASS    = os.environ.get("CS_PASS", "")
EMBY_CID   = "6543013"


def _need_creds():
    """缺凭据时给出可操作报错，而不是在登录时抛 401。"""
    if not CS_USER or not CS_PASS:
        sys.stderr.write(
            "缺少 CloudSaver 凭据：请先 export CS_USER=<用户> CS_PASS=<口令>\n"
            "（历史版本把口令写死在本文件，入库前已移除。）\n")
        raise SystemExit(2)

# 123 分享链接解析: /s/<shareCode>  ?pwd=xxxx  或 提取码:xxxx
RE_123 = re.compile(r"123[^/]*\.com/s/([^?\s]+?)(?:\?.*?(?:pwd=([A-Za-z0-9]{4}))|.*?提取码[：:]\s*([A-Za-z0-9]{4}))?$")

def _req(method, url, body=None, headers=None, timeout=40):
    data = None
    h = {"Content-Type": "application/json", "Accept": "application/json"}
    if headers: h.update(headers)
    if body is not None:
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except Exception:
        return {"_raw": raw[:2000]}

_token = None
def cs_login():
    global _token
    _need_creds()
    r = _req("POST", CLOUDSAVER + "/user/login", {"username": CS_USER, "password": CS_PASS})
    _token = r.get("token") or (r.get("data") or {}).get("token")
    if not _token:
        raise SystemExit("CloudSaver 登录失败: %s" % json.dumps(r, ensure_ascii=False)[:300])
    return _token

def cs(method, path, body=None, params=None):
    global _token
    if not _token: cs_login()
    url = CLOUDSAVER + path
    if params: url += "?" + urllib.parse.urlencode(params)
    r = _req(method, url, body, {"Authorization": "Bearer " + _token})
    return r

def parse_share(text, pwd=None):
    text = text.strip()
    m = RE_123.search(text)
    if m:
        code = m.group(1)
        rc = m.group(2) or m.group(3) or pwd
        return code, rc
    # 直接给 shareCode
    if re.fullmatch(r"[A-Za-z0-9-]+", text) and "/" not in text:
        return text, pwd
    raise SystemExit("无法解析 123 分享: %r" % text)

def pansou_search(kw, cloud_types=None, res="merge"):
    body = {"kw": kw, "res": res}
    if cloud_types: body["cloud_types"] = cloud_types
    return _req("POST", PANSOU + "/search", body)

def share_info(shareCode, receiveCode):
    return cs("GET", "/pan123/share-info", params={"shareCode": shareCode, "receiveCode": receiveCode or ""})

def folders(parentCid=None):
    p = {}
    if parentCid: p["parentCid"] = parentCid
    return cs("GET", "/pan123/folders", params=p if p else None)

def find_child_cid(parentCid, name):
    r = folders(parentCid)
    items = r.get("data") or r.get("list") or []
    for it in items:
        if it.get("name") == name or it.get("fileName") == name:
            return str(it.get("cid") or it.get("fileId") or it.get("id"))
    raise SystemExit("在 %s 下未找到分类 '%s'; 现有: %s" % (
        parentCid, name, ", ".join(i.get("name") or i.get("fileName","") for i in items)))

def resolve_path(parentCid, path):
    cur = parentCid
    for seg in [s for s in path.split("/") if s]:
        cur = find_child_cid(cur, seg)
    return cur

def save(shareInfoList, shareCode, receiveCode, folderId):
    body = {
        "shareInfoList": shareInfoList,
        "shareCode": shareCode,
        "receiveCode": receiveCode or "",
        "fileId": shareInfoList[0].get("fileId"),
        "folderId": str(folderId),
        "fids": [x.get("fileId") for x in shareInfoList],
    }
    return cs("POST", "/pan123/save", body)

def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s1 = sub.add_parser("search"); s1.add_argument("kw")
    s2 = sub.add_parser("folders"); s2.add_argument("--parent", default=None)
    s3 = sub.add_parser("info"); s3.add_argument("share"); s3.add_argument("--pwd", default=None)
    s4 = sub.add_parser("transfer"); s4.add_argument("share"); s4.add_argument("--pwd", default=None)
    s4.add_argument("--category", default=None); s4.add_argument("--folder-cid", default=None)
    s4.add_argument("--parent", default=EMBY_CID); s4.add_argument("--yes", action="store_true")
    s5 = sub.add_parser("verify"); s5.add_argument("parent"); s5.add_argument("--name", default=None)
    a = ap.parse_args()

    if a.cmd == "search":
        print(json.dumps(pansou_search(a.kw, ["123"]), ensure_ascii=False)[:4000]); return

    if a.cmd == "folders":
        print(json.dumps(folders(a.parent), ensure_ascii=False)[:4000]); return

    if a.cmd == "info":
        code, rc = parse_share(a.share, a.pwd)
        print("shareCode=%s receiveCode=%s" % (code, rc))
        print(json.dumps(share_info(code, rc), ensure_ascii=False)[:3000]); return

    if a.cmd == "verify":
        print(json.dumps(folders(a.parent), ensure_ascii=False)[:4000]); return

    if a.cmd == "transfer":
        code, rc = parse_share(a.share, a.pwd)
        print("shareCode=%s receiveCode=%s" % (code, rc))
        info = share_info(code, rc)
        data = info.get("data") or {}
        lst = data.get("list") or []
        if not lst:
            print("share-info 无文件: " + json.dumps(info, ensure_ascii=False)[:800]); return
        for it in lst:
            print("  文件: %s  size=%s folder=%s fileId=%s" % (
                it.get("fileName"), it.get("fileSize"), it.get("isFolder"), it.get("fileId")))
        if a.folder_cid:
            target = a.folder_cid
        elif a.category:
            target = resolve_path(a.parent, a.category)
        else:
            target = EMBY_CID
        print("目标目录 cid=%s (parent=%s)" % (target, a.parent))
        if not a.yes:
            print("[dry-run] 未转存。加 --yes 执行。")
            return
        r = save(lst, code, rc, target)
        print("转存结果: " + json.dumps(r, ensure_ascii=False)[:1500])

if __name__ == "__main__":
    main()

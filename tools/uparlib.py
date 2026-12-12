# -*- coding: utf-8 -*-
"""123 并行分片上传库（解决串行 0.53MB/s 瓶颈）。

用法：
    import uparlib
    ok, fid, msg = uparlib.upload_file_par(local_path, parent_id, name, etag, workers=8)
"""
import os, time, hashlib
from concurrent.futures import ThreadPoolExecutor

API = "https://yun.123pan.cn"


def _md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def upload_file_par(local_path, parent_id, name="", etag="", workers=8, chunk=16 * 1024 * 1024,
                     log=None, timeout=1800):
    """并行预签名分片上传；返回 (ok, file_id, msg)。"""
    from integrations import pan123
    size = os.path.getsize(local_path)
    if not etag:
        etag = _md5(local_path)
    name = name or os.path.basename(local_path)
    d = pan123.upload_request(parent_id, name, size, etag)
    fid = str(((d.get("Info") or {}).get("FileId")) or d.get("FileId") or "")
    if d.get("Reuse") and fid and fid != "0":
        return True, fid, "秒传"
    if not d.get("Key"):
        return False, "", "上传任务未返回 Key"
    common = {"StorageNode": d.get("StorageNode"), "bucket": d.get("Bucket"),
              "key": d.get("Key"), "uploadId": d.get("UploadId")}
    count = max(1, (size + chunk - 1) // chunk)
    ar = pan123._req(API + "/b/api/file/s3_repare_upload_parts_batch",
                     dict(common, partNumberStart=1, partNumberEnd=count + 1))
    urls = ((ar.get("data") or {}).get("presignedUrls") or {})
    if not urls:
        ar = pan123._req(API + "/b/api/file/s3_upload_object/auth",
                         dict(common, partNumberStart=1, partNumberEnd=2))
        urls = ((ar.get("data") or {}).get("presignedUrls") or {})
        count = 1
    if not urls:
        return False, "", "取上传地址失败：%s" % (ar.get("message") or ar.get("code"))
    # R5-D-19：逐片按需读取，不再把整个文件的所有分片预先读进内存（几十 GB 会 OOM）。
    # 峰值内存 = workers × chunk（默认 8×16MB），而不是文件大小。
    def put(i):
        url = urls.get(str(i + 1)) or urls.get(i + 1)
        if not url:
            return i, None
        with open(local_path, "rb") as f:
            f.seek(i * chunk)
            data = f.read(min(chunk, size - i * chunk))
        st = pan123.requests_put(url, data)
        return i, st

    t0 = time.time()
    okc = 0
    bad = []
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as ex:
        for i, st in ex.map(put, range(count)):
            if st == 200:
                okc += 1
            else:
                bad.append((i + 1, st))
    dt = max(time.time() - t0, 0.1)
    if log:
        log("   上传 %d/%d 片 %.1fMB 用时 %.0fs (%.2f MB/s)" %
            (okc, count, size / 1048576.0, dt, size / 1048576.0 / dt))
    if bad:
        return False, "", "分片失败：%s" % bad[:5]
    bp = dict(common)
    bp["fileId"] = ((d.get("Info") or {}).get("FileId") or d.get("FileId") or 0)
    bp["fileSize"] = size
    bp["isMultipart"] = count > 1
    cr = pan123._req(API + "/b/api/file/upload_complete/v2", bp)
    if cr.get("code") != 0:
        return False, "", "合并上传失败：%s" % (cr.get("message") or cr.get("code"))
    nid = str(((cr.get("data") or {}).get("file_info") or {}).get("FileId") or bp["fileId"] or "")
    return bool(nid and nid != "0"), nid, "上传完成"

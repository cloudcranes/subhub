#!/usr/bin/env python3
"""按「确认死代码 class 清单」从 CSS 中剔除规则。
策略：逐条规则解析选择器列表，凡选择器里引用了死 class 的，整条选择器剔除；
      若一条规则的所有选择器都被剔除，则整块规则删除。
不动 :root / html.light 里的自定义属性，不动 @media / @keyframes 结构。
注释先替换成占位符再处理，避免注释里的 class 名误杀活规则，处理完还原。
用法：python3 tools/ui_strip_dead_css.py <in.css> <out.css> [--report r.json]
"""
import json
import re
import sys

DEAD = """
addbox c-t dl-bar dl-cand dl-cand-head dl-cands dl-err dl-fa dl-file-head dl-fill dl-fn
dl-fs dl-ft dl-ftable dl-lib dl-loc dl-name dl-research dl-sub dl-table fixbtn flibcard
flibchev flibgrid flibicon flibinfo info loc-have loc-miss mfixbtn mfoot mmeta mnext modal
modal-actions modal-body modal-close modal-head modal-mask mprog mrate mstar myear pv-tree
row-have sc-actions sc-badges sc-body sc-empty sc-foot sc-kw sc-meta sc-name sc-poster sc-top
short sr-actions srlist srrow ta-sep task-stats tmdb-badge tmdb-tag tstat
""".split()

DEAD_RE = re.compile(r"\.(?:%s)(?![\w-])" % "|".join(re.escape(c) for c in DEAD))
PLACEHOLDER_RE = re.compile(r"^(?:\s|\x00C\d+\x00)*")

COMMENTS = []
removed_selectors = []
removed_rules = 0
partial = []


def hide_comments(css):
    out = []
    i = 0
    n = len(css)
    while i < n:
        c = css[i]
        if c == "/" and i + 1 < n and css[i + 1] == "*":
            j = css.find("*/", i + 2)
            if j < 0:
                j = n - 2
            COMMENTS.append(css[i:j + 2])
            out.append("\x00C%d\x00" % (len(COMMENTS) - 1))
            i = j + 2
            continue
        if c in "\"'":
            q = c
            j = i + 1
            while j < n:
                if css[j] == "\\":
                    j += 2
                    continue
                if css[j] == q:
                    j += 1
                    break
                j += 1
            out.append(css[i:j])
            i = j
            continue
        out.append(c)
        i += 1
    return "".join(out)


def restore_comments(css):
    return re.sub(r"\x00C(\d+)\x00", lambda m: COMMENTS[int(m.group(1))], css)


def is_at(head):
    """head 可能以注释占位符开头，必须先剥掉再判 @ 规则。"""
    return PLACEHOLDER_RE.sub("", head, count=1).startswith("@")


def split_top(css):
    blocks = []
    buf = []
    i = 0
    n = len(css)
    while i < n:
        c = css[i]
        if c == "{":
            depth = 1
            j = i + 1
            while j < n and depth:
                if css[j] == "{":
                    depth += 1
                elif css[j] == "}":
                    depth -= 1
                j += 1
            head = "".join(buf)
            body = css[i + 1:j - 1]
            buf = []
            blocks.append(("at" if is_at(head) else "rule", head, body))
            i = j
            continue
        buf.append(c)
        i += 1
    return blocks, "".join(buf)


def split_selectors(head):
    out = []
    cur = []
    depth = 0
    for ch in head:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        if ch == "," and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return [s for s in (x.strip() for x in out) if s]


def process(head, body):
    global removed_rules
    m = PLACEHOLDER_RE.match(head)
    lead = m.group(0) if m else ""
    rest = head[len(lead):]
    sels = split_selectors(rest)
    keep = []
    for s in sels:
        if DEAD_RE.search(s):
            removed_selectors.append(s)
        else:
            keep.append(s)
    if not keep:
        removed_rules += 1
        return ""
    if len(keep) != len(sels):
        partial.append({"from": rest.strip(), "to": keep})
    return "%s%s{%s}" % (lead, ",".join(keep), body)


def walk(body):
    blocks, tail = split_top(body)
    out = []
    for kind, head, b in blocks:
        if kind == "rule":
            r = process(head, b)
            if r:
                out.append(r)
        else:
            h = PLACEHOLDER_RE.sub("", head, count=1).lower()
            if h.startswith(("@media", "@supports", "@container")):
                inner = walk(b)
                if inner.strip():
                    out.append("%s{%s}" % (head, inner))
            else:
                out.append("%s{%s}" % (head, b))
    return "".join(out) + tail


def main():
    src, dst = sys.argv[1], sys.argv[2]
    report = None
    if "--report" in sys.argv:
        report = sys.argv[sys.argv.index("--report") + 1]
    raw = open(src, encoding="utf-8").read()
    res = restore_comments(walk(hide_comments(raw)))
    open(dst, "w", encoding="utf-8").write(res)
    info = {
        "dead_classes": len(DEAD),
        "removed_rule_blocks": removed_rules,
        "removed_selectors": len(removed_selectors),
        "selectors": sorted(set(removed_selectors)),
        "partial_lists": partial,
        "bytes_before": len(raw),
        "bytes_after": len(res),
    }
    if report:
        json.dump(info, open(report, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(json.dumps({k: v for k, v in info.items() if k not in ("selectors", "partial_lists")},
                     ensure_ascii=False))
    print("partial_lists=%d  unique_selectors=%d" % (len(partial), len(set(removed_selectors))))


if __name__ == "__main__":
    main()

"""内置规则集 + 布尔表达式解析（纯函数，无 IO / 无全局 config）。

借鉴 MoviePilot FilterModule / RuleParser：

- BUILTIN：内置规则集，每条规则由 include / exclude 正则组成（均大小写不敏感），
  对候选文本 raw（title + note + name + desc）判定命中。
- 布尔表达式文法：优先级 ! > & > |，支持括号 ()；空白忽略。
  原子为内置规则名（大小写不敏感）或自定义关键词（大小写不敏感子串匹配）。
- 空表达式视为命中（True）；语法错误由 validate 返回 (False, err)，eval 抛 ParseError。

唯一内部依赖：from services import metainfo（metainfo 不反向依赖本模块，无循环）。
"""
import re

from services import metainfo


class ParseError(Exception):
    """布尔表达式语法错误。"""


# 内置规则集：键为大写规则名，value 为 include / exclude 正则字符串列表。
# 正则在 _COMPILED 中统一按 IGNORECASE 预编译。
BUILTIN = {
    "4K": {"include": ["2160p", "4k", "uhd"], "exclude": []},
    "1080P": {"include": ["1080p", "fhd"], "exclude": []},
    "720P": {"include": ["720p"], "exclude": []},
    "CNSUB": {
        "include": ["中字", "简体", "繁体", "简中", "繁中", "cnsub", "chs", "cht", "字幕"],
        "exclude": [],
    },
    "HDR": {"include": [r"hdr10\+?", "hdr", r"dolby.?vision", "dovi", r"\bdv\b"], "exclude": []},
    "H265": {"include": ["x265", "h265", "hevc", r"h\.265"], "exclude": []},
    "H264": {"include": ["x264", "h264", "avc", r"h\.264"], "exclude": []},
    "BLURAY": {"include": [r"blu-?ray", "bdrip", "brrip", "remux"], "exclude": []},
    "WEBDL": {"include": [r"web-?dl", "webrip", r"\bweb\b"], "exclude": []},
    "DOLBY": {"include": ["dolby", "杜比"], "exclude": []},
    "ATMOS": {"include": ["atmos"], "exclude": []},
    "GZ": {"include": ["国语", "国配", "普通话"], "exclude": []},
}

# 预编译（大小写不敏感），避免每次匹配重复编译。
_COMPILED = {
    name: {
        "include": [re.compile(p, re.IGNORECASE) for p in rule["include"]],
        "exclude": [re.compile(p, re.IGNORECASE) for p in rule["exclude"]],
    }
    for name, rule in BUILTIN.items()
}

# 原子标识符允许的单个字符：英文 / 数字 / 下划线 / 中文。
_IDENT_RE = re.compile(r"[A-Za-z0-9_\u4e00-\u9fff]")

_OPERATORS = set("&|!()")


def list_rulesets():
    """返回排序后的内置规则名列表。"""
    return sorted(BUILTIN.keys())


def _to_text(text_or_cand):
    """把 str / dict 候选统一转成 raw 文本；其它类型返回空串。"""
    if isinstance(text_or_cand, str):
        return text_or_cand
    if isinstance(text_or_cand, dict):
        try:
            return metainfo.parse(text_or_cand).get("raw", "") or ""
        except Exception:
            return ""
    return ""


def ruleset_match(name, text_or_cand):
    """判断候选文本是否命中指定内置规则集。

    name 大小写不敏感匹配 BUILTIN 键；未知规则名返回 False。
    include 任一命中且 exclude 全不命中 → True。
    """
    if not isinstance(name, str):
        return False
    rule = _COMPILED.get(name.upper())
    if rule is None:
        return False
    text = _to_text(text_or_cand)
    if not text:
        return False
    if not any(p.search(text) for p in rule["include"]):
        return False
    if any(p.search(text) for p in rule["exclude"]):
        return False
    return True


# ---------- tokenizer ----------
def _tokenize(expr):
    """把表达式切分为 token 列表；token = (kind, value)。

    kind ∈ {"IDENT", "&", "|", "!", "(", ")"}。
    """
    tokens = []
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if ch.isspace():
            i += 1
            continue
        if ch in _OPERATORS:
            tokens.append((ch, ch))
            i += 1
            continue
        if _IDENT_RE.match(ch):
            j = i
            while j < n and _IDENT_RE.match(expr[j]):
                j += 1
            tokens.append(("IDENT", expr[i:j]))
            i = j
            continue
        raise ParseError("非法字符 %r 位于位置 %d" % (ch, i))
    return tokens


# ---------- 递归下降解析器 ----------
class _Parser:
    def __init__(self, tokens):
        self.tokens = tokens
        self.pos = 0

    def _peek(self):
        if self.pos < len(self.tokens):
            return self.tokens[self.pos]
        return (None, None)

    def _advance(self):
        tok = self._peek()
        self.pos += 1
        return tok

    def parse(self):
        # 空表达式 → 视为常量 True（命中）。
        if not self.tokens:
            return ("const", True)
        node = self._parse_or()
        if self.pos != len(self.tokens):
            raise ParseError("多余的标记 %r" % (self._peek()[1],))
        return node

    def _parse_or(self):
        node = self._parse_and()
        while self._peek()[0] == "|":
            self._advance()
            right = self._parse_and()
            node = ("or", node, right)
        return node

    def _parse_and(self):
        node = self._parse_not()
        while self._peek()[0] == "&":
            self._advance()
            right = self._parse_not()
            node = ("and", node, right)
        return node

    def _parse_not(self):
        if self._peek()[0] == "!":
            self._advance()
            return ("not", self._parse_not())
        return self._parse_atom()

    def _parse_atom(self):
        kind, value = self._peek()
        if kind == "IDENT":
            self._advance()
            return ("ident", value)
        if kind == "(":
            self._advance()
            node = self._parse_or()
            if self._peek()[0] != ")":
                raise ParseError("缺少右括号 ')'")
            self._advance()
            return node
        if kind is None:
            raise ParseError("表达式意外结束")
        raise ParseError("意外的标记 %r" % (value,))


def _eval_node(node, text):
    kind = node[0]
    if kind == "const":
        return node[1]
    if kind == "ident":
        name = node[1]
        if name.upper() in _COMPILED:
            return ruleset_match(name, text)
        # 自定义关键词：大小写不敏感子串匹配。
        return name.lower() in text.lower()
    if kind == "not":
        return not _eval_node(node[1], text)
    if kind == "and":
        return _eval_node(node[1], text) and _eval_node(node[2], text)
    if kind == "or":
        return _eval_node(node[1], text) or _eval_node(node[2], text)
    raise ParseError("未知语法节点 %r" % (kind,))


def validate(expr):
    """语法校验，不抛异常。返回 (ok: bool, err: str)。"""
    if not isinstance(expr, str):
        return False, "表达式必须为字符串"
    try:
        _Parser(_tokenize(expr)).parse()
        return True, ""
    except ParseError as exc:
        return False, str(exc)


def eval_expr(expr, cand_or_text):
    """解析并对候选求值；语法错误抛 ParseError。空表达式返回 True。"""
    if not isinstance(expr, str):
        raise ParseError("表达式必须为字符串")
    ast = _Parser(_tokenize(expr)).parse()
    text = _to_text(cand_or_text)
    return _eval_node(ast, text)

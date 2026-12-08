import pytest

from services import rulesets


# ---------- 内置规则集 ----------
def test_builtin_4k_hits_2160p():
    assert rulesets.ruleset_match("4K", "遮天 2160P WEB-DL") is True
    assert rulesets.ruleset_match("4K", "1080p 中字") is False


def test_builtin_cnsub_hits_chinese_sub():
    assert rulesets.ruleset_match("CNSUB", "凡人修仙传 中字") is True


def test_builtin_h265_hits_x265():
    assert rulesets.ruleset_match("H265", "x265 10bit") is True


def test_ruleset_match_case_insensitive_name():
    assert rulesets.ruleset_match("4k", "2160P") is True
    assert rulesets.ruleset_match("cnsub", "简体") is True


def test_ruleset_match_accepts_dict_candidate():
    cand = {"title": "遮天 4K 2160P", "note": "中字"}
    assert rulesets.ruleset_match("4K", cand) is True
    assert rulesets.ruleset_match("CNSUB", cand) is True


def test_ruleset_match_unknown_rule_false():
    assert rulesets.ruleset_match("NO_SUCH_RULE", "2160P") is False


def test_list_rulesets_sorted_and_contains():
    ls = rulesets.list_rulesets()
    assert ls == sorted(ls)
    assert "4K" in ls
    assert "CNSUB" in ls


# ---------- 布尔表达式：优先级 / 括号 / 取反 ----------
def test_and_expression():
    text = "遮天 2160P 中字"
    assert rulesets.eval_expr("4K & CNSUB", text) is True
    assert rulesets.eval_expr("4K & 720P", text) is False


def test_or_expression():
    text = "2160P 中字"
    assert rulesets.eval_expr("4K | 1080P", text) is True
    assert rulesets.eval_expr("720P | 1080P", text) is False


def test_precedence_and_over_or():
    # 4K=True, CNSUB=False, 1080P=False；正确优先级 → True & (False) 的 |
    # 4K | CNSUB & 1080P == 4K | (CNSUB & 1080P) == True | False == True
    # 若错误地左结合 == (4K|CNSUB)&1080P == True&False == False
    text = "4K 2160P"
    assert rulesets.eval_expr("4K | CNSUB & 1080P", text) is True


def test_not_expression():
    assert rulesets.eval_expr("!720P", "1080p 中字") is True
    assert rulesets.eval_expr("!720P", "720p") is False


def test_parentheses():
    text = "遮天 2160P 中字"
    assert rulesets.eval_expr("(4K|1080P)&CNSUB", text) is True
    assert rulesets.eval_expr("(720P|1080P)&CNSUB", text) is False


# ---------- 自定义关键词 ----------
def test_custom_keyword_hit_and_miss():
    assert rulesets.eval_expr("遮天", "遮天 年番3 更新") is True
    assert rulesets.eval_expr("遮天", "完美世界 更新") is False


def test_custom_keyword_case_insensitive():
    assert rulesets.eval_expr("Remux", "movie REMUX 2160P") is True


# ---------- 空 / 未知 / 非法 ----------
def test_empty_expression_true():
    assert rulesets.eval_expr("", "任意文本") is True
    assert rulesets.eval_expr("   ", "任意文本") is True


def test_unknown_rule_atom_false():
    assert rulesets.eval_expr("NOTARULE", "任意文本") is False


def test_validate_ok():
    ok, err = rulesets.validate("4K & CNSUB")
    assert ok is True
    assert err == ""


@pytest.mark.parametrize("expr", ["4K &", "(", "4K | | 1080P", ")4K"])
def test_invalid_expression_validate_false_and_eval_raises(expr):
    ok, err = rulesets.validate(expr)
    assert ok is False
    assert err != ""
    with pytest.raises(rulesets.ParseError):
        rulesets.eval_expr(expr, "4K 2160P")

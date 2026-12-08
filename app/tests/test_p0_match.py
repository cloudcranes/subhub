from services import match


def test_pass_high_score():
    cand = {"title": "遮天 2160p WEB-DL 中字"}
    sub = {"name": "遮天", "quality": "2160p"}
    r = match.score_candidate(cand, sub, existing_eps=set(), opts={})
    assert r["passed"] is True
    assert r["match"]["pix_ok"] is True
    assert r["score"] > 0.8


def test_1080p_candidate_vs_2160_target():
    cand = {"title": "遮天 1080p 中字"}
    sub = {"name": "遮天", "quality": "2160p"}
    r = match.score_candidate(cand, sub)
    assert r["match"]["pix_ok"] is False
    assert r["passed"] is False


def test_no_cnsub_require_cnsub_fails():
    cand = {"title": "遮天 2160p WEB-DL"}
    sub = {"name": "遮天", "quality": "2160p"}
    r = match.score_candidate(cand, sub, opts={"require_cnsub": True})
    assert r["match"]["csub_ok"] is False
    assert r["passed"] is False


def test_coverage_gain_counted():
    cand = {"title": "遮天 2160p 中字 合集 01-05"}
    sub = {"name": "遮天", "quality": "2160p"}
    r = match.score_candidate(cand, sub, existing_eps={(1, 1), (1, 2)})
    assert r["match"]["coverage_gain"] == 3
    r_full = match.score_candidate(cand, sub, existing_eps={(1, i) for i in range(1, 6)})
    assert r_full["match"]["coverage_gain"] == 0
    assert r["score"] > r_full["score"]


def test_existing_eps_int_set():
    cand = {"title": "遮天 2160p 中字 合集 01-05"}
    sub = {"name": "遮天", "quality": "2160p"}
    r = match.score_candidate(cand, sub, existing_eps={1, 2, 3})
    assert r["match"]["coverage_gain"] == 2

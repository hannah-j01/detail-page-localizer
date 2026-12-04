"""단위 환산 허용(숫자 검수)과 성분·검색어 사전(config/glossary) → 프롬프트. API 는 부르지 않는다."""
from core import pipeline
from core.config_loader import glossary_terms, load_all
from core.numbers import Quantity, converted_from, find_unknown, source_quantities
from core.review import number_review

CFG = load_all()


def test_glossary_terms_are_complete():
    books = CFG["glossary"]
    assert "ingredients" in books and not books["ingredients"]["verified"]
    for term in books["ingredients"]["terms"]:
        assert term["ko"] and term["en"] and term["ja"] and term["zh"], term
        assert set(term.get("search", {})) <= {"en", "ja", "zh"}
    assert [t["ko"] for t in glossary_terms(["어성초 77% 토너에 판테놀 배합"])] == ["어성초", "판테놀"]
    assert glossary_terms(["무향료 토너"]) == []


def test_converted_units_pass_number_review_only_when_rounding_matches():
    known = source_quantities(["용량 200ml", "크림 50g"])
    assert converted_from(Quantity("6.76", "floz"), known) == Quantity("200", "ml")
    assert converted_from(Quantity("6.8", "floz"), known) and converted_from(Quantity("7", "floz"), known)
    assert converted_from(Quantity("6.5", "floz"), known) is None
    assert converted_from(Quantity("6.76", None), known) is None                 # 단위 없는 숫자는 환산하지 않는다
    flagged = [q.label() for q, _ in find_unknown("200 ml (6.76 fl oz), 50 g (1.76 oz), 6.5 fl oz, 500 ml", known)]
    assert flagged == ["500ml", "6.5fl oz"]


def test_us_page_with_fl_oz_is_not_flagged():
    product = pipeline.load_demo_input().model_copy(update={"country": "us", "marketplace": "amazon_us"})
    extraction, _ = pipeline.extract(product, [], "demo")
    strategy, _ = pipeline.recommend(product, extraction, "demo")
    page, _ = pipeline.generate(product, extraction, strategy.strategies, "demo")
    edited = {"S10": "Volume: 200 ml (6.76 fl oz)\nMain ingredient: Heartleaf extract 77%", "S5": "200 ml (6.5 fl oz)"}
    flags = {(f.item_id, f.expression) for f in number_review(page, extraction, product, edited)}
    assert ("S10", "6.76fl oz") not in flags and ("S5", "6.5fl oz") in flags


def test_prompts_carry_only_matching_glossary_terms_and_unit_rules(monkeypatch):
    captured = []
    monkeypatch.setattr(pipeline.llm, "call_structured", lambda system, content, model: captured.append(content) or (None, None))
    base = pipeline.load_demo_input()
    extraction, _ = pipeline.extract(base, pipeline.load_demo_media(), "demo")
    strategy, _ = pipeline.recommend(base, extraction, "demo")
    page, _ = pipeline.generate(base, extraction, strategy.strategies, "demo")
    us = base.model_copy(update={"country": "us", "marketplace": "amazon_us"})
    pipeline.generate(us, extraction, strategy.strategies, "live")
    pipeline.generate(base, extraction, strategy.strategies, "live")
    pipeline.polish(base, extraction, page)
    gen_us, gen_jp, polish_jp = captured
    assert "- 어성초 → Heartleaf (Houttuynia cordata) extract · 현지 검색어: heartleaf toner" in gen_us
    assert "- 어성초 → ドクダミエキス · 현지 검색어: ドクダミ 化粧水" in gen_jp and "ドクダミエキス" in polish_jp
    assert "판테놀 →" in gen_jp and "레티놀" not in gen_jp                        # 입력에 없는 성분은 넣지 않는다
    assert "fl oz" in gen_us and "unit_conversions" in gen_us and "{{" not in gen_us
    assert "unit_conversions" not in gen_jp.split("## 판매 국가")[1].split("## 위험 표현")[0]   # 일본 설정에는 환산 단위가 없다

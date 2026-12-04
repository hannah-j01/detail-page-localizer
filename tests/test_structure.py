"""쇼핑몰별 출력 뼈대(page_structure): 설정 → 생성 프롬프트 → 미리보기 → 형식 검수가 같은 뼈대를 쓴다. API 는 부르지 않는다."""
from typing import get_args

from core import pipeline, refine
from core.config_loader import DEFAULT_SECTIONS, load_all, page_structure, parse_count, section_names
from core.preview import HEADINGS, render_preview, section_order
from core.review import UNVERIFIED_TAG, structure_review
from core.schemas import GeneratedPage, PageItem, Section

CFG = load_all()


def item(i: int, section: str, text: str) -> PageItem:
    return PageItem(id=f"S{i}", section=section, original_ko="", localized=text, back_translation_ko="", reason="",
                    fact_ids=["F1"], strategy_ids=[], is_ai_suggestion=False, variants=[])


def page_of(language: str, *sections: str) -> GeneratedPage:
    return GeneratedPage(language=language, items=[item(i, s, f"{s} 문구 {i}") for i, s in enumerate(sections, 1)],
                         image_guides=[], risk_flags=[], missing_info=[])


def test_every_marketplace_structure_is_well_formed():
    valid = set(get_args(Section))
    for mid, market in CFG["marketplaces"].items():
        structure = page_structure(market)
        names = section_names(market)
        assert names[0] == "상품명" and "검색 키워드" in names, mid
        assert len(names) == len(set(names)), f"{mid}: 섹션 중복"
        for spec in structure["sections"]:
            assert spec["section"] in valid, f"{mid}: {spec}"
            low, high = parse_count(spec.get("count", 1))
            assert low >= 1 and (high is None or high >= low), f"{mid}: {spec}"
        assert structure["source"]
        assert not structure["verified"]            # 아직 공식 확인한 뼈대는 없다


def test_parse_count_forms():
    assert parse_count(5) == (5, 5) and parse_count("3+") == (3, None) and parse_count("3-5") == (3, 5)
    assert parse_count("") == (0, None)


def test_amazon_and_rakuten_differ_from_default_skeleton():
    assert section_names(CFG["marketplaces"]["qoo10_jp"]) == [s["section"] for s in DEFAULT_SECTIONS]
    amazon = section_names(CFG["marketplaces"]["amazon_us"])
    assert "불릿 포인트" in amazon and "A+ 모듈" in amazon and "FAQ" not in amazon and "CTA" not in amazon
    assert "상품 하이라이트" in section_names(CFG["marketplaces"]["amazon_jp"])
    assert section_names(CFG["marketplaces"]["rakuten"])[1] == "캐치카피"


def test_generate_prompt_carries_marketplace_skeleton_and_image_spec(monkeypatch):
    captured = []
    monkeypatch.setattr(pipeline.llm, "call_structured", lambda system, content, model: captured.append(content) or (None, None))
    base = pipeline.load_demo_input()
    extraction, _ = pipeline.extract(base, [], "demo")
    strategy, _ = pipeline.recommend(base, extraction, "demo")
    pipeline.generate(base.model_copy(update={"country": "us", "marketplace": "amazon_us"}), extraction, strategy.strategies, "live")
    pipeline.generate(base, extraction, strategy.strategies, "live")
    amazon, qoo10 = captured
    assert "## 출력 뼈대 (쇼핑몰 Amazon US)" in amazon and "- 불릿 포인트: 5개" in amazon and "흰 배경" in amazon
    assert "미확인" in amazon and "{{" not in amazon
    assert "- FAQ: 3+개" in qoo10 and "불릿 포인트" not in qoo10.split("## 출력 뼈대")[1]


def test_preview_orders_sections_by_marketplace_and_renders_new_blocks():
    amazon = CFG["marketplaces"]["amazon_us"]
    order = section_order(amazon)
    assert order.index("불릿 포인트") < order.index("이미지") < order.index("상세 설명") < order.index("A+ 모듈")
    assert order[-1] == "검색 키워드"
    product = pipeline.load_demo_input().model_copy(update={"country": "us", "marketplace": "amazon_us"})
    page = page_of("en", "상품명", "불릿 포인트", "불릿 포인트", "상세 설명", "A+ 모듈", "검색 키워드")
    page.items[4] = page.items[4].model_copy(update={"localized": "Why heartleaf\nHeartleaf extract soothes."})
    html = render_preview(product, page, {i.id: {"status": "수락", "text": i.localized} for i in page.items}, {}, include_unreviewed=False)
    assert HEADINGS["en"]["불릿 포인트"] in html and "<ul class='bullets'>" in html
    assert '<div class="aplus"><h3>Why heartleaf</h3><p>Heartleaf extract soothes.</p></div>' in html
    assert html.index("bullets") < html.index("aplus") < html.index(HEADINGS["en"]["검색 키워드"])
    rakuten_html = render_preview(product.model_copy(update={"country": "jp", "marketplace": "rakuten"}),
                                  page_of("ja", "상품명", "캐치카피"), {"S1": {"status": "수락", "text": "x"}, "S2": {"status": "수락", "text": "y"}}, {},
                                  include_unreviewed=False)
    assert '<p class="catch">y</p>' in rakuten_html


def test_structure_review_flags_count_mismatch_and_foreign_sections():
    amazon = CFG["marketplaces"]["amazon_us"]
    page = page_of("en", "상품명", "불릿 포인트", "불릿 포인트", "상세 설명", "A+ 모듈", "A+ 모듈", "A+ 모듈", "제품 사양", "사용법", "검색 키워드", "FAQ")
    flags = structure_review(page, amazon)
    by_expr = {f.expression: f for f in flags}
    assert "불릿 포인트 2개 / 뼈대 5개" in by_expr and by_expr["불릿 포인트 2개 / 뼈대 5개"].item_id == "S2"
    assert "FAQ: 이 쇼핑몰 뼈대에 없는 섹션" in by_expr and by_expr["FAQ: 이 쇼핑몰 뼈대에 없는 섹션"].item_id == "S11"
    assert all(f.severity == "낮음" and f.risk.startswith(UNVERIFIED_TAG) and not refine.fixable(f) for f in flags)
    assert structure_review(page_of("en", "상품명", *["불릿 포인트"] * 5, "상세 설명", *["A+ 모듈"] * 3, "제품 사양", "사용법", "검색 키워드"), amazon) == []


def test_missing_section_is_anchored_to_title_and_verified_skeleton_is_high():
    market = {"name": "테스트몰", "page_structure": {"verified": True, "source": "공식", "sections": [
        {"section": "상품명", "count": 1}, {"section": "FAQ", "count": "2+"}]}}
    flags = structure_review(page_of("ja", "상품명"), market)
    assert len(flags) == 1 and flags[0].item_id == "S1" and flags[0].severity == "높음" and refine.fixable(flags[0])


def test_demo_page_matches_qoo10_skeleton():
    product = pipeline.load_demo_input()
    extraction, _ = pipeline.extract(product, pipeline.load_demo_media(), "demo")
    strategy, _ = pipeline.recommend(product, extraction, "demo")
    page, _ = pipeline.generate(product, extraction, strategy.strategies, "demo")
    assert structure_review(page, CFG["marketplaces"]["qoo10_jp"]) == []     # 이미지가 있으면 '이미지 문구' 섹션은 요구하지 않는다

"""쇼핑몰 업로드 사전 점검(core/preflight.py)과 ① 입력칸 자동 채우기. API 는 부르지 않는다."""
import io

from PIL import Image

from core import pipeline, preflight, refine
from core.config_loader import load_all
from core.preflight import INPUT_TAG, UNVERIFIED_TAG, main_image_report, placeholder_checks, preflight_review, required_info_checks, rule_checks
from core.review import full_review
from core.schemas import GeneratedPage, ImageGuide, PageItem, Prefill, TextReplacement

CFG = load_all()
AMAZON, SKINCARE = CFG["marketplaces"]["amazon_us"], CFG["categories"]["skincare"]


def item(i, section, text):
    return PageItem(id=f"S{i}", section=section, original_ko="", localized=text, back_translation_ko="", reason="",
                    fact_ids=["F1"], strategy_ids=[], is_ai_suggestion=False, variants=[])


def page_of(language, *pairs, guides=()):
    return GeneratedPage(language=language, items=[item(i, s, t) for i, (s, t) in enumerate(pairs, 1)],
                         image_guides=list(guides), risk_flags=[], missing_info=[])


def test_amazon_title_promo_all_caps_and_html_are_flagged_as_unverified_warnings():
    page = page_of("en", ("상품명", "GYEOLDAM HEARTLEAF CALMING TONER 200ML - FREE SHIPPING!!"),
                   ("불릿 포인트", "<b>Soothes</b> sensitive skin"), ("상세 설명", "Gentle daily toner."))
    flags = rule_checks(page, AMAZON)
    by_item = {}
    for f in flags:
        by_item.setdefault(f.item_id, []).append(f.expression)
    assert "FREE SHIPPING" in by_item["S1"] and "!!" in by_item["S1"]
    assert any(e.startswith("GYEOLDAM HEARTLEAF") for e in by_item["S1"])          # 전부 대문자
    assert by_item["S2"] == ["<b>", "</b>"]
    assert "S3" not in by_item
    assert all(f.source == "형식" and f.severity == "낮음" and f.risk.startswith(UNVERIFIED_TAG) and not refine.fixable(f) for f in flags)
    assert rule_checks(page_of("en", ("상품명", "GYEOLDAM Heartleaf 77% Calming Toner 200 ml")), AMAZON) == []


def test_all_caps_spares_brand_names_and_short_titles():
    assert not preflight.is_all_caps("GYEOLDAM Heartleaf Toner for SENSITIVE skin")
    assert preflight.is_all_caps("HEARTLEAF CALMING TONER FOR SENSITIVE SKIN")
    assert not preflight.is_all_caps("BHA AHA")


def test_required_info_per_country_is_flagged_as_input_needed():
    jp = page_of("ja", ("상품명", "x"), ("제품 사양", "内容量：200ml\n全成分：水、ドクダミエキス"))
    flags = required_info_checks(jp, SKINCARE, "jp")
    assert [f.expression for f in flags] == ["製造販売元·輸入元 표기 없음"]
    assert flags[0].item_id == "S2" and INPUT_TAG in flags[0].risk and not refine.fixable(flags[0])
    assert "소재·성분·규격·사용법" in flags[0].suggestion
    ok = page_of("ja", ("상품명", "x"), ("제품 사양", "全成分：水\n輸入元：株式会社〇〇"))
    assert required_info_checks(ok, SKINCARE, "jp") == []
    assert required_info_checks(jp, SKINCARE, "us")[0].expression == "전성분(Ingredients) 표기 없음"
    assert required_info_checks(page_of("ja", ("상품명", "x")), SKINCARE, "jp")[0].item_id == "S1"   # 섹션이 없으면 상품명에 붙인다


def test_placeholders_in_text_and_image_guides_are_flagged():
    guide = ImageGuide(image_id="NEW1", action="새로 추가", recommended_order=1, edit_instructions=[], keep_unchanged=[], reason="",
                       fact_ids=[], text_replacements=[TextReplacement(original_ko="", localized="輸入元：［要追記］", back_translation_ko="")])
    page = page_of("ja", ("상품명", "x"), ("제품 사양", "全成分：［要追記］\n輸入元: [확인 필요]"), guides=[guide])
    flags = placeholder_checks(page)
    assert [(f.item_id, f.expression) for f in flags] == [("S2", "［要追記］"), ("S2", "[확인 필요]"), ("NEW1", "［要追記］")]
    assert all(f.severity == "중간" and INPUT_TAG in f.risk and not refine.fixable(f) for f in flags)


def test_full_review_includes_preflight_for_demo_product():
    product = pipeline.load_demo_input()
    extraction, _ = pipeline.extract(product, pipeline.load_demo_media(), "demo")
    strategy, _ = pipeline.recommend(product, extraction, "demo")
    page, _ = pipeline.generate(product, extraction, strategy.strategies, "demo")
    flags = [f for f in full_review(page, extraction, [], product) if INPUT_TAG in f.risk]
    assert {(f.item_id, f.expression) for f in flags} >= {("S10", "［要追記］"), ("I4", "［要追記］")}
    auto_items, auto_guides = refine.auto_decisions(page, flags)
    assert "S10" not in auto_items and "I4" not in auto_guides


def jpeg(color, size=(200, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def test_main_image_white_background_report():
    assert preflight.is_white_background(jpeg((255, 255, 255))) and not preflight.is_white_background(jpeg((226, 239, 228)))
    assert main_image_report(AMAZON, "I1", jpeg("white")) is None
    report = main_image_report(AMAZON, "I1", jpeg((226, 239, 228)))
    assert report and "I1" in report and "미확인" in report and "흰 배경" in report
    assert main_image_report(CFG["marketplaces"]["qoo10_jp"], "I1", jpeg("green")) is None   # 규격을 모르는 쇼핑몰은 경고하지 않는다
    assert main_image_report(AMAZON, None, None) is None


def test_prefill_sends_images_and_demo_returns_sample(monkeypatch):
    media = pipeline.load_demo_media()
    captured = []
    monkeypatch.setattr(pipeline.llm, "call_structured", lambda system, content, model: captured.append((content, model)) or (None, None))
    pipeline.prefill(media, "페이지 텍스트 예시", "skincare", "live")
    content, model = captured[0]
    assert model is Prefill and sum(b["type"] == "image" for b in content) == len(media)
    assert "페이지 텍스트 예시" in content[-1]["text"] and "{{" not in content[-1]["text"]
    sample, usage = pipeline.prefill([], "", "skincare", "demo")
    assert usage is None and sample.name == pipeline.load_demo_input().name and sample.notes


def test_placeholders_with_explanations_and_other_brackets_are_flagged():
    page = page_of(
        "en",
        ("제품 사양", "Volume: 200 ml\nIngredients: [To be added — full INCI list from manufacturer]"),
        ("제품 사양", "全成分：【要確認・掲載前に記入】\n製造販売元：［未記入］"),
        ("상품명", "【送料無料】GYEOLDAM Toner [200 ml]"),              # 일본 상품명의 흔한 괄호는 빈칸이 아니다
        ("상세 설명", "Add the toner to a cotton pad. Insert nothing else."),
    )
    flagged = [(f.item_id, f.expression) for f in placeholder_checks(page)]
    assert [i for i, _ in flagged] == ["S1", "S2", "S2"]
    assert all(INPUT_TAG in f.risk for f in placeholder_checks(page))


def test_placeholder_variants_from_live_run_are_detected():
    """실제 호출(2026-12-07, Qoo10)에서 AI 가 쓴 빈칸 표기."""
    from core.preflight import PLACEHOLDER
    assert PLACEHOLDER.search("全成分:【要追加:全成分表示】")
    assert PLACEHOLDER.search("輸入元(製造販売元):【要追加:名称・所在地】")
    assert not PLACEHOLDER.search("【拭き取りケア】洗顔後、コットンに含ませます。")

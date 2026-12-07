"""디자인 상세페이지 자동 조립(core/design.py). API 는 부르지 않는다."""
import io

from PIL import Image

from core import design, pipeline
from core.schemas import GeneratedPage


def demo_items():
    page = pipeline.load_demo("generate", GeneratedPage)
    return page, [(i.section, i.localized) for i in page.items]


def photo(color=(200, 60, 60), size=(600, 800)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="JPEG")
    return buffer.getvalue()


def test_split_title_handles_dash_bar_and_first_line():
    assert design.split_title("Lightweight feel — A watery toner") == ("Lightweight feel", "A watery toner")
    assert design.split_title("弱酸性pH5.5｜香料は使用していません。") == ("弱酸性pH5.5", "香料は使用していません。")
    assert design.split_title("Two Ways to Use\nCotton pad: soak it.") == ("Two Ways to Use", "Cotton pad: soak it.")
    assert design.split_title("Fragrance-free toner") == ("", "Fragrance-free toner")


def test_build_content_sorts_sections_and_drops_hidden_and_blank_lines():
    c = design.build_content([
        ("상품명", "GYEOLDAM Toner 200 ml"),
        ("불릿 포인트", "Light feel — Absorbs fast"),
        ("A+ 모듈", "Good to Know\nQ. Scent? / A. None.\nQ. Size? / A. 200 ml."),
        ("A+ 모듈", "Key Ingredients\nHeartleaf extract."),
        ("사용법", "1. Soak a cotton pad.\n2. Swipe gently.\nDiscontinue use if irritation occurs."),
        ("제품 사양", "Volume: 200 ml\nIngredients: [To be added — full INCI list]"),
        ("검색 키워드", "korean toner"),
        ("CTA", ""),
    ])
    assert c.points == [("Light feel", "Absorbs fast")]
    assert c.faqs == [("Scent?", "None."), ("Size?", "200 ml.")]          # 질문·답 모듈은 FAQ 카드로
    assert c.story == [("Key Ingredients", "Heartleaf extract.")]
    assert c.steps == ["Soak a cotton pad.", "Swipe gently."] and c.notes == ["Discontinue use if irritation occurs."]
    assert c.specs == [("Volume", "200 ml")] and len(c.omitted) == 1     # 빈칸 줄은 디자인에 내보내지 않는다
    assert c.cta == ""


def test_headline_prefers_short_copy_over_keyword_title():
    c = design.build_content([("상품명", "GYEOLDAM ドクダミ77 トナー 200ml 化粧水 ドクダミエキス77% パンテノール 弱酸性 無香料 韓国コスメ"),
                              ("핵심 소구점", "無香料・無着色｜香料・着色料は使用していません。")])
    assert design.headline(c)[0] == "無香料・無着色"
    assert design.headline(design.build_content([("상품명", "Toner")])) == ("Toner", "")


def test_render_demo_page_makes_full_image_and_ordered_parts():
    page, items = demo_items()
    result = design.render(items, page.language, 860, [photo()])
    names = [n for n, _ in result.parts]
    assert names[0] == "01_hero.jpg" and names[-1].endswith("closing.jpg") and len(names) >= 5
    full = Image.open(io.BytesIO(result.full))
    assert full.size == (860, result.height)
    assert sum(Image.open(io.BytesIO(d)).height for _, d in result.parts) == result.height
    r, g, b = result.accent
    assert r > g and r > b                                               # 강조색을 제품 사진(빨강)에서 뽑는다


def test_width_accent_and_empty_input():
    page, items = demo_items()
    narrow = design.render(items, page.language, 750, None, (10, 20, 200))
    assert narrow.width == 750 and narrow.accent == (10, 20, 200)
    assert design.accent_from(Image.new("RGB", (50, 50), "white")) == design.DEFAULT_ACCENT   # 무채색 사진이면 기본색
    assert design.render([], "ja") is None
    assert design.render([("검색 키워드", "toner")], "en") is None

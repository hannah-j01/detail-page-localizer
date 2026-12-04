"""'새로 추가' 이미지 지시서를 카드 템플릿으로 그리는 기능(core/cards.py). API 는 부르지 않는다."""
import io

import numpy as np
import pytest
from PIL import Image

from core import cards, pipeline
from core.preview import final_images, render_preview
from core.schemas import ImageGuide, TextReplacement


def demo():
    product = pipeline.load_demo_input()
    extraction, _ = pipeline.extract(product, [], "demo")
    strategy, _ = pipeline.recommend(product, extraction, "demo")
    page, _ = pipeline.generate(product, extraction, strategy.strategies, "demo")
    return product, page


def guide(*texts: str, image_id="NEW9", action="새로 추가") -> ImageGuide:
    return ImageGuide(image_id=image_id, action=action, recommended_order=9, edit_instructions=[], keep_unchanged=[],
                      reason="", fact_ids=[], text_replacements=[TextReplacement(original_ko="", localized=t, back_translation_ko="") for t in texts])


def ink_rows(jpeg: bytes) -> int:
    arr = np.asarray(Image.open(io.BytesIO(jpeg)).convert("L"))
    return int((arr < 200).any(axis=1).sum())


def test_demo_new_image_is_rendered_as_faq_card():
    _, page = demo()
    rendered = cards.render_new_images(page)
    assert set(rendered) == {"NEW1"}
    img = Image.open(io.BytesIO(rendered["NEW1"]))
    assert img.width == cards.WIDTH and img.height >= 300
    assert ink_rows(rendered["NEW1"]) > 100                       # 글자가 실제로 그려졌다


def test_blocks_are_classified_by_shape():
    kinds = [k for k, _ in cards._blocks(["Specifications", "Volume: 200 ml\npH: 5.5\nMade in: Korea",
                                           "Q. Fragrance? A. None added.", "Use morning and night after cleansing."])]
    assert kinds == ["title", "table", "qa", "para"]
    assert cards._blocks(["항목: 값"]) == [("para", "항목: 값")]          # 행이 하나면 표가 아니라 문단


def test_long_text_wraps_and_card_grows():
    short = cards.render_card(guide("FAQ", "Q. 香りは？ A. ありません。"), "ja")
    long = cards.render_card(guide("FAQ", "Q. 敏感肌でも使えますか？ A. " + "無香料・無着色、弱酸性の処方です。" * 6), "ja")
    assert Image.open(io.BytesIO(long)).height > Image.open(io.BytesIO(short)).height


def test_guides_without_text_or_not_new_are_skipped():
    _, page = demo()
    page = page.model_copy(update={"image_guides": [guide("", image_id="NEW2"), guide("x", image_id="I1", action="문구만 교체")]})
    assert cards.render_new_images(page) == {}
    with pytest.raises(ValueError):
        cards.render_card(guide("", image_id="NEW2"), "ja")


def test_generated_card_goes_into_preview_and_zip_images():
    product, page = demo()
    rendered = cards.render_new_images(page)
    gd = {g.image_id: "수락" for g in page.image_guides}
    html = render_preview(product, page, {i.id: {"status": "수락", "text": i.localized} for i in page.items}, gd, rendered,
                          include_unreviewed=False, generated=set(rendered))
    block = html[html.index('alt="NEW1"'):]
    assert "자동 생성 카드" in block and '<table class="rep">' not in block[:block.index("</figure>")]
    files = final_images(page, gd, rendered)
    assert [name for name, _ in files] == ["01_NEW1.jpg"]       # 카드가 있으면 ZIP 에 들어간다

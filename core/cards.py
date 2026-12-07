"""'새로 추가' 이미지 지시서(NEW1 …)를 카드 템플릿으로 바로 그린다(Pillow, API 비용 0원).

지시서의 '바꿀 문구' 표(localized)를 위에서 아래로 놓는다. 문구 모양에 따라 블록을 고른다.
- 첫 문구가 짧으면(한 줄) 카드 제목으로 크게 그린다.
- 'Q. … A. …' 는 질문·답 카드(질문 굵게, 답 보통 굵기)로 그린다.
- '항목：값' 줄이 여러 개면 표(왼쪽 항목 굵게)로 그린다.
- 나머지는 문단으로 그린다.
글꼴은 자동 교체와 같은 config/fonts.yaml 을 쓴다. 디자이너가 다듬을 수 있는 '초안 이미지'이며, 제품 사진은 넣지 않는다
(지시서의 keep_unchanged 가 재합성을 금지하는 경우가 많다).
"""
import io
import re
from dataclasses import dataclass

from PIL import Image, ImageDraw

from core import fonts
from core.overlay import font_language
from core.schemas import GeneratedPage, ImageGuide

WIDTH = 860                 # 한국 상세페이지의 흔한 폭. 쇼핑몰 규격에 맞춰 바꿀 수 있다
MARGIN = 64
BG = (255, 255, 255)
CARD_BG = (246, 248, 246)
INK = (38, 44, 48)
SUB = (90, 98, 104)
ACCENT = (46, 125, 70)
TITLE_SIZE, BODY_SIZE, SMALL_SIZE = 46, 30, 24
LINE_GAP = 1.45
NEW_ACTION = "새로 추가"

QA = re.compile(r"^\s*(?:Q|質問|问|問)\s*[.．:：]\s*(.+?)\s*(?:A|回答|答)\s*[.．:：]\s*(.+)$", re.S)
NO_LINE_START = "、。，．,.！？!?）)」』】］:：・ー"     # 일본어·중국어 줄 첫머리에 오면 안 되는 글자(앞줄 끝에 붙인다)
KV = re.compile(r"^(.{1,24}?)\s*[:：]\s*(.+)$")


@dataclass
class _Ctx:
    language: str
    draw: ImageDraw.ImageDraw
    y: int


def _font(language: str, text: str, size: int, bold: bool = False):
    return fonts.load_font(font_language(language, text), size, bold)


def _wrap(font, text: str, max_w: int) -> list[str]:
    """폭에 맞게 줄을 나눈다. 띄어쓰기가 있으면 단어 단위, 없으면(일본어·중국어) 글자 단위."""
    lines = []
    for paragraph in text.splitlines() or [""]:
        units = paragraph.split(" ") if " " in paragraph.strip() else list(paragraph)
        joiner = " " if " " in paragraph.strip() else ""
        line = ""
        for unit in units:
            trial = unit if not line else line + joiner + unit
            if font.getlength(trial) <= max_w or not line or (not joiner and unit in NO_LINE_START):
                line = trial
            else:
                lines.append(line)
                line = unit
        lines.append(line)
    return lines


def _text_block(ctx: _Ctx, text: str, size: int, bold: bool, fill, x: int, max_w: int) -> int:
    """글을 그리고 그 높이를 돌려준다(ctx.y 도 전진)."""
    font = _font(ctx.language, text, size, bold)
    line_h = round(size * LINE_GAP)
    start = ctx.y
    for line in _wrap(font, text, max_w):
        ctx.draw.text((x, ctx.y), line, font=font, fill=fill)
        ctx.y += line_h
    return ctx.y - start


def _measure_block(language: str, text: str, size: int, bold: bool, max_w: int) -> int:
    font = _font(language, text, size, bold)
    return len(_wrap(font, text, max_w)) * round(size * LINE_GAP)


def _blocks(texts: list[str]) -> list[tuple[str, object]]:
    """문구 목록을 (종류, 내용) 블록으로 분류한다."""
    blocks: list[tuple[str, object]] = []
    kv_rows: list[tuple[str, str]] = []

    def flush():
        nonlocal kv_rows
        if len(kv_rows) >= 2:
            blocks.append(("table", kv_rows))
        else:
            blocks.extend(("para", f"{k}: {v}") for k, v in kv_rows)
        kv_rows = []

    for i, text in enumerate(texts):
        text = text.strip()
        if not text:
            continue
        qa = QA.match(text)
        if qa:
            flush()
            blocks.append(("qa", (qa.group(1).strip(), qa.group(2).strip())))
            continue
        lines = [l for l in text.splitlines() if l.strip()]
        if lines and all(KV.match(l.strip().lstrip("-•・ ")) for l in lines):
            kv_rows += [KV.match(l.strip().lstrip("-•・ ")).groups() for l in lines]
            continue
        flush()
        if i == 0 and len(text) <= 28 and "\n" not in text:
            blocks.append(("title", text))
        else:
            blocks.append(("para", text))
    flush()
    return blocks


def _height(language: str, blocks) -> int:
    inner = WIDTH - 2 * MARGIN
    h = MARGIN
    for kind, body in blocks:
        if kind == "title":
            h += _measure_block(language, body, TITLE_SIZE, True, inner) + 36
        elif kind == "qa":
            q, a = body
            h += 28 + _measure_block(language, q, BODY_SIZE, True, inner - 56) + 12
            h += _measure_block(language, a, BODY_SIZE - 2, False, inner - 56) + 28 + 24
        elif kind == "table":
            for k, v in body:
                h += max(_measure_block(language, k, SMALL_SIZE + 2, True, int(inner * 0.34) - 16),
                         _measure_block(language, v, SMALL_SIZE + 2, False, int(inner * 0.66) - 16)) + 26
            h += 24
        else:
            h += _measure_block(language, body, BODY_SIZE, False, inner) + 24
    return h + MARGIN - 24


def render_card(guide: ImageGuide, language: str) -> bytes:
    """지시서 하나를 카드 이미지(JPEG)로 그린다. 그릴 문구가 없으면 ValueError."""
    texts = [r.localized for r in guide.text_replacements if r.localized.strip()]
    if not texts:
        raise ValueError(f"{guide.image_id}: 그릴 문구가 없습니다")
    blocks = _blocks(texts)
    img = Image.new("RGB", (WIDTH, max(300, _height(language, blocks))), BG)
    ctx = _Ctx(language, ImageDraw.Draw(img), MARGIN)
    inner = WIDTH - 2 * MARGIN
    for kind, body in blocks:
        if kind == "title":
            font = _font(language, body, TITLE_SIZE, True)
            for line in _wrap(font, body, inner):
                w = font.getlength(line)
                ctx.draw.text(((WIDTH - w) / 2, ctx.y), line, font=font, fill=INK)
                ctx.y += round(TITLE_SIZE * LINE_GAP)
            ctx.draw.line((WIDTH / 2 - 36, ctx.y + 8, WIDTH / 2 + 36, ctx.y + 8), fill=ACCENT, width=4)
            ctx.y += 36
        elif kind == "qa":
            q, a = body
            top = ctx.y
            qh = _measure_block(language, q, BODY_SIZE, True, inner - 56)
            ah = _measure_block(language, a, BODY_SIZE - 2, False, inner - 56)
            ctx.draw.rounded_rectangle((MARGIN, top, WIDTH - MARGIN, top + 28 + qh + 12 + ah + 28), radius=18, fill=CARD_BG)
            ctx.y = top + 28
            qf = _font(language, "Q", BODY_SIZE, True)
            ctx.draw.text((MARGIN + 24, ctx.y), "Q", font=qf, fill=ACCENT)
            _text_block(ctx, q, BODY_SIZE, True, INK, MARGIN + 24 + 32, inner - 56)
            ctx.y += 12
            af = _font(language, "A", BODY_SIZE - 2, True)
            ctx.draw.text((MARGIN + 24, ctx.y), "A", font=af, fill=SUB)
            _text_block(ctx, a, BODY_SIZE - 2, False, SUB, MARGIN + 24 + 32, inner - 56)
            ctx.y += 28 + 24
        elif kind == "table":
            col = MARGIN + int(inner * 0.34)
            for k, v in body:
                top = ctx.y
                kh = _measure_block(language, k, SMALL_SIZE + 2, True, int(inner * 0.34) - 16)
                vh = _measure_block(language, v, SMALL_SIZE + 2, False, int(inner * 0.66) - 16)
                row_h = max(kh, vh) + 26
                ctx.draw.rectangle((MARGIN, top, col - 8, top + row_h - 2), fill=CARD_BG)
                ctx.y = top + 13
                _text_block(ctx, k, SMALL_SIZE + 2, True, INK, MARGIN + 12, int(inner * 0.34) - 16)
                ctx.y = top + 13
                _text_block(ctx, v, SMALL_SIZE + 2, False, INK, col + 8, int(inner * 0.66) - 16)
                ctx.y = top + row_h
                ctx.draw.line((MARGIN, ctx.y - 1, WIDTH - MARGIN, ctx.y - 1), fill=(222, 226, 222), width=1)
            ctx.y += 24
        else:
            _text_block(ctx, body, BODY_SIZE, False, INK, MARGIN, inner)
            ctx.y += 24
    buffer = io.BytesIO()
    img.save(buffer, format="JPEG", quality=90)
    return buffer.getvalue()


def new_guides(page: GeneratedPage) -> list[ImageGuide]:
    return [g for g in page.image_guides if g.action == NEW_ACTION and any(r.localized.strip() for r in g.text_replacements)]


def render_new_images(page: GeneratedPage) -> dict[str, bytes]:
    """'새로 추가' 지시서를 모두 카드로 그린다. {이미지 ID: JPEG}. 글꼴이 없으면 fonts.FontError."""
    return {g.image_id: render_card(g, page.language) for g in new_guides(page)}

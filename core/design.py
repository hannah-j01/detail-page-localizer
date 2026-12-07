"""현지어 문구를 '디자인된 상세페이지 이미지'로 자동 조립한다(Pillow, API 비용 0원).

검수를 마친 문구(상품명·캐치카피·소구점·상세 설명·A+ 모듈·사용법·사양·FAQ·CTA)를 섹션별 디자인 블록으로 그려
세로로 이어 붙인 통이미지 한 장과 섹션별 이미지를 만든다. 쇼핑몰마다 폭이 달라 폭을 고를 수 있다.

- 첫 화면(히어로): 짧은 대표 문구 + 상품명 + 제품 사진(올렸을 때)
- 소구점: 번호 카드. '제목 — 설명', '제목｜설명' 은 제목과 설명으로 나눈다
- 이야기(상품 요약·상세 설명·A+ 모듈): 제목 + 본문 블록, 제품 사진이 더 있으면 사이에 넣는다
- 사용법: 단계 카드 / 사양: 표 / FAQ: 질문·답 카드 / 마무리: 강조색 띠

강조색은 제품 사진에서 뽑거나(가장 선명한 색) 직접 고른다. 제품 사진·배경은 새로 만들지 않는다(연출 사진 생성은 별도 이미지 생성 API 가 필요).
검색 키워드처럼 구매자에게 보이지 않는 칸은 넣지 않는다.
"""
import colorsys
import io
import re
from dataclasses import dataclass, field, replace

import numpy as np
from PIL import Image, ImageDraw

from core.cards import KV, _font, _wrap
from core.preflight import PLACEHOLDER

BASE_WIDTH = 860
WIDTHS = (750, 780, 860, 970, 1000)       # 쇼핑몰 상세 영역에서 흔히 쓰는 폭. 실제 규격은 쇼핑몰 안내에서 확인한다
DEFAULT_ACCENT = (46, 125, 70)
INK = (30, 36, 40)
SUB = (92, 100, 106)
WHITE = (255, 255, 255)
LINE = (226, 230, 228)
LINE_GAP = 1.42
JPEG_QUALITY = 90
MAX_JPEG_HEIGHT = 65000                   # JPEG 한 장의 세로 한도(65,535px)

SKIP_SECTIONS = ("검색 키워드", "이미지 문구")
POINT_SECTIONS = ("핵심 소구점", "불릿 포인트", "상품 하이라이트")
STORY_SECTIONS = ("상품 요약", "상세 설명", "A+ 모듈")
LABELS = {
    "ja": {"points": "POINT", "story": "商品について", "howto": "ご使用方法", "spec": "商品仕様", "faq": "よくあるご質問", "step": "STEP"},
    "zh": {"points": "POINT", "story": "产品介绍", "howto": "使用方法", "spec": "产品规格", "faq": "常见问题", "step": "STEP"},
    "en": {"points": "WHY YOU'LL LIKE IT", "story": "ABOUT THE PRODUCT", "howto": "HOW TO USE", "spec": "SPECIFICATIONS", "faq": "FAQ", "step": "STEP"},
    "ko": {"points": "POINT", "story": "제품 소개", "howto": "사용 방법", "spec": "제품 정보", "faq": "자주 묻는 질문", "step": "STEP"},
}
SPLIT = re.compile(r"\s+[—–]\s+|\s*[｜|]\s*|\s+-\s+")
STEP_PREFIX = re.compile(r"^\s*(?:STEP\s*\d+|ステップ\s*\d+|步骤\s*\d+|\d+|[①-⑳])\s*[.．:：)）、]?\s*", re.I)
QA_PAIR = re.compile(r"(?:Q|質問|问|問)\s*[.．:：]\s*(.+?)\s*(?:/|\n)?\s*(?:A|回答|答)\s*[.．:：]\s*(.+?)(?=\n\s*(?:Q|質問|问|問)\s*[.．:：]|\Z)", re.S)


# ── 쇼핑몰별 디자인 문법 ─────────────────────────────────────
SECTION_NAMES = ("hero", "points", "story", "howto", "spec", "faq", "closing")


@dataclass
class Layout:
    """쇼핑몰마다 다른 디자인 문법(config/marketplaces/*.yaml 의 design). 설정이 없으면 세로 통이미지 기본값."""
    format: str = "long"                    # long: 세로 통이미지 한 장 / square: 1:1 카드 여러 장(갤러리용)
    width: int = BASE_WIDTH
    sections: tuple[str, ...] = SECTION_NAMES
    spacing: float = 1.0                    # 여백 배율. 1 보다 작으면 촘촘하게
    per_card: int = 2                       # square 에서 카드 한 장에 넣는 소구점·질문 수
    note: str = ""
    verified: bool = False
    source: str = ""


def layout_for(marketplace: dict | None) -> Layout:
    cfg = (marketplace or {}).get("design") or {}
    sections = tuple(s for s in cfg.get("sections", SECTION_NAMES) if s in SECTION_NAMES) or SECTION_NAMES
    return Layout(
        format="square" if cfg.get("format") == "square" else "long",
        width=int(cfg.get("width", BASE_WIDTH)), sections=sections,
        spacing=float(cfg.get("spacing", 1.0)), per_card=max(1, int(cfg.get("per_card", 2))),
        note=cfg.get("note", ""), verified=bool(cfg.get("verified")), source=cfg.get("source", ""),
    )


# ── 내용 정리 ────────────────────────────────────────────────
@dataclass
class Content:
    name: str = ""
    catch: str = ""
    points: list[tuple[str, str]] = field(default_factory=list)      # (제목, 설명)
    story: list[tuple[str, str]] = field(default_factory=list)       # (제목 또는 "", 본문)
    steps: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)                    # 사용법의 주의 문장(번호 없는 줄)
    specs: list[tuple[str, str]] = field(default_factory=list)
    faqs: list[tuple[str, str]] = field(default_factory=list)
    cta: str = ""
    omitted: list[str] = field(default_factory=list)                  # 빈칸 표시가 남아 디자인에서 뺀 줄


def split_title(text: str) -> tuple[str, str]:
    """'제목 — 설명', '제목｜설명', 첫 줄이 짧은 여러 줄 문구를 (제목, 설명)으로 나눈다. 나눌 수 없으면 ("", 전체)."""
    text = text.strip()
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if len(lines) >= 2 and len(lines[0]) <= 60:
        return lines[0], "\n".join(lines[1:])
    parts = SPLIT.split(text, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip() and len(parts[0]) <= 60:
        return parts[0].strip(), parts[1].strip()
    return "", text


def build_content(items: list[tuple[str, str]]) -> Content:
    """(섹션, 최종 문구) 목록을 디자인 블록 재료로 정리한다. 빈 문구와 구매자에게 안 보이는 칸은 뺀다."""
    c = Content()
    for section, text in items:
        text = (text or "").strip()
        if not text or section in SKIP_SECTIONS:
            continue
        if section == "상품명":
            c.name = c.name or text
        elif section == "캐치카피":
            c.catch = c.catch or text
        elif section in POINT_SECTIONS:
            c.points.append(split_title(text))
        elif section in STORY_SECTIONS:
            if section == "A+ 모듈":
                title, body = split_title(text)
                pairs = [(q.strip(" /\n"), a.strip()) for q, a in QA_PAIR.findall(body)]
                if len(pairs) >= 2:               # 질문·답으로 된 모듈은 FAQ 카드로 그린다
                    c.faqs += pairs
                else:
                    c.story.append((title, body))
            else:
                c.story += [("", p.strip()) for p in re.split(r"\n\s*\n", text) if p.strip()]
        elif section == "사용법":
            for line in (l.strip() for l in text.splitlines() if l.strip()):
                stripped = STEP_PREFIX.sub("", line, count=1)
                (c.steps if stripped != line else c.notes).append(stripped)
            if not c.steps:                       # 번호가 없는 사용법은 줄마다 한 단계로 본다
                c.steps, c.notes = c.notes, []
        elif section == "제품 사양":
            for line in (l.strip().lstrip("-•・ ") for l in text.splitlines() if l.strip()):
                if PLACEHOLDER.search(line):      # 채우지 않은 칸을 디자인에 그대로 내보내지 않는다
                    c.omitted.append(line)
                    continue
                m = KV.match(line)
                c.specs.append(m.groups() if m else ("", line))
        elif section == "FAQ":
            pairs = [(q.strip(" /\n"), a.strip()) for q, a in QA_PAIR.findall(text)]
            c.faqs += pairs or [split_title(text)]
        elif section == "CTA":
            c.cta = c.cta or text
    return c


def headline(c: Content) -> tuple[str, str]:
    """(히어로 큰 문구, 보조 문구). 큰 문구는 짧아야 하므로 캐치카피 → 첫 소구점 제목 → 상품명 순으로 고른다."""
    def short(s: str) -> bool:
        return 0 < len(s) <= (34 if re.search(r"[぀-鿿가-힣]", s) else 64)

    candidates = [c.catch] + [t for t, _ in c.points[:1]]
    big = next((s for s in candidates if short(s)), "")
    if not big:
        return c.name, c.catch if c.catch != c.name else ""
    return big, c.name


# ── 색 ──────────────────────────────────────────────────────
def accent_from(photo: Image.Image | None) -> tuple[int, int, int]:
    """제품 사진에서 가장 많이 쓰인 선명한 색을 강조색으로 뽑는다. 무채색 사진이면 기본 녹색."""
    if photo is None:
        return DEFAULT_ACCENT
    arr = np.asarray(photo.convert("RGB").resize((64, 64))).reshape(-1, 3) / 255.0
    best: dict[int, list] = {}
    for r, g, b in arr:
        h, s, v = colorsys.rgb_to_hsv(r, g, b)
        if s < 0.25 or v < 0.2 or v > 0.97:
            continue
        best.setdefault(int(h * 18), []).append((h, s, v))
    if not best:
        return DEFAULT_ACCENT
    bucket = max(best.values(), key=len)
    if len(bucket) < len(arr) * 0.01:
        return DEFAULT_ACCENT
    h = float(np.median([x[0] for x in bucket]))
    s = min(0.75, max(0.45, float(np.median([x[1] for x in bucket]))))
    r, g, b = colorsys.hsv_to_rgb(h, s, 0.5)          # 흰 글자가 읽히도록 어둡게
    return int(r * 255), int(g * 255), int(b * 255)


def _mix(color, other, t: float):
    return tuple(round(c * (1 - t) + o * t) for c, o in zip(color, other))


@dataclass
class Theme:
    accent: tuple[int, int, int] = DEFAULT_ACCENT
    spacing: float = 1.0

    @property
    def tint(self):
        return _mix(self.accent, WHITE, 0.90)

    @property
    def soft(self):
        return _mix(self.accent, WHITE, 0.96)

    @property
    def deep(self):
        return _mix(self.accent, (0, 0, 0), 0.45)


# ── 그리기 도구 ──────────────────────────────────────────────
class Block:
    """섹션 하나를 그리는 캔버스. 넉넉한 높이에 그린 뒤 쓴 만큼만 잘라 낸다."""

    def __init__(self, width: int, language: str, bg, spacing: float = 1.0, height: int = 6000):
        self.w, self.language, self.bg, self.spacing = width, language, bg, spacing
        self.k = width / BASE_WIDTH
        self.img = Image.new("RGB", (width, height), bg)
        self.d = ImageDraw.Draw(self.img)
        self.y = 0

    def s(self, v: float) -> int:
        return round(v * self.k)

    @property
    def margin(self) -> int:
        return self.s(64)

    def _grow(self, need: int) -> None:
        if need > self.img.height:
            bigger = Image.new("RGB", (self.w, need + 2000), self.bg)
            bigger.paste(self.img, (0, 0))
            self.img, self.d = bigger, ImageDraw.Draw(bigger)

    def text(self, text: str, size: int, bold=False, fill=INK, x: int | None = None, max_w: int | None = None,
             align: str = "left", gap_after: int = 0, measure_only: bool = False) -> int:
        """글을 그리고 높이를 돌려준다. x 를 주지 않으면 좌우 여백 안쪽 전체 폭."""
        size = self.s(size)
        x = self.margin if x is None else x
        max_w = self.w - 2 * self.margin if max_w is None else max_w
        font = _font(self.language, text, size, bold)
        line_h = round(size * LINE_GAP)
        lines = _wrap(font, text, max_w)
        if align == "center" and len(lines) > 1 and "\n" not in text:      # 가운데 정렬은 줄 길이를 비슷하게 맞춘다
            narrow = max_w
            while narrow > max_w * 0.5 and len(_wrap(font, text, int(narrow * 0.94))) == len(lines):
                narrow = int(narrow * 0.94)
            lines = _wrap(font, text, narrow)
        if not measure_only:
            self._grow(self.y + line_h * len(lines) + 200)
            for line in lines:
                lx = x + (max_w - font.getlength(line)) / 2 if align == "center" else x
                self.d.text((lx, self.y), line, font=font, fill=fill)
                self.y += line_h
            self.y += self.s(gap_after)
        return line_h * len(lines)

    def space(self, v: float) -> None:
        self.y += self.s(v * self.spacing)
        self._grow(self.y + 200)

    def label(self, text: str, theme: Theme) -> None:
        """섹션 머리: 작은 강조색 글자 + 짧은 선."""
        self.space(84)
        self.text(text, 22, True, theme.accent, align="center", gap_after=14)
        self.d.line((self.w / 2 - self.s(22), self.y, self.w / 2 + self.s(22), self.y), fill=theme.accent, width=max(2, self.s(3)))
        self.space(44)

    def done(self, bottom: float = 84) -> Image.Image:
        self.space(bottom)
        return self.img.crop((0, 0, self.w, self.y))


def _fit_photo(photo: Image.Image, max_w: int, max_h: int) -> Image.Image:
    ratio = min(max_w / photo.width, max_h / photo.height)
    return photo.convert("RGB").resize((max(1, round(photo.width * ratio)), max(1, round(photo.height * ratio))), Image.LANCZOS)


def _paste_rounded(block: Block, photo: Image.Image, radius: int) -> None:
    """사진을 가운데에 둥근 모서리로 붙인다."""
    x = (block.w - photo.width) // 2
    block._grow(block.y + photo.height + 200)
    mask = Image.new("L", photo.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, photo.width - 1, photo.height - 1), radius=radius, fill=255)
    block.img.paste(photo, (x, block.y), mask)
    block.y += photo.height


# ── 섹션 ────────────────────────────────────────────────────
def _hero(c: Content, width: int, language: str, theme: Theme, photo: Image.Image | None) -> Image.Image:
    b = Block(width, language, theme.tint, theme.spacing)
    big, small = headline(c)
    b.space(110)
    b.text(big, 56 if len(big) <= 24 else 46, True, theme.deep, align="center", gap_after=22)
    if small:
        b.text(small, 24, False, SUB, x=b.s(96), max_w=width - 2 * b.s(96), align="center")
    if photo is not None:
        b.space(56)
        _paste_rounded(b, _fit_photo(photo, width - 2 * b.s(110), b.s(640)), b.s(28))
    else:
        b.space(40)
        b.d.line((width / 2 - b.s(40), b.y, width / 2 + b.s(40), b.y), fill=theme.accent, width=max(3, b.s(5)))
    return b.done(110)


def _points(c: Content, width: int, language: str, theme: Theme, start: int = 1) -> Image.Image:
    b = Block(width, language, WHITE, theme.spacing)
    b.label(LABELS[language]["points"], theme)
    inner = width - 2 * b.margin
    for n, (title, body) in enumerate(c.points, start):
        pad, num_w = b.s(34), b.s(84)
        text_w = inner - 2 * pad - num_w
        top = b.y
        h = pad
        if title:
            h += b.text(title, 30, True, max_w=text_w, measure_only=True) + (b.s(10) if body else 0)
        if body:
            h += b.text(body, 25, False, max_w=text_w, measure_only=True)
        h += pad
        b._grow(top + h + 200)
        b.d.rounded_rectangle((b.margin, top, width - b.margin, top + h), radius=b.s(22), fill=theme.soft)
        number = f"{n:02d}"
        nf = _font(language, number, b.s(38), True)
        b.d.text((b.margin + pad, top + pad - b.s(4)), number, font=nf, fill=theme.accent)
        b.y = top + pad
        x = b.margin + pad + num_w
        if title:
            b.text(title, 30, True, INK, x=x, max_w=text_w, gap_after=10 if body else 0)
        if body:
            b.text(body, 25, False, SUB, x=x, max_w=text_w)
        b.y = top + h + b.s(18)
    return b.done(66)


def _story(c: Content, width: int, language: str, theme: Theme, photos: list[Image.Image]) -> Image.Image:
    b = Block(width, language, theme.soft, theme.spacing)
    b.label(LABELS[language]["story"], theme)
    extra = list(photos)
    align = "center" if all(len(body) <= 120 for _, body in c.story) else "left"
    for i, (title, body) in enumerate(c.story):
        if title:
            b.text(title, 34, True, theme.deep, align="center", gap_after=18)
        b.text(body, 26, False, INK, x=b.s(84), max_w=width - 2 * b.s(84), align=align)
        if extra and i < len(c.story) - 1 and i % 2 == 0:
            b.space(44)
            _paste_rounded(b, _fit_photo(extra.pop(0), width - 2 * b.margin, b.s(560)), b.s(24))
        if i < len(c.story) - 1:
            b.space(52)
    for photo in extra:                           # 남은 사진은 끝에 이어서
        b.space(44)
        _paste_rounded(b, _fit_photo(photo, width - 2 * b.margin, b.s(560)), b.s(24))
    return b.done()


def _howto(c: Content, width: int, language: str, theme: Theme) -> Image.Image:
    b = Block(width, language, WHITE, theme.spacing)
    b.label(LABELS[language]["howto"], theme)
    inner = width - 2 * b.margin
    for n, step in enumerate(c.steps, 1):
        top, r = b.y, b.s(34)
        text_x = b.margin + 2 * r + b.s(26)
        h = max(2 * r, b.text(step, 27, False, max_w=inner - 2 * r - b.s(26), measure_only=True))
        b._grow(top + h + 200)
        b.d.ellipse((b.margin, top, b.margin + 2 * r, top + 2 * r), fill=theme.accent)
        num = str(n)
        nf = _font(language, num, b.s(30), True)
        l, t, rr, bb = nf.getbbox(num)
        b.d.text((b.margin + r - (rr - l) / 2 - l, top + r - (bb - t) / 2 - t), num, font=nf, fill=WHITE)
        text_h = b.text(step, 27, False, max_w=inner - 2 * r - b.s(26), measure_only=True)
        b.y = top + max(0, (2 * r - text_h) // 2)
        b.text(step, 27, False, INK, x=text_x, max_w=inner - 2 * r - b.s(26))
        b.y = top + h + b.s(30)
    if c.notes:
        b.space(8)
        b.text("\n".join(c.notes), 22, False, SUB)
    return b.done(70)


def _spec(c: Content, width: int, language: str, theme: Theme) -> Image.Image:
    b = Block(width, language, theme.soft, theme.spacing)
    b.label(LABELS[language]["spec"], theme)
    inner = width - 2 * b.margin
    key_w = int(inner * 0.32)
    top = b.y
    rows = []
    for k, v in c.specs:
        kh = b.text(k, 23, True, max_w=key_w - b.s(40), measure_only=True) if k else 0
        vh = b.text(v, 23, False, max_w=inner - key_w - b.s(40) if k else inner - b.s(56), measure_only=True)
        rows.append(max(kh, vh) + b.s(34))
    b._grow(top + sum(rows) + 300)
    b.d.rounded_rectangle((b.margin, top, width - b.margin, top + sum(rows)), radius=b.s(18), fill=WHITE)
    for (k, v), row_h in zip(c.specs, rows):
        row_top = b.y
        if k:
            b.y = row_top + b.s(17)
            b.text(k, 23, True, theme.deep, x=b.margin + b.s(28), max_w=key_w - b.s(40))
            b.y = row_top + b.s(17)
            b.text(v, 23, False, INK, x=b.margin + key_w, max_w=inner - key_w - b.s(40))
        else:
            b.y = row_top + b.s(17)
            b.text(v, 23, False, INK, x=b.margin + b.s(28), max_w=inner - b.s(56))
        b.y = row_top + row_h
        if row_top + row_h < top + sum(rows):
            b.d.line((b.margin + b.s(20), b.y, width - b.margin - b.s(20), b.y), fill=LINE, width=1)
    return b.done()


def _faq(c: Content, width: int, language: str, theme: Theme) -> Image.Image:
    b = Block(width, language, WHITE, theme.spacing)
    b.label(LABELS[language]["faq"], theme)
    inner = width - 2 * b.margin
    pad, mark = b.s(30), b.s(44)
    text_w = inner - 2 * pad - mark
    for q, a in c.faqs:
        top = b.y
        qh = b.text(q, 26, True, max_w=text_w, measure_only=True) if q else 0
        ah = b.text(a, 24, False, max_w=text_w, measure_only=True)
        h = pad + qh + (b.s(14) if q else 0) + ah + pad
        b._grow(top + h + 200)
        b.d.rounded_rectangle((b.margin, top, width - b.margin, top + h), radius=b.s(20), fill=theme.soft)
        b.y = top + pad
        x = b.margin + pad + mark
        if q:
            b.d.text((b.margin + pad, b.y), "Q", font=_font(language, "Q", b.s(26), True), fill=theme.accent)
            b.text(q, 26, True, INK, x=x, max_w=text_w, gap_after=14)
        b.d.text((b.margin + pad, b.y), "A", font=_font(language, "A", b.s(24), True), fill=SUB)
        b.text(a, 24, False, SUB, x=x, max_w=text_w)
        b.y = top + h + b.s(18)
    return b.done(66)


def _closing(c: Content, width: int, language: str, theme: Theme) -> Image.Image:
    b = Block(width, language, theme.accent, theme.spacing)
    b.space(96)
    text = c.cta or headline(c)[0]
    b.text(text, 38 if len(text) <= 40 else 30, True, WHITE, x=b.s(84), max_w=width - 2 * b.s(84), align="center")
    if c.cta and c.name:
        b.space(22)
        b.text(c.name, 21, False, _mix(theme.accent, WHITE, 0.78), x=b.s(110), max_w=width - 2 * b.s(110), align="center")
    return b.done(96)


# ── 조립 ────────────────────────────────────────────────────
def _open(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data)).convert("RGB")


def _jpeg(img: Image.Image) -> bytes:
    buffer = io.BytesIO()
    img.save(buffer, format="JPEG", quality=JPEG_QUALITY)
    return buffer.getvalue()


def _chunks(seq: list, n: int) -> list[list]:
    """한 묶음에 최대 n 개씩, 묶음 크기가 비슷하도록 나눈다(5개·최대 3 → 3 + 2, 4개·최대 3 → 2 + 2)."""
    if not seq:
        return []
    groups = -(-len(seq) // n)
    size = -(-len(seq) // groups)
    return [seq[i:i + size] for i in range(0, len(seq), size)]


def _square(img: Image.Image) -> Image.Image:
    """섹션 이미지를 1:1 카드에 담는다. 짧으면 위아래 여백을 주고, 길면 줄여서 가운데에 놓는다."""
    side = img.width
    canvas = Image.new("RGB", (side, side), img.getpixel((2, 2)))
    if img.height > side:
        img = img.resize((max(1, round(img.width * side / img.height)), side), Image.LANCZOS)
    canvas.paste(img, ((side - img.width) // 2, (side - img.height) // 2))
    return canvas


def render_sections(
    items: list[tuple[str, str]], language: str, width: int | None = None,
    photos: list[bytes] | None = None, accent: tuple[int, int, int] | None = None, layout: Layout | None = None,
) -> list[tuple[str, Image.Image]]:
    """(섹션 이름, 이미지) 목록. items 는 (섹션, 최종 문구) — 수락한 항목만 넘긴다. 문구가 하나도 없으면 빈 목록.

    layout 이 쇼핑몰별 문법을 정한다: 넣을 섹션과 순서, 여백, 세로 통이미지(long)인지 1:1 카드(square)인지.
    square 는 소구점·질문·소개 블록을 per_card 개까지 나눠 카드 한 장이 읽을 만한 양이 되게 하고, 제목 없는 설명문은 뺀다.
    """
    layout = layout or Layout()
    width = width or layout.width
    language = language[:2] if language[:2] in LABELS else "en"
    c = build_content(items)
    pictures = [_open(p) for p in photos or []]
    theme = Theme(accent or accent_from(pictures[0] if pictures else None), layout.spacing)
    square = layout.format == "square"
    first = pictures[0] if pictures else None

    def hero():
        return [_hero(c, width, language, theme, first)] if (c.name or c.catch or c.points) else []

    def points():
        if not square:
            return [_points(c, width, language, theme)] if c.points else []
        out, start = [], 1
        for chunk in _chunks(c.points, layout.per_card):
            out.append(_points(replace(c, points=chunk), width, language, theme, start=start))
            start += len(chunk)
        return out

    def story():
        if not square:
            return [_story(c, width, language, theme, pictures[1:])] if c.story else []
        extra = pictures[1:]
        titled = [s for s in c.story if s[0]] or c.story      # 제목 없는 긴 설명문은 텍스트 칸에 들어가므로 카드에서는 뺀다
        return [_story(replace(c, story=chunk), width, language, theme, [extra.pop(0)] if extra else [])
                for chunk in _chunks(titled, layout.per_card)]

    def howto():
        return [_howto(c, width, language, theme)] if c.steps else []

    def spec():
        return [_spec(c, width, language, theme)] if c.specs else []

    def faq():
        groups = _chunks(c.faqs, layout.per_card) if square else ([c.faqs] if c.faqs else [])
        return [_faq(replace(c, faqs=g), width, language, theme) for g in groups]

    def closing():
        return [_closing(c, width, language, theme)] if (c.cta or c.name) else []

    makers = {"hero": hero, "points": points, "story": story, "howto": howto, "spec": spec, "faq": faq, "closing": closing}
    sections: list[tuple[str, Image.Image]] = []
    for name in layout.sections:
        if name == "closing" and not sections:      # 마무리 띠만 있는 이미지는 만들지 않는다
            continue
        images = makers[name]()
        for n, img in enumerate(images, 1):
            label = name if len(images) == 1 else f"{name}_{n}"
            sections.append((label, _square(img) if square else img))
    return sections


def join(sections: list[tuple[str, Image.Image]]) -> Image.Image:
    width = sections[0][1].width
    page = Image.new("RGB", (width, sum(img.height for _, img in sections)), WHITE)
    y = 0
    for _, img in sections:
        page.paste(img, (0, y))
        y += img.height
    return page


@dataclass
class Design:
    width: int
    height: int                             # 통이미지 세로(1:1 카드면 카드 한 장의 세로)
    accent: tuple[int, int, int]
    full: bytes | None                      # 통이미지 JPEG. 1:1 카드 형식이거나 세로가 JPEG 한도를 넘으면 None
    parts: list[tuple[str, bytes]]          # (파일 이름, JPEG) 섹션별 이미지, 순서대로
    omitted: list[str] = field(default_factory=list)   # 빈칸 표시가 남아 뺀 줄(사람이 채워야 한다)
    format: str = "long"


def render(
    items: list[tuple[str, str]], language: str, width: int | None = None,
    photos: list[bytes] | None = None, accent: tuple[int, int, int] | None = None, layout: Layout | None = None,
) -> Design | None:
    """디자인 상세페이지를 만든다. 그릴 문구가 없으면 None. 글꼴이 없으면 fonts.FontError."""
    layout = layout or Layout()
    sections = render_sections(items, language, width, photos, accent, layout)
    if not sections:
        return None
    pictures = [_open(p) for p in photos or []]
    square = layout.format == "square"
    page = None if square else join(sections)
    return Design(
        width=sections[0][1].width, height=sections[0][1].height if square else page.height,
        accent=accent or accent_from(pictures[0] if pictures else None),
        full=_jpeg(page) if page is not None and page.height <= MAX_JPEG_HEIGHT else None,
        parts=[(f"{n:02d}_{name}.jpg", _jpeg(img)) for n, (name, img) in enumerate(sections, 1)],
        omitted=build_content(items).omitted, format=layout.format,
    )

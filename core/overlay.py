"""이미지 속 한국어 문구를 현지 언어 문구로 자동 교체한다(Pillow, API 비용 0원).

할 수 있는 것: 단색 배경(흰 바탕, 색 띠, 색 원 안) 위의 글자.
  1. 글자 위치(상자)를 받는다 — 실제 모드는 AI 가 찾은 비율 좌표, 데모 모드는 그릴 때 기록한 좌표.
  2. 상자 주변 픽셀로 배경색을 재고, 배경과 다른 픽셀(잉크)만 골라 글자 영역을 정확히 잡는다.
  3. 배경 테두리가 단색이 아니면(사진·그라데이션) 건너뛰고 디자이너 작업으로 남긴다.
  4. 글자 영역을 배경색으로 지우고, 같은 색·같은 높이·같은 정렬로 현지어 글자를 그린다.
     현지어가 더 길면 좌우의 빈 배경까지 쓰고, 그래도 넘치면 글자를 줄이거나(원래의 55%까지) 두 줄로 나눈다.
할 수 없는 것: 사진 위 글자, 그라데이션·패턴 배경, 글자에 윤곽선·그림자 효과가 있는 경우, 새로 넣는 문구(위치가 없음).
제품 사진·인증 마크·도형은 건드리지 않는다(글자 상자 안만 바꾼다).
"""
import io
import re
from dataclasses import dataclass, field

import numpy as np
from PIL import Image, ImageDraw

from core import fonts
from core.media import MediaItem, _encode, open_image
from core.schemas import ImageGuide, TextBox

INK_DISTANCE = 60      # 배경색과 RGB 거리가 이보다 크면 글자(잉크)로 본다
SAME_BG = 14           # 배경이 "이어진다"고 볼 최대 색 차이. 흰 카드(255)↔회색 바탕(243)의 차이(≈21)도 경계로 본다. 글자 주변 JPEG 번짐은 ERASE_PAD 로 먼저 지운다
FLAT_STD = 14.0        # 배경 테두리 픽셀의 표준편차가 이보다 크면 단색 배경이 아니다
MIN_SCALE = 0.55       # 글자를 원래 높이의 이 비율까지만 줄인다
GENTLE_SCALE = 0.85    # 이 비율까지는 줄 수를 늘리기 전에 먼저 줄여 본다(그보다 작아지면 두 줄이 낫다)
HANGUL = re.compile(r"[\uac00-\ud7a3\u3131-\u318e]")
BOLD_INK_FRACTION = 0.30
ERASE_PAD = 6          # 글자 주변의 JPEG 번짐까지 함께 지운다
AUTO_ACTIONS = ("문구만 교체", "구성 수정")


@dataclass
class Box:
    text_ko: str
    x0: int
    y0: int
    x1: int
    y1: int
    lines: int = 1          # 여러 줄로 그려진 문구를 합친 상자면 줄 수

    @property
    def w(self) -> int:
        return self.x1 - self.x0

    @property
    def h(self) -> int:
        return self.y1 - self.y0


@dataclass
class Replacement:
    original_ko: str
    localized: str
    status: str             # "교체" | "삭제" | "건너뜀: …"
    note: str = ""


@dataclass
class OverlayResult:
    image_id: str
    jpeg: bytes | None      # 바뀐 게 없으면 None
    replacements: list[Replacement] = field(default_factory=list)

    @property
    def done(self) -> list[Replacement]:
        return [r for r in self.replacements if r.status in ("교체", "삭제")]

    @property
    def kept(self) -> list[Replacement]:
        return [r for r in self.replacements if r.status == "유지"]

    @property
    def skipped(self) -> list[Replacement]:
        return [r for r in self.replacements if r.status.startswith("건너뜀")]


# ── 문구 ↔ 상자 짝짓기 ──────────────────────────────────────
def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s)


def _union(boxes: list[Box]) -> Box:
    return Box("".join(b.text_ko for b in boxes), min(b.x0 for b in boxes), min(b.y0 for b in boxes),
               max(b.x1 for b in boxes), max(b.y1 for b in boxes), lines=len(boxes))


def _below(a: Box, b: Box) -> bool:
    """b 가 a 바로 아래 줄인가(세로로 이어지고 가로로 겹침)."""
    gap = b.y0 - a.y1
    overlap = min(a.x1, b.x1) - max(a.x0, b.x0)
    return -a.h * 0.3 <= gap <= a.h * 1.2 and overlap > 0


def match_boxes(texts: list[str], boxes: list[Box]) -> dict[str, list[Box]]:
    """교체할 원문 → 이미지 안의 상자(들). 공백 차이는 무시하고, 여러 줄로 그려진 문구는 아래로 이어지는 상자를 합쳐 맞춘다."""
    ordered = sorted(boxes, key=lambda b: (b.y0, b.x0))
    result: dict[str, list[Box]] = {}
    for text in texts:
        key = _norm(text)
        if not key:
            continue
        found = [b for b in ordered if _norm(b.text_ko) == key]
        if not found:
            for start in ordered:
                chain = [start]
                while len(chain) < 4 and _norm("".join(b.text_ko for b in chain)) != key:
                    nxt = [b for b in ordered if b not in chain and _below(chain[-1], b)]
                    if not nxt or not key.startswith(_norm("".join(b.text_ko for b in chain))):
                        break
                    chain.append(min(nxt, key=lambda b: b.y0))
                if _norm("".join(b.text_ko for b in chain)) == key:
                    found = [_union(chain)]
                    break
        if found:
            result[text] = found
    return result


# ── 픽셀 분석 ───────────────────────────────────────────────
@dataclass
class Region:
    bg: tuple[int, int, int]
    flat: bool
    tight: Box
    ink: tuple[int, int, int]
    bold: bool


def _ring(arr: np.ndarray, x0: int, y0: int, x1: int, y1: int, width: int = 2) -> np.ndarray:
    h, w = arr.shape[:2]
    X0, Y0, X1, Y1 = max(0, x0 - width), max(0, y0 - width), min(w, x1 + width), min(h, y1 + width)
    outer = arr[Y0:Y1, X0:X1].reshape(-1, 3)
    inner = arr[max(0, y0):min(h, y1), max(0, x0):min(w, x1)].reshape(-1, 3)
    if len(outer) <= len(inner):
        return outer
    # 바깥 사각형에서 안쪽 사각형을 뺀 테두리 픽셀
    mask = np.ones((Y1 - Y0, X1 - X0), dtype=bool)
    mask[max(0, y0) - Y0:min(h, y1) - Y0, max(0, x0) - X0:min(w, x1) - X0] = False
    return arr[Y0:Y1, X0:X1][mask]


def analyze(arr: np.ndarray, box: Box) -> Region | None:
    """상자 주변 배경색, 단색 여부, 잉크로 잡은 정확한 글자 영역, 글자색, 굵기 추정."""
    h, w = arr.shape[:2]
    pad = max(4, int(box.h * 0.12))
    x0, y0, x1, y1 = max(0, box.x0 - pad), max(0, box.y0 - pad), min(w, box.x1 + pad), min(h, box.y1 + pad)
    if x1 - x0 < 2 or y1 - y0 < 2:
        return None
    ring = _ring(arr, x0, y0, x1, y1).astype(np.float32)
    if len(ring) == 0:
        return None
    bg = np.median(ring, axis=0)
    flat = float(ring.std(axis=0).max()) <= FLAT_STD
    region = arr[y0:y1, x0:x1].astype(np.float32)
    dist = np.sqrt(((region - bg) ** 2).sum(axis=2))
    ink = dist > INK_DISTANCE
    if ink.sum() < 5:
        return None
    ys, xs = np.where(ink)
    tight = Box(box.text_ko, x0 + int(xs.min()), y0 + int(ys.min()), x0 + int(xs.max()) + 1, y0 + int(ys.max()) + 1, box.lines)
    ink_color = np.median(region[ink], axis=0)
    fraction = ink.sum() / max(1, tight.w * tight.h)
    return Region(tuple(int(v) for v in bg), flat, tight, tuple(int(v) for v in ink_color), fraction > BOLD_INK_FRACTION)


def _free_span(arr: np.ndarray, bg: tuple, y0: int, y1: int, x0: int, x1: int) -> tuple[int, int]:
    """[y0,y1) 줄 띠에서 상자 좌우로 배경색만 이어지는 범위(글자를 더 길게 쓸 수 있는 폭)."""
    h, w = arr.shape[:2]
    band = arr[max(0, y0):min(h, y1)].astype(np.float32)
    dist = np.sqrt(((band - np.array(bg, dtype=np.float32)) ** 2).sum(axis=2)).max(axis=0)   # 열마다 최대 거리
    margin = max(4, int(w * 0.02))
    left = x0
    while left - 1 >= margin and dist[left - 1] <= SAME_BG:
        left -= 1
    right = x1
    while right < w - margin and dist[right] <= SAME_BG:
        right += 1
    return left, right


def _rows_free(arr: np.ndarray, bg: tuple, y0: int, y1: int, x0: int, x1: int) -> bool:
    h, w = arr.shape[:2]
    if y0 < 0 or y1 > h:
        return False
    band = arr[y0:y1, max(0, x0):min(w, x1)].astype(np.float32)
    return bool((np.sqrt(((band - np.array(bg, dtype=np.float32)) ** 2).sum(axis=2)) <= SAME_BG).all())


# ── 글자 그리기 ─────────────────────────────────────────────
def _split(text: str, k: int) -> list[str]:
    """문구를 k 줄로 나눈다. 띄어쓰기(전각 공백 포함)·구두점 뒤 가운데에 가까운 자리에서 자르고, 없으면(일본어·중국어) 글자 수로 자른다.

    'STEP 2　肌の…' 처럼 앞 단어가 아주 짧으면 거기서 자르지 않는다(줄 길이가 너무 치우치면 글자 수 기준으로).
    """
    if k <= 1 or len(text) < 2:
        return [text]
    breaks = [i + 1 for i, c in enumerate(text[:-1]) if c in " 　、。・，．,.!?！？）)」』"]
    lines, start = [], 0
    for n in range(1, k):
        target = start + (len(text) - start) / (k - n + 1)
        window = (len(text) - start) / (k - n + 1) * 0.35
        near = [b for b in breaks if start < b < len(text) and abs(b - target) <= window]
        cut = min(near, key=lambda b: abs(b - target)) if near else round(target)
        lines.append(text[start:cut].strip())
        start = cut
    lines.append(text[start:].strip())
    return [l for l in lines if l] or [text]


LATIN_REF = "Hg"       # 라틴 문자 줄 높이 기준(대문자 높이 + 아래로 내려가는 획)
CJK = re.compile(r"[぀-ヿ㐀-鿿가-힣＀-￯]")


def _ref(text: str) -> str:
    """줄 높이를 재는 기준 글자. 문구마다 실제 글자로 재면 'Volume' 과 'Product name' 처럼
    아래로 내려가는 획(g, p, 괄호)이 있고 없음에 따라 글자 크기가 달라져 표의 줄마다 크기가 어긋난다."""
    cjk = CJK.search(text)                 # 한글·가나·한자는 글자 높이가 거의 같아 문구 안의 첫 글자를 기준으로 쓴다
    return cjk.group(0) if cjk else LATIN_REF


def _measure(font, lines: list[str]) -> tuple[int, int, int]:
    """(가장 긴 줄 폭, 한 줄 높이, 위쪽 여백). 높이·위쪽 여백은 기준 글자로 재므로 같은 글꼴 크기면 문구가 달라도 같다."""
    widths = []
    for line in lines:
        l, _, r, _ = font.getbbox(line or " ")
        widths.append(r - l)
    _, top, _, bottom = font.getbbox(_ref("".join(lines)))
    return max(widths), bottom - top, top


def _left_bearing(font, line: str) -> int:
    return font.getbbox(line or " ")[0]


def font_language(language: str, text: str) -> str:
    """현지어 글꼴에 없는 한글이 섞여 있으면(브랜드 라벨 등) 한국어 글꼴을 쓴다."""
    return "ko" if HANGUL.search(text) else language


def _fit(language: str, text: str, line_h: int, max_lines: int, avail_w: int, bold: bool):
    """글자 높이를 원래 줄 높이에 맞추고, 폭이 넘치면 (1) 조금 줄여 보고 (2) 줄 수를 늘리고 (3) 더 줄인다. (font, lines, w, h, top, scale)"""
    language = font_language(language, text)
    size = max(6, line_h)
    font = fonts.load_font(language, size, bold)
    _, h, _ = _measure(font, [text])
    size = max(6, round(size * line_h / max(1, h)))        # 기준 글자 높이가 원래 줄 높이와 같도록 보정
    best = None
    scales = [round(1.0 - 0.08 * i, 2) for i in range(0, 20) if 1.0 - 0.08 * i >= MIN_SCALE - 1e-9]
    gentle = [s for s in scales if s >= GENTLE_SCALE]
    order = [(s, n) for s in gentle for n in range(1, max_lines + 1)]                  # 살짝 줄이기 × 줄 수
    order += [(s, n) for s in scales if s not in gentle for n in range(1, max_lines + 1)]   # 그래도 안 되면 더 줄이기
    for scale, n_lines in order:
        lines = _split(text, n_lines)
        font = fonts.load_font(language, round(size * scale), bold)
        w, h, top = _measure(font, lines)
        if w <= avail_w:
            return font, lines, w, h, top, scale
        if best is None or w < best[2]:
            best = (font, lines, w, h, top, scale)
    return best


def _fit_stacked(arr: np.ndarray, region: Region, text: str, language: str, line_h: int, centered: bool):
    """한 줄로는 넘치는 문구를, 원래 글자의 세로 중심에 맞춰 한 줄 더 늘려 넣어 본다(원 안의 라벨처럼 위아래에 여백이 있는 자리).

    늘어난 줄이 차지할 띠 전체가 배경색인 폭 안에 들어가야 한다. (font, lines, w, h, top, scale, avail) 또는 None.
    arr 는 원래 글자를 지운 뒤의 픽셀이어야 한다.
    """
    t = region.tight
    n_lines = t.lines + 1
    if len(_split(text, n_lines)) < n_lines:
        return None
    language = font_language(language, text)
    base = fonts.load_font(language, max(6, line_h), region.bold)
    size = max(6, round(max(6, line_h) * line_h / max(1, _measure(base, [text])[1])))
    cx, cy = (t.x0 + t.x1) // 2, (t.y0 + t.y1) / 2
    scale = 1.0
    while scale >= MIN_SCALE - 1e-9:
        font = fonts.load_font(language, round(size * scale), region.bold)
        lines = _split(text, n_lines)
        w, h, top = _measure(font, lines)
        total_h = h * len(lines) + int(h * 0.15) * (len(lines) - 1)
        y0, y1 = int(cy - total_h / 2) - 2, int(cy + total_h / 2) + 2
        if y0 >= 0 and y1 <= arr.shape[0] and _rows_free(arr, region.bg, y0, y1, cx, cx + 1):
            left, right = _free_span(arr, region.bg, y0, y1, cx, cx)
            avail = int(min(cx - left, right - cx) * 2) if centered else right - t.x0
            if w <= avail:
                return font, lines, w, h, top, round(scale, 2), avail
        scale -= 0.08
    return None


def _draw(img: Image.Image, arr: np.ndarray, region: Region, text: str, language: str) -> tuple[bool, str]:
    """지운 자리에 현지어 글자를 그린다. (성공 여부, 비고)"""
    draw = ImageDraw.Draw(img)
    t = region.tight
    line_h = max(6, round(t.h / t.lines))
    left, right = _free_span(arr, region.bg, t.y0, t.y1, t.x0, t.x1)
    cx = (t.x0 + t.x1) / 2
    centered = abs(cx - img.width / 2) < img.width * 0.02   # 손으로 가운데 맞춘 글자는 오차가 몇 px 이내다
    # 원·카드·띠 같은 도형 안에서 가운데 맞춘 글자: 좌우 빈 배경이 도형 경계에서 끊기고 양쪽 여유가 같다
    margin = max(4, int(img.width * 0.02))
    in_shape = left > margin and right < img.width - margin
    if not centered and in_shape and abs(cx - (left + right) / 2) <= max(3, (right - left) * 0.04):
        centered = True
    if centered:                                            # 가운데 정렬은 양쪽 여유 중 작은 쪽을 기준으로 대칭 확보
        room = min(cx - left, right - cx)
        avail = int(room * 2)
    else:
        avail = right - t.x0
    # 아래쪽에 빈 줄이 있으면 한 줄 더 쓸 수 있다
    max_lines = t.lines
    if max_lines == 1 and _rows_free(arr, region.bg, t.y1 + 2, t.y1 + 2 + int(line_h * 1.15), left, right):
        max_lines = 2
    font, lines, w, h, top, scale = _fit(language, text, line_h, max_lines, avail, region.bold)
    gap = int(h * 0.15)
    total_h = h * len(lines) + gap * (len(lines) - 1)
    y = (t.y0 + t.y1) / 2 - total_h / 2 if len(lines) <= t.lines else t.y0
    if w > avail or (scale < GENTLE_SCALE and len(lines) <= t.lines):
        # 넘치거나 많이 줄여야 하면, 원래 자리를 세로 중심으로 한 줄 더 써 본다(글자가 더 크게 들어갈 때만 채택)
        stacked = _fit_stacked(arr, region, text, language, line_h, centered)
        if stacked and (w > avail or stacked[5] > scale):
            font, lines, w, h, top, scale, avail = stacked
            gap = int(h * 0.15)
            total_h = h * len(lines) + gap * (len(lines) - 1)
            y = (t.y0 + t.y1) / 2 - total_h / 2
    note = ""
    if w > avail:
        note = "글자가 길어 원래 자리보다 넓게 들어갔습니다. 확인하세요"
    elif scale < 0.999:
        note = f"현지어가 길어 글자를 {round(scale * 100)}% 크기로 줄였습니다"
    elif len(lines) > t.lines:
        note = "현지어가 길어 두 줄로 나눴습니다"
    for i, line in enumerate(lines):
        lw, _, _ = _measure(font, [line])
        x = (t.x0 + t.x1) / 2 - lw / 2 if centered else t.x0
        x = min(max(2, x), img.width - lw - 2) - _left_bearing(font, line)
        draw.text((x, y - top + i * (h + gap)), line, font=font, fill=region.ink)
    return True, note


# ── 한 이미지 처리 ──────────────────────────────────────────
def replace_texts(item: MediaItem, guide: ImageGuide, boxes: list[TextBox], language: str) -> OverlayResult:
    img = open_image(item.jpeg)
    W, H = img.size
    px_boxes = [Box(b.text_ko, round(b.x0 * W / 1000), round(b.y0 * H / 1000), round(b.x1 * W / 1000), round(b.y1 * H / 1000))
                for b in boxes if b.image_id == item.id]
    matched = match_boxes([r.original_ko for r in guide.text_replacements if r.original_ko], px_boxes)
    result = OverlayResult(image_id=item.id, jpeg=None)
    changed = False
    for r in guide.text_replacements:
        if not r.original_ko:
            result.replacements.append(Replacement(r.original_ko, r.localized, "건너뜀: 새로 넣는 문구는 자리가 없어 디자이너가 배치해야 합니다"))
            continue
        if r.original_ko not in matched:
            result.replacements.append(Replacement(r.original_ko, r.localized, "건너뜀: 이미지에서 이 문구의 위치를 찾지 못했습니다"))
            continue
        if _norm(r.localized) == _norm(r.original_ko):          # 브랜드명처럼 그대로 두는 문구는 손대지 않는다
            result.replacements.append(Replacement(r.original_ko, r.localized, "유지"))
            continue
        arr = np.asarray(img)
        for box in matched[r.original_ko]:
            region = analyze(arr, box)
            if region is None:
                result.replacements.append(Replacement(r.original_ko, r.localized, "건너뜀: 상자 안에서 글자를 찾지 못했습니다"))
                continue
            if not region.flat:
                result.replacements.append(Replacement(r.original_ko, r.localized, "건너뜀: 배경이 단색이 아니라(사진·그라데이션) 자연스럽게 지울 수 없습니다"))
                continue
            t = region.tight
            ImageDraw.Draw(img).rectangle((t.x0 - ERASE_PAD, t.y0 - ERASE_PAD, t.x1 + ERASE_PAD, t.y1 + ERASE_PAD), fill=region.bg)
            changed = True
            if not r.localized.strip():
                result.replacements.append(Replacement(r.original_ko, r.localized, "삭제"))
                continue
            arr = np.asarray(img)
            _, note = _draw(img, arr, region, r.localized.strip(), language)
            result.replacements.append(Replacement(r.original_ko, r.localized, "교체", note))
    if changed:
        result.jpeg = _encode(img)
    return result


def eligible(guides: list[ImageGuide], media_ids: set[str]) -> list[ImageGuide]:
    """자동 교체를 시도할 지시서: 기존 이미지이고, 문구 교체가 있고, 삭제·새로 추가가 아닌 것."""
    return [g for g in guides if g.image_id in media_ids and g.action in AUTO_ACTIONS
            and any(r.original_ko for r in g.text_replacements)]


def overlay_all(media: list[MediaItem], guides: list[ImageGuide], boxes: list[TextBox], language: str) -> dict[str, OverlayResult]:
    by_id = {m.id: m for m in media}
    return {g.image_id: replace_texts(by_id[g.image_id], g, boxes, language) for g in eligible(guides, set(by_id))}

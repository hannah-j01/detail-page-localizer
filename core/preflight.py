"""내보내기 전 쇼핑몰 업로드 규격 사전 점검(비용 0원). 형식 검수('형식' 표시)의 일부로 돈다.

1. 쇼핑몰 설정 format_rules 의 check (type: pattern | all_caps | html) — 금지 문구, 전부 대문자, HTML 태그.
2. 카테고리 설정 required_info — 국가별로 상세페이지에 꼭 있어야 하는 표기(전성분, 제조판매원, 备案 번호 등)가 빠졌는지.
3. 자리 표시 문구(［要追記］, [확인 필요] 등) — AI 가 정보가 없어 비워 둔 칸. 사람이 ①의 입력칸을 채우거나 직접 적어야 한다.
4. 메인 이미지 흰 배경(images.main_white) — 결과 이미지의 테두리 픽셀로 잰다(화면에서 호출).

verified: false 인 규칙은 '낮음'·[미확인 규칙]으로 경고만 하고, 자리 표시는 [입력 필요]로 표시해 자기검수에 보내지 않는다(AI 가 채울 수 없는 정보).
"""
import io
import re

import numpy as np
from PIL import Image

from core.schemas import GeneratedPage, ReviewFlag

UNVERIFIED_TAG = "[미확인 규칙]"
INPUT_TAG = "[입력 필요]"
# 괄호([ ] ［ ］ 【 】 〔 〕) 안에 '채워야 함'을 뜻하는 말이 있으면 빈칸으로 본다. 앞뒤에 설명이 붙어도 잡는다
# (예: [To be added — full INCI list], 【要確認・掲載前に記入】).
_OPEN, _CLOSE, _INSIDE = r"[［\[【〔]", r"[］\]】〕]", r"[^［\[【〔］\]】〕\n]{0,80}"
_WORDS = (r"要追記|要追加|要入力|要補足|追記予定|記入予定|要確認|未記入|要記入|掲載前に記入|確認中|확인 필요|입력 필요|추가 필요|기입 필요|待补充|待填写|待确认|"
          r"TBD|TBA|TODO|to be (?:added|confirmed|determined|provided|filled|updated|supplied)|"
          r"insert\b|placeholder|add .{0,40}here")
PLACEHOLDER = re.compile(rf"{_OPEN}{_INSIDE}(?:{_WORDS}){_INSIDE}{_CLOSE}|\bTB[DA]\b", re.IGNORECASE)
HTML_TAG = re.compile(r"</?[a-zA-Z][a-zA-Z0-9]*(\s[^<>]*)?>")
WORD = re.compile(r"[A-Za-z]{2,}")
ALL_CAPS_MIN_WORDS = 3           # 대문자 단어가 이만큼 이상이고 알파벳 단어의 과반이면 '전부 대문자'로 본다
WHITE_LEVEL = 245                # 테두리 평균 밝기가 이보다 높아야 흰 배경
WHITE_STD = 6.0


def _texts(page: GeneratedPage, sections: list[str] | str, final_texts: dict[str, str] | None) -> list[tuple[str, str, str]]:
    """(항목 ID, 섹션, 최종 문구). sections 가 'all' 이면 전체."""
    final_texts = final_texts or {}
    out = []
    for item in page.items:
        if sections == "all" or item.section in sections:
            out.append((item.id, item.section, final_texts.get(item.id, item.localized)))
    return out


def is_all_caps(text: str) -> bool:
    words = WORD.findall(text)
    caps = [w for w in words if w.isupper()]
    return len(caps) >= ALL_CAPS_MIN_WORDS and len(caps) > len(words) / 2


def rule_checks(page: GeneratedPage, marketplace: dict, final_texts: dict[str, str] | None = None) -> list[ReviewFlag]:
    flags = []
    for rule in marketplace.get("format_rules", []):
        check = rule.get("check")
        if not check:
            continue
        verified = bool(rule.get("verified"))
        tag = "" if verified else f"{UNVERIFIED_TAG} "
        severity = "높음" if verified else "낮음"
        kind, sections = check["type"], check.get("sections", "all")
        for item_id, section, text in _texts(page, sections, final_texts):
            hits: list[str] = []
            if kind == "pattern":
                hits = [m.group(0) for m in re.finditer(check["pattern"], text, flags=re.IGNORECASE)]
            elif kind == "all_caps" and is_all_caps(text):
                hits = [text[:40]]
            elif kind == "html":
                hits = [m.group(0) for m in HTML_TAG.finditer(text)]
            for hit in dict.fromkeys(hits):
                flags.append(ReviewFlag(
                    source="형식", item_id=item_id, expression=hit,
                    risk=f"{tag}{marketplace['name']} {rule['rule']}: {rule['value']}",
                    suggestion=check.get("suggestion") or f"{rule['source']} 에서 규칙을 확인하고, 맞으면 이 표현을 고친다",
                    severity=severity,
                ))
    return flags


def required_info_checks(page: GeneratedPage, category: dict, country_id: str, final_texts: dict[str, str] | None = None) -> list[ReviewFlag]:
    """카테고리 설정의 required_info 가운데 이 국가에 해당하는 표기가 결과물에 없으면 표시한다."""
    flags = []
    by_section: dict[str, list[str]] = {}
    for item in page.items:
        by_section.setdefault(item.section, []).append(item.id)
    for req in category.get("required_info", []):
        if req["country"] not in ("any", country_id):
            continue
        sections = req.get("sections", "all")
        texts = _texts(page, sections, final_texts)
        if any(re.search(req["pattern"], text, flags=re.IGNORECASE) for _, _, text in texts):
            continue
        anchor = next((ids[0] for s in (sections if sections != "all" else []) for ids in [by_section.get(s)] if ids), None)
        anchor = anchor or (page.items[0].id if page.items else None)
        if anchor is None:
            continue
        tag = "" if req.get("verified") else f"{UNVERIFIED_TAG} "
        flags.append(ReviewFlag(
            source="형식", item_id=anchor, expression=f"{req['label']} 없음",
            risk=f"{tag}{INPUT_TAG} {req['reason']} ({req.get('source', '')})",
            suggestion=req.get("suggestion") or f"①의 '{req.get('input_field', '소재·성분·규격·사용법')}' 칸에 정보를 넣고 다시 생성하거나, 여기서 직접 적는다",
            severity="높음" if req.get("verified") else "중간",
        ))
    return flags


def placeholder_checks(page: GeneratedPage, final_texts: dict[str, str] | None = None) -> list[ReviewFlag]:
    flags = []
    for item_id, section, text in _texts(page, "all", final_texts):
        for hit in dict.fromkeys(m.group(0) for m in PLACEHOLDER.finditer(text)):
            flags.append(ReviewFlag(
                source="형식", item_id=item_id, expression=hit,
                risk=f"{INPUT_TAG} AI 가 입력 자료에 없는 정보를 비워 두었다. 이대로 올리면 빈칸이 노출된다.",
                suggestion="①의 입력칸(소재·성분·규격, 인증·증빙 등)에 정보를 넣고 다시 생성하거나, 이 자리에 직접 적는다",
                severity="중간",
            ))
    for guide in page.image_guides:
        for r in guide.text_replacements:
            for hit in dict.fromkeys(m.group(0) for m in PLACEHOLDER.finditer(r.localized)):
                flags.append(ReviewFlag(
                    source="형식", item_id=guide.image_id, expression=hit,
                    risk=f"{INPUT_TAG} 이미지에 넣을 문구에 빈칸이 남아 있다.",
                    suggestion="지시서 편집에서 문구를 채운다", severity="중간",
                ))
    return flags


def preflight_review(
    page: GeneratedPage, marketplace: dict, category: dict, country_id: str, final_texts: dict[str, str] | None = None,
) -> list[ReviewFlag]:
    return (rule_checks(page, marketplace, final_texts)
            + required_info_checks(page, category, country_id, final_texts)
            + placeholder_checks(page, final_texts))


# ── 메인 이미지 흰 배경 ──────────────────────────────────────
def border_color(jpeg: bytes, frac: float = 0.03) -> tuple[tuple[int, int, int], float]:
    """이미지 테두리(네 변의 frac 두께)의 평균 색과 표준편차."""
    arr = np.asarray(Image.open(io.BytesIO(jpeg)).convert("RGB")).astype(np.float32)
    h, w = arr.shape[:2]
    t = max(1, int(min(h, w) * frac))
    ring = np.concatenate([arr[:t].reshape(-1, 3), arr[-t:].reshape(-1, 3), arr[:, :t].reshape(-1, 3), arr[:, -t:].reshape(-1, 3)])
    mean = ring.mean(axis=0)
    return tuple(int(v) for v in mean), float(ring.std(axis=0).max())


def is_white_background(jpeg: bytes) -> bool:
    mean, std = border_color(jpeg)
    return min(mean) >= WHITE_LEVEL and std <= WHITE_STD


def main_image_report(marketplace: dict, first_image_id: str | None, jpeg: bytes | None) -> str | None:
    """쇼핑몰이 메인 이미지 흰 배경을 요구(images.main_white)하는데 1번 이미지가 아니면 한국어 경고. 문제없으면 None."""
    images = (marketplace.get("page_structure") or {}).get("images") or {}
    if not images.get("main_white") or not jpeg:
        return None
    if is_white_background(jpeg):
        return None
    mean, _ = border_color(jpeg)
    verified = "확인됨" if images.get("verified") else "미확인(2차 자료)"
    return (f"메인 이미지({first_image_id}) 배경이 흰색이 아닙니다(테두리 평균 RGB {mean}). "
            f"{marketplace['name']} 메인 이미지 규격[{verified}]: {images.get('main', '흰 배경')} "
            "→ 흰 배경 제품 단독 사진을 1번으로 올리거나 이미지 순서를 바꾸세요.")

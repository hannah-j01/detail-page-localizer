"""한 상품을 여러 쇼핑몰용으로 만들었을 때 '무엇이 다른지'를 표로 정리한다(API 는 부르지 않는다)."""
from core.config_loader import page_structure
from core.design import layout_for
from core.review import format_limits, text_length
from core.schemas import GeneratedPage

ITEM = "항목"


def _first(page: GeneratedPage, section: str) -> str:
    return next((i.localized for i in page.items if i.section == section), "")


def _length_cell(text: str, limits: list[dict], section: str) -> str:
    """'72자 / 75자' 처럼 글자 수와 한도. 한도를 넘으면 🔴, 미확인 한도면 '(미확인)'."""
    if not text:
        return "—"
    lim = next((l for l in limits if l["section"] == section), None)
    if not lim:
        return f"{len(text.strip())}자 (한도 설정 없음)"
    n = text_length(text, lim.get("unit", "chars"), lim.get("counts_spaces", True))
    unit = "전각 " if lim.get("unit") == "fullwidth" else ""
    return f"{'🔴 ' if n > lim['max_chars'] else ''}{unit}{n:g}자 / {lim['max_chars']}자{'' if lim['verified'] else ' (미확인)'}"


def compare_rows(entries: list[tuple[dict, GeneratedPage, int]]) -> list[dict]:
    """entries 는 (쇼핑몰 설정, 생성 결과, 사람이 아직 안 본 항목 수). 행마다 {'항목': …, 쇼핑몰 이름: 값 …}.

    쇼핑몰마다 다른 것(등록 칸 구성, 글자 수 한도, 디자인 형식)이 한눈에 보이도록 고른 행이다.
    """
    names = [m["name"] for m, _, _ in entries]
    rows: list[dict] = []

    def add(label: str, values: list[str]) -> None:
        rows.append({ITEM: label, **dict(zip(names, values))})

    add("언어", [page.language for _, page, _ in entries])
    add("상품명", [_first(page, "상품명") or "—" for _, page, _ in entries])
    add("상품명 글자 수", [_length_cell(_first(page, "상품명"), format_limits(m), "상품명") for m, page, _ in entries])
    sections: list[str] = []
    for m, page, _ in entries:                       # 설정에 있는 칸 → 실제로 만든 칸 순서로, 처음 나온 순서를 지킨다
        for s in [x["section"] for x in page_structure(m)["sections"]] + [i.section for i in page.items]:
            if s not in sections and s != "상품명":
                sections.append(s)
    for section in sections:
        counts = [sum(i.section == section for i in page.items) for _, page, _ in entries]
        if any(counts):
            add(f"{section} (개수)", [f"{c}개" if c else "없음" for c in counts])
    add("이미지 지시서", [f"{len(page.image_guides)}개" for _, page, _ in entries])
    layouts = [layout_for(m) for m, _, _ in entries]
    add("디자인 형식", [("1:1 카드 여러 장" if l.format == "square" else "세로 통이미지") + f" · 폭 {l.width}px" for l in layouts])
    add("사람이 볼 항목", [f"{pending}개" for _, _, pending in entries])
    return rows

"""AI 없이 코드로 하는 검수(비용 0원).

1. 규칙 검수: config/risk_rules 의 위험 표현 패턴을 찾는다.
   - 현지화 문구(텍스트 항목 + 이미지 지시서 교체 문구)
   - 원본(한국어 입력 텍스트 + 이미지에서 읽은 한국어 문구)
2. 근거 검수: 각 문구가 실제로 존재하는 '확인된 사실'에 연결되어 있는지 확인한다.
3. 숫자 검수: 결과물에 나온 '숫자+단위'가 입력 자료에 같은 값·같은 단위로 있는지 확인한다(core/numbers.py).
   번역 과정의 숫자 오류(함량·용량·기간)는 일반 문구 오류보다 피해가 크기 때문이다.
4. 형식 검수: 쇼핑몰 설정(format_rules 의 limit)에 글자 수 한도가 있으면 해당 섹션 문구의 길이를 잰다.
   한도가 verified: true 면 '높음'(자기검수가 자동으로 줄임), false 면 '낮음'·[미확인 규칙] 표시(사람이 공식 규칙을 확인).
   출력 뼈대(page_structure)의 섹션 개수와 쇼핑몰 업로드 사전 점검(core/preflight.py: 금지 문구·대문자·HTML·필수 표기·빈칸)도 여기에 합친다.

사용자가 문구를 직접 고친 뒤에도 다시 돌릴 수 있도록 final_texts 로 최종 문구를 받는다.
"""
import re
import unicodedata

from core.config_loader import load_all, page_structure, parse_count
from core.numbers import find_unknown, source_quantities
from core.preflight import preflight_review
from core.schemas import Extraction, GeneratedPage, ProductInput, ReviewFlag

ORIGINAL_ITEM_ID = "원본"


def _find(pattern: str, text: str) -> list[str]:
    return [m.group(0) for m in re.finditer(pattern, text, flags=re.IGNORECASE)]


def localized_targets(
    page: GeneratedPage, final_texts: dict[str, str] | None = None,
) -> list[tuple[str, str]]:
    """(항목 ID, 현지화 문구) 목록. 텍스트 항목은 사용자가 고친 문구를 우선한다."""
    final_texts = final_texts or {}
    targets = [(i.id, "\n".join([final_texts.get(i.id, i.localized), *i.variants])) for i in page.items]
    for guide in page.image_guides:
        targets.append((guide.image_id, "\n".join(r.localized for r in guide.text_replacements)))
    return targets


def original_targets(product: ProductInput, extraction: Extraction) -> list[tuple[str, str]]:
    targets = [(ORIGINAL_ITEM_ID, "\n".join([product.features, product.description_ko, product.page_text]))]
    for image in extraction.images:
        targets.append((f"{ORIGINAL_ITEM_ID} {image.image_id}", "\n".join(image.texts_ko)))
    return targets


def rule_review(
    page: GeneratedPage,
    rules: list[dict],
    product: ProductInput,
    final_texts: dict[str, str] | None = None,
    extraction: Extraction | None = None,
) -> list[ReviewFlag]:
    flags: list[ReviewFlag] = []
    seen: set[tuple[str, str]] = set()
    targets = {
        "localized": localized_targets(page, final_texts),
        "original": original_targets(product, extraction or Extraction(product_summary="", facts=[], questions=[], images=[])),
    }
    for rule in rules:
        for item_id, text in targets[rule["target"]]:
            for match in _find(rule["pattern"], text):
                if (item_id, match) in seen:
                    continue
                seen.add((item_id, match))
                flags.append(ReviewFlag(
                    source="규칙", item_id=item_id, expression=match,
                    risk=f"{rule['reason']} ({rule['ruleset']})",
                    suggestion=rule["suggestion"], severity=rule["severity"],
                ))
    return flags


def evidence_review(page: GeneratedPage, extraction: Extraction) -> list[ReviewFlag]:
    facts = {f.id: f for f in extraction.facts}
    flags: list[ReviewFlag] = []
    linked = [(i.id, i.fact_ids, i.is_ai_suggestion, i.localized) for i in page.items]
    linked += [(g.image_id, g.fact_ids, False, g.reason) for g in page.image_guides if g.action != "삭제"]
    for item_id, fact_ids, is_ai_suggestion, text in linked:
        missing = [fid for fid in fact_ids if fid not in facts]
        if missing:
            flags.append(ReviewFlag(
                source="근거", item_id=item_id, expression=", ".join(missing),
                risk="존재하지 않는 사실 ID를 근거로 들고 있다. AI가 근거를 지어냈을 수 있다.",
                suggestion="문구의 근거를 직접 확인하고, 근거가 없으면 삭제한다",
                severity="높음",
            ))
        if not is_ai_suggestion and not fact_ids:
            flags.append(ReviewFlag(
                source="근거", item_id=item_id, expression=text[:30],
                risk="사실로 표시되었지만 연결된 근거가 없다.",
                suggestion="근거 사실을 연결하거나 'AI 제안'으로 취급한다",
                severity="중간",
            ))
        for fid in fact_ids:
            fact = facts.get(fid)
            if fact and fact.needs_evidence:
                flags.append(ReviewFlag(
                    source="근거", item_id=item_id, expression=f"{fid}: {fact.content}",
                    risk="증빙 자료가 확인되지 않은 주장을 근거로 사용했다.",
                    suggestion="증빙 자료를 확인한 뒤 사용하거나 문구에서 제외한다",
                    severity="중간",
                ))
    return flags


def number_review(
    page: GeneratedPage, extraction: Extraction, product: ProductInput, final_texts: dict[str, str] | None = None,
) -> list[ReviewFlag]:
    """현지화 문구의 '숫자+단위'가 입력 자료(텍스트·이미지 문구·사실)에 없으면 표시한다.

    단위가 붙은 숫자는 값과 단위가 모두 같아야 통과한다(예: 입력의 '5)'로 결과물의 '5%'가 통과하지 않음).
    """
    sources = [*product.model_dump().values(), *(f.content for f in extraction.facts)]
    sources += [t for image in extraction.images for t in image.texts_ko]
    known = source_quantities(sources)
    flags = []
    for item_id, text in localized_targets(page, final_texts):
        for q, same_value in find_unknown(text, known):
            if same_value:
                others = ", ".join(sorted(k.label() if k.unit else f"{k.value}(단위 없음)" for k in same_value))
                risk = f"입력 자료에는 같은 숫자가 다른 단위로만 있다({others}). 단위를 잘못 옮겼거나 다른 맥락의 숫자일 수 있다."
            else:
                risk = "입력 자료 어디에도 없는 숫자다. 번역 중 생긴 오류이거나 근거 없는 수치일 수 있다."
            flags.append(ReviewFlag(
                source="숫자", item_id=item_id, expression=q.label(), risk=risk,
                suggestion="원본의 함량·용량·기간과 대조해 고치거나 삭제한다",
                severity="높음",
            ))
    return flags


# ── 형식 검수(글자 수 한도) ───────────────────────────────────
UNVERIFIED_TAG = "[미확인 규칙]"


def text_length(text: str, unit: str = "chars", counts_spaces: bool = True) -> float:
    """글자 수. unit='fullwidth' 는 전각 1, 반각 0.5 로 센다(일본 쇼핑몰의 '全角 N자' 규칙)."""
    text = unicodedata.normalize("NFC", text.strip())
    if not counts_spaces:
        text = re.sub(r"\s+", "", text)
    if unit == "fullwidth":
        return sum(1.0 if unicodedata.east_asian_width(c) in "FWA" else 0.5 for c in text)
    return float(len(text))


def format_limits(marketplace: dict) -> list[dict]:
    """쇼핑몰 설정에서 코드가 잴 수 있는 글자 수 한도만 뽑는다."""
    return [{**r["limit"], "rule": r["rule"], "verified": bool(r.get("verified")), "source": r.get("source", "")}
            for r in marketplace.get("format_rules", []) if r.get("limit")]


def format_review(page: GeneratedPage, marketplace: dict, final_texts: dict[str, str] | None = None) -> list[ReviewFlag]:
    final_texts = final_texts or {}
    flags = []
    for lim in format_limits(marketplace):
        for item in page.items:
            if item.section != lim["section"]:
                continue
            texts = [("", final_texts.get(item.id, item.localized))] + [(f"대안{i} ", v) for i, v in enumerate(item.variants, 1)]
            for label, text in texts:
                n = text_length(text, lim.get("unit", "chars"), lim.get("counts_spaces", True))
                if n <= lim["max_chars"]:
                    continue
                if lim["verified"]:
                    risk = f"{marketplace['name']} {lim['rule']}(확인됨)을 넘어 등록이 거부되거나 잘릴 수 있다."
                    suggestion = f"{lim['max_chars']}자 이하로 줄인다(브랜드명 → 핵심 키워드 → 용량 순으로 남김)"
                else:
                    risk = f"{UNVERIFIED_TAG} {marketplace['name']} {lim['rule']}: 2차 자료 기준 한도를 넘는다. 공식 규칙을 확인하기 전에는 자동으로 줄이지 않는다."
                    suggestion = (f"{lim['source']} 에서 한도를 확인하고, 맞으면 설정의 verified 를 true 로 바꾸면 다음부터 자동으로 줄인다. "
                                  f"지금은 {lim['max_chars']}자 이하로 직접 줄이거나 그대로 둔다")
                flags.append(ReviewFlag(
                    source="형식", item_id=item.id, expression=f"{label}{n:g}자 / 한도 {lim['max_chars']}자",
                    risk=risk, suggestion=suggestion, severity="높음" if lim["verified"] else "낮음",
                ))
    return flags


def structure_review(page: GeneratedPage, marketplace: dict) -> list[ReviewFlag]:
    """쇼핑몰 출력 뼈대(page_structure)의 섹션 개수와 결과물의 항목 수를 비교한다.

    뼈대가 verified: true 면 '높음'(자기검수가 고침), false 면 '낮음'·[미확인 규칙](사람이 보고 결정).
    섹션이 통째로 빠졌으면 상품명 항목(항상 있음)에 표시를 붙인다.
    """
    if not marketplace:
        return []
    structure = page_structure(marketplace)
    by_section: dict[str, list] = {}
    for item in page.items:
        by_section.setdefault(item.section, []).append(item)
    flags = []
    tag = "" if structure["verified"] else f"{UNVERIFIED_TAG} "
    severity = "높음" if structure["verified"] else "낮음"
    for spec in structure["sections"]:
        name, (low, high) = spec["section"], parse_count(spec.get("count", 1))
        if name == "이미지 문구" and page.image_guides:          # 이미지가 있으면 이미지 문구 대신 지시서를 만든다
            continue
        n = len(by_section.get(name, []))
        if n < low or (high is not None and n > high):
            anchor = (by_section.get(name) or by_section.get("상품명") or page.items[:1])
            if not anchor:
                continue
            want = f"{low}개" if high == low else (f"{low}개 이상" if high is None else f"{low}~{high}개")
            flags.append(ReviewFlag(
                source="형식", item_id=anchor[0].id, expression=f"{name} {n}개 / 뼈대 {want}",
                risk=f"{tag}{marketplace['name']} 출력 뼈대와 항목 수가 다르다({structure['source']}).",
                suggestion=f"'{name}' 섹션을 {want}로 맞춘다(부족하면 ④에서 직접 추가하거나 다시 생성, 넘치면 거절)",
                severity=severity,
            ))
    extra = sorted({i.section for i in page.items} - {s["section"] for s in structure["sections"]})
    for name in extra:
        anchor = by_section[name][0]
        flags.append(ReviewFlag(
            source="형식", item_id=anchor.id, expression=f"{name}: 이 쇼핑몰 뼈대에 없는 섹션",
            risk=f"{tag}{marketplace['name']} 에는 '{name}' 입력칸이 없다({structure['source']}).",
            suggestion="다른 섹션으로 옮기거나 거절한다", severity=severity,
        ))
    return flags


NO_GUIDE_TAG = "[지시서 없음]"


def guide_coverage_review(page: GeneratedPage, extraction: Extraction) -> list[ReviewFlag]:
    """올린 이미지 가운데 수정 지시서가 없는 것. 지시서가 없으면 한국어 이미지가 그대로 나가므로 사람이 보게 한다.

    지시서 카드가 없는 이미지라서 표시는 첫 문구 항목(상품명)에 붙인다.
    """
    if not page.items:
        return []
    have = {g.image_id for g in page.image_guides}
    return [ReviewFlag(
        source="형식", item_id=page.items[0].id, expression=f"이미지 {image.image_id} 지시서 없음",
        risk=f"{NO_GUIDE_TAG} AI 가 이 이미지의 수정 지시서를 만들지 않았다. 이대로 내보내면 한국어 이미지가 그대로 들어간다.",
        suggestion="③에서 다시 생성하거나, 이 이미지를 현지어로 직접 바꿔 올린다(뺄 이미지면 내보내기에서 제외)",
        severity="높음",
    ) for image in extraction.images if image.image_id not in have]


def full_review(
    page: GeneratedPage,
    extraction: Extraction,
    rules: list[dict],
    product: ProductInput,
    final_texts: dict[str, str] | None = None,
) -> list[ReviewFlag]:
    """AI 자체 점검 + 규칙 검수 + 근거 검수 + 숫자 검수 + 형식 검수(글자 수·출력 뼈대)를 합친다."""
    ai_flags = [ReviewFlag(source="AI", **f.model_dump()) for f in page.risk_flags]
    marketplace = load_all()["marketplaces"].get(product.marketplace, {})
    return (
        ai_flags
        + rule_review(page, rules, product, final_texts, extraction)
        + evidence_review(page, extraction)
        + number_review(page, extraction, product, final_texts)
        + format_review(page, marketplace, final_texts)
        + structure_review(page, marketplace)
        + guide_coverage_review(page, extraction)
        + preflight_review(page, marketplace, load_all()["categories"].get(product.category, {}), product.country, final_texts)
    )

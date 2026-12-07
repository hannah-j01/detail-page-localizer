"""상품 하나를 처리하는 3단계 AI 흐름: 추출(텍스트+이미지) → 전략 추천 → 상세페이지 생성.

mode="demo" 이면 demo/ 폴더에 저장된 결과를 불러온다(API 비용 0원).
mode="live" 이면 Claude API 를 호출한다.
"""
import json
from pathlib import Path

import yaml

from core import llm
from core.config_loader import context_for, glossary_terms, load_all, page_structure
from core.media import MediaItem, build_media, open_image
from core.schemas import (
    FIELD_LABELS, Extraction, GeneratedPage, LocateResult, Prefill, ProductInput, ReviewFlag, Revision, Strategy,
    StrategyResult, TextBox,
)

ROOT = Path(__file__).resolve().parent.parent
PROMPTS_DIR = ROOT / "prompts"
DEMO_DIR = ROOT / "demo"


# ── 공통 도구 ────────────────────────────────────────────────
def _dump(obj) -> str:
    return yaml.safe_dump(obj, allow_unicode=True, sort_keys=False)


def _render(name: str, **values: str) -> str:
    text = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    return text


def _system() -> str:
    return (PROMPTS_DIR / "system.md").read_text(encoding="utf-8")


def _product_text(product: ProductInput) -> str:
    cfg = load_all()
    names = {
        "category": cfg["categories"][product.category]["name"],
        "country": cfg["countries"][product.country]["name"],
        "marketplace": cfg["marketplaces"][product.marketplace]["name"],
    }
    lines = []
    for field, label in FIELD_LABELS.items():
        value = names.get(field) or getattr(product, field).strip() or "(입력 없음)"
        lines.append(f"### {label}\n{value}")
    return "\n\n".join(lines)


def _context_text(product: ProductInput) -> str:
    ctx = context_for(product.country, product.marketplace, product.category)
    return _dump({k: ctx[k] for k in ("country", "marketplace", "category")})


def _glossary_text(product: ProductInput, extraction: Extraction, language: str) -> str:
    """입력 자료에 나오는 성분·원료의 현지 표기와 현지 검색어(config/glossary). 없으면 '(해당 없음)'."""
    texts = [*product.model_dump().values(), *(f.content for f in extraction.facts)]
    texts += [t for image in extraction.images for t in image.texts_ko]
    lines = []
    for term in glossary_terms([str(t) for t in texts]):
        local = term.get(language) or term.get("en", "")
        search = ", ".join(term.get("search", {}).get(language, []))
        lines.append(f"- {term['ko']} → {local}" + (f" · 현지 검색어: {search}" if search else ""))
    return "\n".join(lines) if lines else "(해당 없음)"


def _structure_text(marketplace: dict) -> str:
    """쇼핑몰 출력 뼈대를 프롬프트용 글로. 섹션 목록(순서·개수·관행)과 이미지 규격."""
    structure = page_structure(marketplace)
    lines = [f"검증 여부: {'확인됨' if structure['verified'] else '미확인(2차 자료 또는 기본 뼈대) — 개수·규격은 참고하되 내용을 희생하지 않는다'}",
             f"출처: {structure['source']}", "", "섹션(순서대로):"]
    for s in structure["sections"]:
        note = f" — {s['note']}" if s.get("note") else ""
        lines.append(f"- {s['section']}: {s.get('count', '1')}개{note}")
    if structure["images"]:
        lines += ["", "이미지 규격:"]
        lines += [f"- {k}: {v}" for k, v in structure["images"].items()]
    return "\n".join(lines)


def load_demo(name: str, model: type):
    return model.model_validate_json((DEMO_DIR / f"{name}.json").read_text(encoding="utf-8"))


def demo_marketplaces() -> list[str]:
    """데모 모드에서 결과 예시가 준비된 쇼핑몰 ID(기본 예시의 쇼핑몰 포함)."""
    extra = sorted(p.stem.removeprefix("generate_") for p in DEMO_DIR.glob("generate_*.json"))
    return [load_demo_input().marketplace, *extra]


def load_demo_input() -> ProductInput:
    return load_demo("sample_input", ProductInput)


def load_demo_media() -> list[MediaItem]:
    """데모용 상세페이지 이미지(가상 브랜드)를 실제 업로드와 같은 방식으로 조각낸다."""
    data = (DEMO_DIR / "detail_page.jpg").read_bytes()
    return build_media([("데모 상세페이지.jpg", open_image(data))])


# ── 단계 ⓪ 입력칸 자동 채우기 ─────────────────────────────────
def prefill(media: list[MediaItem], page_text: str, category_id: str, mode: str) -> tuple[Prefill, dict | None]:
    """올린 이미지·URL 텍스트만으로 ①의 입력칸(상품명, 특징, 설명, 타깃, 목적, 가격, 성분, 후기, 인증) 초안을 만든다.

    이미지를 보내므로 조각당 약 1,600 토큰이 들고, ①의 추출 단계가 같은 이미지를 다시 보낸다(호출 1회 추가).
    데모 모드는 저장된 예시 입력을 그대로 돌려준다.
    """
    if mode == "demo":
        sample = load_demo_input()
        return Prefill(**{k: getattr(sample, k) for k in Prefill.model_fields if k != "notes"},
                       notes=["데모 모드: 저장된 예시 상품 정보를 채웠습니다."]), None
    category = load_all()["categories"][category_id]
    prompt = _render("prefill", category=_dump(category), page_text=page_text.strip() or "(없음)")
    content = []
    for item in media:
        content.append({"type": "text", "text": f"[이미지 {item.id}] 출처: {item.label}"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": item.b64()}})
    content.append({"type": "text", "text": prompt})
    return llm.call_structured(_system(), content, Prefill)


# ── 단계 ① 상품 정보 추출 ────────────────────────────────────
def extract(product: ProductInput, media: list[MediaItem], mode: str) -> tuple[Extraction, dict | None]:
    if mode == "demo":
        return load_demo("extract", Extraction), None
    category = load_all()["categories"][product.category]
    prompt = _render("extract", category=_dump(category), product=_product_text(product))
    if not media:
        return llm.call_structured(_system(), prompt, Extraction)
    content = []
    for item in media:
        content.append({"type": "text", "text": f"[이미지 {item.id}] 출처: {item.label}"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": item.b64()}})
    content.append({"type": "text", "text": prompt})
    return llm.call_structured(_system(), content, Extraction)


# ── 단계 ② 마케팅 전략 추천 ──────────────────────────────────
def recommend(product: ProductInput, extraction: Extraction, mode: str) -> tuple[StrategyResult, dict | None]:
    if mode == "demo":
        return load_demo("strategy", StrategyResult), None
    prompt = _render(
        "strategy",
        context=_context_text(product),
        strategies=_dump(list(load_all()["strategies"].values())),
        product=_product_text(product),
        facts=_dump([f.model_dump() for f in extraction.facts]),
    )
    return llm.call_structured(_system(), prompt, StrategyResult)


# ── 단계 ③ 현지화 상세페이지 생성 ─────────────────────────────
def generate(
    product: ProductInput, extraction: Extraction, chosen: list[Strategy], mode: str,
) -> tuple[GeneratedPage, dict | None]:
    if mode == "demo":      # 쇼핑몰별 예시(generate_<쇼핑몰>.json)가 있으면 그것을, 없으면 기본 예시를 보여 준다
        name = f"generate_{product.marketplace}"
        return load_demo(name if (DEMO_DIR / f"{name}.json").exists() else "generate", GeneratedPage), None
    ctx = context_for(product.country, product.marketplace, product.category)
    strategy_configs = load_all()["strategies"]
    chosen_text = _dump([
        {**s.model_dump(), "config": strategy_configs.get(s.strategy_id, {})} for s in chosen
    ])
    rules = [r for r in ctx["risk_rules"] if r["target"] == "localized"]
    prompt = _render(
        "generate",
        language=ctx["country"]["language"],
        language_name=ctx["country"]["language_name"],
        context=_context_text(product),
        risk_rules=_dump(rules),
        strategies=chosen_text,
        product=_product_text(product),
        facts=_dump([f.model_dump() for f in extraction.facts]),
        marketplace_name=ctx["marketplace"]["name"],
        structure=_structure_text(ctx["marketplace"]),
        glossary=_glossary_text(product, extraction, ctx["country"]["language"]),
        # 이미지는 다시 보내지 않고 ①의 분석 결과(텍스트)만 넘긴다 → 이미지 토큰 비용을 한 번만 낸다
        images=_dump([i.model_dump() for i in extraction.images]) if extraction.images else "(이미지 없음)",
    )
    return llm.call_structured(_system(), prompt, GeneratedPage)


# ── 단계 ③-0 빠진 이미지 지시서 채우기 ───────────────────────
def missing_guide_ids(page: GeneratedPage, extraction: Extraction) -> list[str]:
    """이미지 분석에는 있는데 지시서가 없는 기존 이미지 ID(생성 때 AI 가 일부 이미지를 건너뛰는 경우가 있다)."""
    have = {g.image_id for g in page.image_guides}
    return [i.image_id for i in extraction.images if i.image_id not in have]


def complete_guides(
    product: ProductInput, extraction: Extraction, page: GeneratedPage, missing: list[str],
) -> tuple[Revision, dict | None]:
    """지시서가 빠진 이미지의 지시서만 만들게 한다(이미지는 보내지 않고 ①의 분석 결과만 넘긴다)."""
    ctx = context_for(product.country, product.marketplace, product.category)
    rules = [r for r in ctx["risk_rules"] if r["target"] == "localized"]
    prompt = _render(
        "guides",
        language_name=ctx["country"]["language_name"],
        images=_dump([i.model_dump() for i in extraction.images if i.image_id in missing]),
        image_guides=_dump([g.model_dump() for g in page.image_guides]) if page.image_guides else "(없음)",
        items=_dump([{"id": i.id, "section": i.section, "localized": i.localized} for i in page.items]),
        marketplace_name=ctx["marketplace"]["name"],
        structure=_structure_text(ctx["marketplace"]),
        glossary=_glossary_text(product, extraction, ctx["country"]["language"]),
        context=_context_text(product),
        risk_rules=_dump(rules),
        facts=_dump([f.model_dump() for f in extraction.facts]),
    )
    return llm.call_structured(_system(), prompt, Revision)


# ── 단계 ③-1 현지어 다듬기: 현지 카피라이터 시각으로 전체 문구를 손질 ──
def polish(product: ProductInput, extraction: Extraction, page: GeneratedPage) -> tuple[Revision, dict | None]:
    """번역투·경어·쇼핑몰 관행을 고친다. 사실·숫자는 바꾸지 않게 하고, 결과는 다시 코드 검수를 거친다(core/refine.py)."""
    ctx = context_for(product.country, product.marketplace, product.category)
    rules = [r for r in ctx["risk_rules"] if r["target"] == "localized"]
    guides = [g.model_dump() for g in page.image_guides if g.text_replacements]
    prompt = _render(
        "polish",
        marketplace_name=ctx["marketplace"]["name"],
        language_name=ctx["country"]["language_name"],
        glossary=_glossary_text(product, extraction, ctx["country"]["language"]),
        items=_dump([i.model_dump() for i in page.items]),
        image_guides=_dump(guides) if guides else "(없음)",
        context=_context_text(product),
        risk_rules=_dump(rules),
        product=_product_text(product),
        facts=_dump([f.model_dump() for f in extraction.facts]),
    )
    return llm.call_structured(_system(), prompt, Revision)


# ── 단계 ③-2 자기검수: 검수에 걸린 항목만 다시 쓰기 ─────────────
def revise(
    product: ProductInput, extraction: Extraction, page: GeneratedPage, flags: list[ReviewFlag],
) -> tuple[Revision, dict | None]:
    """검수에 걸린 문구·이미지 지시서와 그 표시만 보내 다시 쓰게 한다(이미지는 보내지 않는다).

    생성 호출보다 훨씬 짧은 요청이다. 데모 모드에서는 호출하지 않는다(core/refine.py 가 건너뛴다).
    """
    ctx = context_for(product.country, product.marketplace, product.category)
    by_id: dict[str, list[dict]] = {}
    for f in flags:
        by_id.setdefault(f.item_id, []).append(f.model_dump())
    items = [{**i.model_dump(), "검수_표시": by_id[i.id]} for i in page.items if i.id in by_id]
    guides = [{**g.model_dump(), "검수_표시": by_id[g.image_id]} for g in page.image_guides if g.image_id in by_id]
    rules = [r for r in ctx["risk_rules"] if r["target"] == "localized"]
    prompt = _render(
        "revise",
        language_name=ctx["country"]["language_name"],
        items=_dump(items) if items else "(없음)",
        image_guides=_dump(guides) if guides else "(없음)",
        context=_context_text(product),
        risk_rules=_dump(rules),
        facts=_dump([f.model_dump() for f in extraction.facts]),
    )
    return llm.call_structured(_system(), prompt, Revision)


# ── 이미지 속 문구 위치 찾기(자동 교체용) ─────────────────────
def locate(media: list[MediaItem], targets: dict[str, list[str]], mode: str) -> tuple[LocateResult, dict | None]:
    """targets = {이미지 ID: [찾을 한국어 문구…]}. 해당 이미지만 다시 보낸다(이미지 토큰 비용 발생).

    데모 모드는 demo/text_boxes.json(데모 이미지를 그릴 때 기록한 정확한 위치)을 쓴다.
    """
    if mode == "demo":
        return load_demo_boxes(media, targets), None
    content = []
    for item in media:
        if item.id not in targets:
            continue
        content.append({"type": "text", "text": f"[이미지 {item.id}] {item.width}×{item.height}px"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": item.b64()}})
    content.append({"type": "text", "text": _render("locate", targets=_dump(targets))})
    return llm.call_structured(_system(), content, LocateResult)


def load_demo_boxes(media: list[MediaItem], targets: dict[str, list[str]]) -> LocateResult:
    """데모 이미지의 전체 좌표 글자 위치를 조각(I1 …) 좌표로 옮기고 0~1000 비율로 바꾼다."""
    from core.media import open_image, slice_bounds

    raw = json.loads((DEMO_DIR / "text_boxes.json").read_text(encoding="utf-8"))
    img = open_image((DEMO_DIR / "detail_page.jpg").read_bytes())
    bounds = slice_bounds(img)
    by_id = {m.id: m for m in media}
    boxes = []
    for n, (top, bottom) in enumerate(zip(bounds, bounds[1:]), 1):
        item = by_id.get(f"I{n}")
        if item is None or item.id not in targets:
            continue
        for b in raw:
            x0, y0, x1, y1 = b["box"]
            if y0 < top or y1 > bottom:
                continue
            boxes.append(TextBox(
                image_id=item.id, text_ko=b["text"],
                x0=round(x0 / img.width * 1000), y0=round((y0 - top) / (bottom - top) * 1000),
                x1=round(x1 / img.width * 1000), y1=round((y1 - top) / (bottom - top) * 1000),
            ))
    return LocateResult(boxes=boxes, notes=[])


def save_as_demo(name: str, data) -> None:
    """실제 API 결과를 데모용 파일로 저장할 때 쓴다(개발용)."""
    (DEMO_DIR / f"{name}.json").write_text(
        json.dumps(data.model_dump(), ensure_ascii=False, indent=2), encoding="utf-8",
    )

"""config/ 폴더의 YAML 설정을 읽는다.

국가·쇼핑몰·카테고리·전략·위험 표현 규칙을 코드가 아닌 파일로 관리한다.
새 국가나 쇼핑몰은 해당 폴더에 YAML 파일을 하나 추가하면 된다.
"""
from functools import lru_cache
from pathlib import Path

import yaml

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
KINDS = ("countries", "marketplaces", "categories", "strategies", "risk_rules", "glossary")


@lru_cache
def load_all() -> dict[str, dict[str, dict]]:
    """{종류: {id: 설정}} 형태로 모든 설정을 읽는다."""
    result: dict[str, dict[str, dict]] = {}
    for kind in KINDS:
        items = {}
        for path in sorted((CONFIG_DIR / kind).glob("*.yaml")):
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            if data["id"] in items:
                raise ValueError(f"설정 id 중복: {kind}/{data['id']}")
            items[data["id"]] = data
        result[kind] = items
    return result


def marketplaces_for(country_id: str) -> dict[str, dict]:
    return {k: v for k, v in load_all()["marketplaces"].items() if v["country"] == country_id}


def risk_rules_for(country_id: str, category_id: str) -> list[dict]:
    """국가·카테고리에 해당하는 위험 표현 규칙 목록.

    'any' 는 모든 국가/카테고리에 적용한다는 뜻이다.
    각 규칙에는 검사 대상(target: localized 또는 original)과 규칙 묶음 이름(ruleset)을 붙인다.
    """
    rules = []
    for ruleset in load_all()["risk_rules"].values():
        applies = ruleset["applies_to"]
        if applies["country"] in ("any", country_id) and applies["category"] in ("any", category_id):
            for rule in ruleset["rules"]:
                rules.append({**rule, "target": ruleset.get("target", "localized"), "ruleset": ruleset["name"]})
    return rules


# 쇼핑몰 설정에 page_structure 가 없을 때 쓰는 기본 뼈대(세로 상세 이미지 중심의 아시아 쇼핑몰 구성).
DEFAULT_SECTIONS = [
    {"section": "상품명", "count": 1},
    {"section": "핵심 소구점", "count": "3+"},
    {"section": "상품 요약", "count": 1},
    {"section": "상세 설명", "count": "1+"},
    {"section": "사용법", "count": "1+"},
    {"section": "제품 사양", "count": 1},
    {"section": "FAQ", "count": "3+"},
    {"section": "이미지 문구", "count": "2+", "note": "입력 이미지가 없을 때만. 이미지가 있으면 대신 image_guides 를 만든다"},
    {"section": "검색 키워드", "count": 1},
    {"section": "CTA", "count": 1},
]


def parse_count(count) -> tuple[int, int | None]:
    """'5' → (5, 5), '3+' → (3, None), '3-5' → (3, 5). 비어 있으면 (0, None)."""
    text = str(count or "").strip()
    if not text:
        return 0, None
    if text.endswith("+"):
        return int(text[:-1]), None
    if "-" in text:
        low, high = text.split("-", 1)
        return int(low), int(high)
    return int(text), int(text)


def page_structure(marketplace: dict) -> dict:
    """쇼핑몰의 출력 뼈대. {"sections": [...], "images": {...}, "verified": bool, "source": str}."""
    structure = marketplace.get("page_structure") or {}
    return {
        "sections": structure.get("sections") or DEFAULT_SECTIONS,
        "images": structure.get("images") or {},
        "verified": bool(structure.get("verified")),
        "source": structure.get("source", "") or "기본 뼈대(쇼핑몰 설정에 page_structure 없음)",
    }


def section_names(marketplace: dict) -> list[str]:
    return [s["section"] for s in page_structure(marketplace)["sections"]]


def glossary_terms(texts: list[str]) -> list[dict]:
    """config/glossary 의 용어 가운데 입력 자료(texts)에 한국어 표기나 별칭이 등장하는 것만."""
    haystack = "\n".join(texts)
    found = []
    for book in load_all().get("glossary", {}).values():
        for term in book.get("terms", []):
            names = [term["ko"], *term.get("aliases", [])]
            if any(n and n in haystack for n in names):
                found.append(term)
    return found


def context_for(country_id: str, marketplace_id: str, category_id: str) -> dict:
    """AI 프롬프트에 넣을 설정 묶음."""
    cfg = load_all()
    return {
        "country": cfg["countries"][country_id],
        # design(디자인 조립용 문법)은 코드만 쓰므로 프롬프트에 넣지 않는다
        "marketplace": {k: v for k, v in cfg["marketplaces"][marketplace_id].items() if k != "design"},
        "category": cfg["categories"][category_id],
        "strategies": list(cfg["strategies"].values()),
        "risk_rules": risk_rules_for(country_id, category_id),
    }

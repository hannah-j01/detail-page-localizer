"""상세페이지 현지화 도우미 — Streamlit 화면.

실행: .venv\\Scripts\\streamlit run app.py
흐름: ① 입력(텍스트·이미지·PDF·URL) → ② 추출 확인 → ③ 전략 선택 → ④ 생성 결과 검수 → ⑤ 내보내기
"""
import os
import re
import time

import streamlit as st
from dotenv import load_dotenv

from core import cards, design, fonts, llm, media, overlay, pipeline, preflight, refine, url_import
from core.compare import compare_rows
from core.config_loader import load_all, marketplaces_for, page_structure, risk_rules_for
from core.edits import COL_BACK, COL_LOCALIZED, COL_ORIGINAL, apply_guide_edits, is_edited, table_rows, with_guides
from core.export import INCLUDED, compute_metrics, final_texts, to_json, to_markdown, to_zip
from core.preview import final_guides, final_images, render_preview
from core.review import ORIGINAL_ITEM_ID, format_limits, full_review, text_length
from core.schemas import FIELD_LABELS, Prefill, ProductInput

load_dotenv()
st.set_page_config(page_title="상세페이지 현지화 도우미", page_icon="🌏", layout="wide")

CFG = load_all()
DEMO_PRODUCT_PHOTO = pipeline.DEMO_DIR / "product.jpg"      # 데모 모드의 디자인 상세페이지에 넣는 예시 제품 그림
STEPS = ["① 상품 정보 입력", "② 추출 결과 확인", "③ 마케팅 전략 선택", "④ 생성 결과 검수", "⑤ 내보내기"]
STAGES = ["extraction", "strategy", "page"]           # 단계별 결과가 저장되는 session_state 키
INPUT_KEYS = ["product", "media", "url_page", "url_images", "url_skipped", "up_images", "up_pdf", "url_input", "one_click", "prefill"]
SEVERITY_ICON = {"높음": "🔴", "중간": "🟠", "낮음": "🟡"}
REQUIRED = ["name", "features", "description_ko", "target_customer", "goal"]
OPTIONAL = ["price", "specs", "reviews", "certifications", "brand_tone", "competitors", "sales_data", "page_text"]
LONG_FIELDS = {"features", "description_ko", "specs", "reviews", "certifications", "brand_tone", "competitors", "sales_data", "page_text"}
ss = st.session_state


# ── 공통 도구 ────────────────────────────────────────────────
def get_secret(name: str, default: str = "") -> str:
    """환경 변수(.env) → Streamlit secrets 순서로 읽는다. 키를 코드에 쓰지 않기 위함."""
    value = os.environ.get(name)
    if value:
        return value
    try:
        value = st.secrets.get(name, default)
    except Exception:  # secrets 파일이 없으면 오류가 난다
        return default
    if value:
        os.environ[name] = str(value)   # anthropic SDK 가 환경 변수에서 키를 읽도록
    return str(value)


def reset_from(stage: str) -> None:
    """해당 단계와 그 뒤 단계의 결과를 지운다(입력을 바꾸면 이후 결과는 무효)."""
    for key in STAGES[STAGES.index(stage):] + ["auto_accepted", "refine_log", "auto_images", "locate_notes", "new_cards", "card_error"]:
        ss.pop(key, None)
    for key in [k for k in ss.keys() if k.startswith(("dec_", "txt_", "gdec_", "gedit_", "ginst_", "gkeep_", "gord_", "gimg_", "gjpeg_", "guse_"))]:
        del ss[key]
    ss.pop("kept_uploads", None)
    if stage != "page":                 # 추출·전략이 바뀌면 다른 쇼핑몰용 결과도 무효
        for key in ("workspaces", "ws_budget", "ws_targets", "ws_choice"):
            ss.pop(key, None)


def reset_all() -> None:
    reset_from("extraction")
    for key in INPUT_KEYS + [k for k in ss.keys() if k.startswith("urlimg_")]:
        ss.pop(key, None)


def run_ai(label: str, fn, *args, mode: str):
    """AI 단계를 실행한다. 실제 호출이면 횟수 제한과 비용 기록을 처리한다."""
    if mode == "live":
        limit = call_limit()
        if ss.get("live_calls", 0) >= limit:
            st.error(f"이 세션의 AI 호출 한도({limit}회)에 도달했습니다. 비용 보호를 위한 제한입니다.")
            return None
    with st.spinner(label):
        try:
            result, usage = fn(*args, mode)
        except llm.LLMError as e:
            st.error(str(e))
            return None
    usages = [u for u in (usage if isinstance(usage, list) else [usage]) if u]   # 자기검수는 호출이 여러 번이다
    if usages:
        ss.live_calls = ss.get("live_calls", 0) + len(usages)
        ss.setdefault("usages", []).extend(usages)
    return result


# ── 단계 실행(버튼과 원클릭이 함께 쓴다) ─────────────────────
def do_strategy(mode: str) -> bool:
    reset_from("strategy")
    result = run_ai("전략을 추천하는 중입니다…", pipeline.recommend, ss.product, ss.extraction, mode=mode)
    if result:
        ss.strategy = result
    return bool(result)


def do_generate(chosen: list, mode: str) -> bool:
    reset_from("page")
    ss.chosen_ids = [s.strategy_id for s in chosen]
    result = run_ai("상세페이지를 만들고 → 현지 카피라이터 시각으로 다듬고 → 검수에 걸린 문구를 AI 가 스스로 고치는 중입니다… (3~6분 걸릴 수 있습니다)",
                    refine.generate_with_review, ss.product, ss.extraction, chosen, mode=mode)
    if result:
        ss.page = result.page
        ss.refine_log = result
    return bool(result)


def do_auto_images(mode: str) -> bool:
    """이미지 속 한국어 문구 자동 교체. 대상 이미지가 없으면 조용히 건너뛴다."""
    page = ss.page
    guides = overlay.eligible(current_page(page).image_guides, set(media_by_id()))
    if not guides:
        return True
    targets = {g.image_id: [r.original_ko for r in g.text_replacements if r.original_ko] for g in guides}
    located = run_ai("이미지에서 글자 위치를 찾고 현지어로 다시 그리는 중입니다…", pipeline.locate, ss.media, targets, mode=mode)
    if not located:
        return False
    try:
        ss.auto_images = overlay.overlay_all(ss.media, guides, located.boxes, page.language)
        ss.locate_notes = located.notes
    except fonts.FontError as e:
        st.error(str(e))
        return False
    return True


def run_one_click(mode: str) -> None:
    """원클릭: 추출이 끝난 상태에서 전략 전부 채택 → 생성·다듬기·자기검수 → 이미지 문구 자동 교체까지 멈추지 않고 진행한다.

    중간에 실패하면(호출 한도, 네트워크) 거기까지의 결과만 남고, 사용자는 해당 단계 버튼으로 이어서 할 수 있다.
    """
    if not do_strategy(mode):
        return
    if not do_generate(ss.strategy.strategies, mode):
        return
    do_auto_images(mode)


def collect_decisions(page) -> dict:
    decisions = {}
    for item in page.items:
        text = ss.get(f"txt_{item.id}", item.localized)
        status = ss.get(f"dec_{item.id}", "미검토")
        if status == "수락" and text.strip() != item.localized.strip():
            status = "편집"
        decisions[item.id] = {"status": status, "text": text}
    return decisions


def edited_guide(g):
    """화면에서 고친 내용(표 편집 변경분, 지시 문장)을 반영한 지시서."""
    instructions = ss.get(f"ginst_{g.image_id}")
    keep = ss.get(f"gkeep_{g.image_id}")
    return apply_guide_edits(
        g, ss.get(f"gedit_{g.image_id}"),
        None if instructions in (None, "\n".join(g.edit_instructions)) else instructions,
        None if keep in (None, "\n".join(g.keep_unchanged)) else keep,
    )


def current_page(page):
    """AI 결과에 사용자의 이미지 지시서 수정을 반영한 페이지(검수·내보내기에 사용)."""
    return with_guides(page, [edited_guide(g) for g in page.image_guides])


def collect_guide_decisions(page) -> dict:
    decisions = {}
    for g in page.image_guides:
        status = ss.get(f"gdec_{g.image_id}", "미검토")
        if status == "수락" and is_edited(g, edited_guide(g)):
            status = "편집"
        decisions[g.image_id] = status
    return decisions


def media_by_id() -> dict:
    return {m.id: m for m in ss.get("media", [])}


def new_card(g) -> bytes | None:
    """'새로 추가' 지시서를 카드 템플릿으로 그린 이미지(지시서를 고치면 다시 그림). 글꼴이 없으면 None."""
    if g.action != cards.NEW_ACTION:
        return None
    key = g.model_dump_json()
    cache = ss.setdefault("new_cards", {})
    if cache.get(g.image_id, (None, None))[0] != key:
        try:
            jpeg = cards.render_card(g, ss.page.language) if any(r.localized.strip() for r in g.text_replacements) else None
        except fonts.FontError as e:
            ss.card_error = str(e)
            jpeg = None
        cache[g.image_id] = (key, jpeg)
    return cache[g.image_id][1]


def image_overrides(page) -> tuple[dict, dict, set, set]:
    """미리보기·내보내기에 쓸 (이미지 ID → JPEG, 이미지 ID → 순서, 교체 이미지를 올린 ID, 자동 생성 카드 ID).

    page 는 사용자의 지시서 수정이 반영된 것이어야 한다(current_page).
    """
    images = {m.id: m.jpeg for m in ss.get("media", [])}
    order, replaced, generated = {}, set(), set()
    for g in page.image_guides:
        if f"gord_{g.image_id}" in ss:
            order[g.image_id] = int(ss[f"gord_{g.image_id}"])
        uploaded = ss.get(f"gimg_{g.image_id}")
        if uploaded is None:                 # 직접 올린 이미지가 없으면 자동 교체 결과 → 자동 생성 카드 순으로 쓴다
            auto = ss.get("auto_images", {}).get(g.image_id)
            if g.image_id in ss.get("kept_uploads", {}):     # 쇼핑몰 전환 전에 올려 둔 교체 이미지
                images[g.image_id] = ss.kept_uploads[g.image_id]
                replaced.add(g.image_id)
            elif auto is not None and auto.jpeg and ss.get(f"guse_{g.image_id}", True):
                images[g.image_id] = auto.jpeg
                replaced.add(g.image_id)
            elif g.image_id not in images and ss.get(f"guse_{g.image_id}", True):
                card = new_card(g)
                if card:
                    images[g.image_id] = card
                    generated.add(g.image_id)
            continue
        cached = ss.get(f"gjpeg_{g.image_id}")
        if not cached or cached[0] != uploaded.file_id:
            try:
                cached = (uploaded.file_id, media.to_jpeg(uploaded.getvalue()))
            except media.MediaError:
                continue                     # 카드에서 오류를 보여 준다
            ss[f"gjpeg_{g.image_id}"] = cached
        images[g.image_id] = cached[1]
        replaced.add(g.image_id)
    return images, order, replaced, generated


def main_image_warning(page, guide_decisions: dict, include_unreviewed: bool) -> None:
    """쇼핑몰이 메인 이미지 흰 배경을 요구하면 1번 이미지를 재서 경고한다(④·⑤ 공용)."""
    images, order, _, _ = image_overrides(page)
    guides = final_guides(page, guide_decisions, include_unreviewed, order)
    first = next((g for g in guides if g.image_id in images), None)
    report = preflight.main_image_report(CFG["marketplaces"][ss.product.marketplace], first.image_id if first else None,
                                         images.get(first.image_id) if first else None)
    if report:
        st.warning("🖼 " + report)


def flag_line(f) -> str:
    return f"{SEVERITY_ICON[f.severity]} **[{f.source}]** `{f.expression}` — {f.risk}  \n→ {f.suggestion}"


# ── 사이드바 ─────────────────────────────────────────────────
def sidebar() -> str:
    st.sidebar.title("🌏 상세페이지 현지화 도우미")
    st.sidebar.caption("한국 상품 정보와 기존 상세페이지(이미지·PDF·URL)를 해외 쇼핑몰용 상세페이지 초안으로 바꾸고, 근거와 위험 표현을 함께 검수합니다.")

    mode = "demo"
    get_secret("CLAUDE_MODEL")   # Streamlit secrets 에 적은 모델명을 환경 변수로 옮겨 llm.current_model() 이 읽게 한다
    if get_secret("ANTHROPIC_API_KEY"):
        choice = st.sidebar.radio("실행 모드", ["데모 (저장된 결과)", "실제 AI 호출"])
        if choice == "실제 AI 호출":
            password = get_secret("APP_PASSWORD")
            if password and st.sidebar.text_input("접근 비밀번호", type="password") != password:
                st.sidebar.warning("비밀번호를 입력해야 실제 AI를 사용할 수 있습니다. 지금은 데모 모드입니다.")
            else:
                mode = "live"
    else:
        st.sidebar.info("데모 모드로 실행 중입니다. 미리 만들어 둔 결과를 보여 주므로 비용이 들지 않습니다.")

    if ss.get("active_mode") != mode:      # 모드가 바뀌면 처음부터 다시
        reset_all()
        ss.active_mode = mode

    if mode == "live":
        limit = call_limit()
        st.sidebar.caption(
            f"모델: `{llm.current_model()}` · AI 호출 {ss.get('live_calls', 0)}/{limit}회 · "
            f"현지어 다듬기 {'켬' if refine.polish_enabled() else '끔'} · 자기검수 최대 {refine.refine_rounds()}회"
        )
        costs = [u["cost_usd"] for u in ss.get("usages", []) if u.get("cost_usd") is not None]
        if costs:
            st.sidebar.caption(f"이번 세션 예상 비용: ${sum(costs):.3f}")

    st.sidebar.divider()
    done = {0: "extraction" in ss, 1: "strategy" in ss, 2: "page" in ss, 3: "page" in ss, 4: False}
    for i, name in enumerate(STEPS):
        st.sidebar.markdown(f"{'✅' if done[i] else '⬜'} {name}")

    st.sidebar.divider()
    if st.sidebar.button("처음부터 다시"):
        reset_all()
        st.rerun()
    st.sidebar.caption(
        "데모 상품 '결담(GYEOLDAM)'은 가상 브랜드입니다. 데모 결과는 실제 API 호출 결과가 아니라, "
        "같은 프롬프트 규칙으로 미리 작성해 둔 예시입니다. 위험 표현 검수는 법률 검토를 대신하지 않습니다."
    )
    return mode


# ── ① 상품 정보 입력: 상세페이지 자료 ─────────────────────────
def url_section() -> None:
    st.caption(
        "셀러 본인이 운영하는 상품 페이지 주소를 넣으세요. 자사몰(카페24·아임웹 등)은 대부분 가져올 수 있지만, "
        "쿠팡·네이버 스마트스토어처럼 자동 접속을 막거나 자바스크립트로 화면을 그리는 쇼핑몰은 가져올 수 없습니다."
    )
    c1, c2 = st.columns([5, 1])
    url = c1.text_input("상세페이지 URL", key="url_input", placeholder="https://", label_visibility="collapsed")
    if c2.button("가져오기", disabled=not url.strip()):
        with st.spinner("페이지와 상세 이미지를 가져오는 중입니다…"):
            try:
                page = url_import.import_page(url)
                images, skipped = url_import.fetch_images(page.image_urls)
            except url_import.UrlImportError as e:
                st.error(str(e))
                return
        for key in [k for k in ss.keys() if k.startswith("urlimg_")]:
            del ss[key]
        ss.url_page, ss.url_images, ss.url_skipped = page, images, skipped
        for i in range(len(images)):
            ss[f"urlimg_{i}"] = True

    page = ss.get("url_page")
    if not page:
        return
    st.success(
        f"'{page.title or page.url}'에서 텍스트 {len(page.text):,}자, 상세 이미지 {len(ss.url_images)}장을 가져왔습니다"
        f" (작은 아이콘·중복·실패 {ss.url_skipped}개 제외). 텍스트는 아래 'URL 에서 가져온 페이지 텍스트' 칸에 들어갑니다."
    )
    for warning in page.warnings:
        st.warning(warning)
    if ss.url_images:
        st.caption("분석에 포함할 이미지를 고르세요. 배너·다른 상품 이미지를 빼면 정확도가 오르고 비용이 줄어듭니다.")
        cols = st.columns(4)
        for i, img in enumerate(ss.url_images):
            with cols[i % 4]:
                st.image(img.data, width="stretch")
                st.checkbox(f"포함 ({img.width}×{img.height})", key=f"urlimg_{i}")


def media_section(mode: str) -> None:
    st.subheader("기존 상세페이지 자료 (선택)")
    if mode == "demo":
        st.info(
            "데모에서는 가상 브랜드의 상세페이지 이미지 1장(세로 5,200px)을 씁니다. "
            "글자가 잘리지 않도록 빈 줄을 찾아 여러 조각으로 나눈 뒤 분석합니다."
        )
        st.image(str(pipeline.DEMO_DIR / "detail_page.jpg"), width=220, caption="데모 상세페이지(가상 브랜드)")
        return
    tab_img, tab_pdf, tab_url = st.tabs(["이미지 업로드", "PDF 업로드", "URL로 가져오기"])
    with tab_img:
        st.file_uploader("상품 사진·상세페이지 이미지 (여러 장 가능)", type=["jpg", "jpeg", "png", "webp", "gif"],
                         accept_multiple_files=True, key="up_images")
        st.caption("세로로 긴 상세페이지 이미지도 그대로 올리면 됩니다. 글자 사이 빈 줄에서 자동으로 나눕니다.")
    with tab_pdf:
        st.file_uploader(f"상세페이지 PDF ({media.MAX_PDF_PAGES}쪽 이하)", type=["pdf"], key="up_pdf")
        st.caption("URL로 가져올 수 없는 쇼핑몰은 브라우저에서 Ctrl+P → 'PDF로 저장'으로 만든 파일을 올리세요.")
    with tab_url:
        url_section()


def prefill_section(mode: str) -> None:
    """올린 자료로 ①의 필수·선택 칸을 AI 가 먼저 채운다(실제 AI 모드, 호출 1회)."""
    has_media = bool(ss.get("up_images") or ss.get("up_pdf") or any(ss.get(f"urlimg_{i}") for i in range(len(ss.get("url_images", [])))))
    has_text = bool(ss.get("url_page") and ss.url_page.text.strip())
    c1, c2 = st.columns([2, 3])
    label = "올린 자료로 입력칸 먼저 채우기 (AI 1회)"
    if c1.button(label, disabled=mode == "demo" or not (has_media or has_text),
                 help="이미지·PDF·URL 텍스트만 보고 상품명·특징·설명·성분·후기 칸의 초안을 채웁니다. 채운 뒤 확인하고 고치세요."):
        with st.spinner("이미지를 준비하는 중입니다…"):
            items = collect_media(mode)
        if items is not None:
            page_text = ss.url_page.text if ss.get("url_page") else ""
            result = run_ai("자료를 읽고 입력칸을 채우는 중입니다…", pipeline.prefill, items, page_text, ss.get("prefill_category", "skincare"), mode=mode)
            if result:
                ss.prefill = result
                st.rerun()
    if mode == "demo":
        c2.caption("데모 모드에서는 예시 상품 정보가 이미 채워져 있습니다. 실제 AI 모드에서 자료를 올리면 이 버튼으로 입력칸을 먼저 채울 수 있습니다.")
    elif not (has_media or has_text):
        c2.caption("위에 이미지·PDF 를 올리거나 URL 을 가져오면 버튼이 켜집니다. 자료 없이 시작하려면 아래 칸을 직접 채우세요.")
    prefill = ss.get("prefill")
    if prefill:
        filled = [FIELD_LABELS[k] for k in Prefill.model_fields if k != "notes" and getattr(prefill, k).strip()]
        c2.success("자료에서 읽어 채운 칸: " + ", ".join(filled) + ". '(추정)' 표시와 빈칸은 확인해 주세요.")
        for note in prefill.notes:
            c2.caption(f"ℹ {note}")


def collect_media(mode: str) -> list | None:
    """업로드·PDF·URL 이미지를 모아 조각낸다. 오류가 있으면 화면에 알리고 None."""
    if mode == "demo":
        return pipeline.load_demo_media()
    try:
        sources = [(f.name, media.open_image(f.getvalue())) for f in ss.get("up_images") or []]
        pdf = ss.get("up_pdf")
        if pdf:
            sources += [(f"{pdf.name} {n}쪽", img) for n, img in enumerate(media.pdf_to_images(pdf.getvalue()), 1)]
        sources += [(f"URL 이미지 {i + 1}", media.open_image(img.data))
                    for i, img in enumerate(ss.get("url_images", [])) if ss.get(f"urlimg_{i}")]
        return media.build_media(sources)
    except media.MediaError as e:
        st.error(str(e))
        return None


# ── ① 상품 정보 입력 ─────────────────────────────────────────
def step_input(mode: str) -> None:
    st.header(STEPS[0])
    demo = mode == "demo"
    if demo:
        st.info("데모 모드에서는 예시 상품으로 전체 흐름을 체험할 수 있습니다. 입력 칸은 수정할 수 없습니다.")
    base = ss.get("product") or pipeline.load_demo_input()
    if ss.get("url_page") and not demo:
        base = base.model_copy(update={"page_text": ss.url_page.text, "source_url": ss.url_page.url})
    if ss.get("prefill") and not demo:          # AI 가 자료에서 읽어 채운 칸(비어 있지 않은 것만)
        base = base.model_copy(update={k: v for k, v in ss.prefill.model_dump().items() if k != "notes" and str(v).strip()})

    c1, c2, c3 = st.columns(3)
    countries = list(CFG["countries"])
    country = c1.selectbox(
        "판매 대상 국가 *", countries, index=countries.index(base.country),
        format_func=lambda k: CFG["countries"][k]["name"], disabled=demo,
    )
    markets = list(marketplaces_for(country))
    marketplace = c2.selectbox(
        "판매할 쇼핑몰 *", markets, index=markets.index(base.marketplace) if base.marketplace in markets else 0,
        format_func=lambda k: CFG["marketplaces"][k]["name"], disabled=demo,
    )
    categories = list(CFG["categories"])
    category = c3.selectbox(
        "상품 카테고리 *", categories, index=categories.index(base.category),
        format_func=lambda k: CFG["categories"][k]["name"], disabled=demo,
    )

    media_section(mode)
    ss.prefill_category = category
    prefill_section(mode)

    with st.form("input_form"):
        values = {}
        st.markdown("**필수 정보**")
        for field in REQUIRED:
            widget = st.text_area if field in LONG_FIELDS else st.text_input
            values[field] = widget(f"{FIELD_LABELS[field]} *", getattr(base, field), disabled=demo)
        with st.expander("선택 정보 (입력할수록 결과가 정확해집니다)", expanded=demo):
            for field in OPTIONAL:
                widget = st.text_area if field in LONG_FIELDS else st.text_input
                values[field] = widget(FIELD_LABELS[field], getattr(base, field), disabled=demo)
        b1, b2 = st.columns([1, 1])
        one_click = b1.form_submit_button("한 번에 끝내기 (분석 → 전략 → 생성 → 검수)", type="primary",
                                          help="추천 전략을 모두 채택하고, 생성·현지어 다듬기·자기검수·이미지 문구 자동 교체까지 멈추지 않고 진행합니다. "
                                               "끝나면 검수가 필요한 항목만 보여 줍니다.")
        stepwise = b2.form_submit_button("단계별로 진행 (분석부터)",
                                         help="추출 결과를 확인하고 질문에 답한 뒤, 전략을 직접 고르고 생성합니다.")

    if not (one_click or stepwise):
        return
    missing = [FIELD_LABELS[f] for f in REQUIRED if not values[f].strip()]
    if missing:
        st.error("필수 정보를 입력하세요: " + ", ".join(missing))
        return
    with st.spinner("이미지를 준비하는 중입니다…"):
        items = collect_media(mode)
    if items is None:
        return
    product = ProductInput(country=country, marketplace=marketplace, category=category,
                           source_url=base.source_url, **values)
    reset_from("extraction")
    ss.product, ss.media = product, items
    ss.started_at = time.time()
    ss.one_click = bool(one_click)
    label = f"상품 정보와 이미지 {len(items)}조각을 분석하는 중입니다…" if items else "상품 정보를 분석하는 중입니다…"
    result = run_ai(label, pipeline.extract, product, items, mode=mode)
    if result:
        ss.extraction = result
        if one_click:
            run_one_click(mode)


# ── ② 추출 결과 확인 ─────────────────────────────────────────
def step_extraction(mode: str) -> None:
    ex = ss.extraction
    st.header(STEPS[1])
    st.write(ex.product_summary)

    st.subheader("확인된 사실")
    st.caption("입력에서 직접 확인된 내용만 담았습니다. ⚠ 표시는 증빙 자료가 없어 상세페이지 근거로 쓰지 않는 주장입니다.")
    st.dataframe(
        [{"ID": f.id, "유형": f.type, "내용": f.content, "출처": f.source,
          "증빙": "⚠ 증빙 필요" if f.needs_evidence else ""} for f in ex.facts],
        hide_index=True, width="stretch",
    )

    if ex.images:
        thumbs = media_by_id()
        tokens = sum(m.est_tokens for m in ss.get("media", []))
        with st.expander(f"이미지 분석 ({len(ex.images)}조각 · 이미지 입력 약 {tokens:,} 토큰)", expanded=True):
            for a in ex.images:
                c1, c2 = st.columns([1, 3])
                if a.image_id in thumbs:
                    c1.image(thumbs[a.image_id].jpeg, caption=f"{a.image_id} · {thumbs[a.image_id].label}")
                c2.markdown(f"**{a.image_id} · {a.role}** — {a.key_message}")
                c2.markdown("**이미지 속 문구** " + " / ".join(f"`{t}`" for t in a.texts_ko))
                c2.caption(f"시각 요소: {a.visual_elements}")
                for issue in a.issues:
                    c2.markdown(f"⚠ {issue}")
                st.divider()

    st.subheader(f"추가로 확인이 필요한 정보 ({len(ex.questions)}건)")
    for q in ex.questions:
        st.markdown(f"{SEVERITY_ICON[q.priority]} **{q.id}. {q.question}**  \n{q.reason}")

    with st.expander("질문에 답하고 다시 분석하기"):
        extra = st.text_area("추가 정보", placeholder="예: Q1 전성분 — 정제수, 어성초추출물, …", disabled=mode == "demo")
        if mode == "demo":
            st.caption("데모 모드에서는 사용할 수 없습니다.")
        if st.button("보완해서 다시 분석", disabled=mode == "demo" or not extra.strip()):
            product = ss.product.model_copy(update={"specs": f"{ss.product.specs}\n[추가 정보]\n{extra}"})
            reset_from("extraction")
            ss.product = product
            result = run_ai("보완한 정보로 다시 분석하는 중입니다…", pipeline.extract, product, ss.get("media", []), mode=mode)
            if result:
                ss.extraction = result
                st.rerun()

    if st.button("마케팅 전략 추천 받기", type="primary"):
        do_strategy(mode)


# ── ③ 마케팅 전략 선택 ───────────────────────────────────────
def step_strategy(mode: str) -> None:
    sr, product, ex = ss.strategy, ss.product, ss.extraction
    st.header(STEPS[2])
    st.markdown(f"**포지셔닝 가설** — {sr.positioning}")

    with st.expander("이 추천에 사용된 국가·쇼핑몰 설정 (가설과 미확인 규칙 포함)"):
        country = CFG["countries"][product.country]
        market = CFG["marketplaces"][product.marketplace]
        st.markdown(f"**{country['name']} 소비자 가설**")
        for h in country["hypotheses"] + market["buyer_context"]:
            st.markdown(f"- {h['text']} {'' if h['verified'] else '`미검증 가설`'}")
        st.markdown(f"**{market['name']} 등록 형식**")
        for r in market["format_rules"]:
            limit = r.get("limit")
            auto = (f" · 한도 {limit['max_chars']}자 {'자동 적용' if r['verified'] else '초과 시 경고만(미확인)'}") if limit else ""
            st.markdown(f"- {r['rule']}: {r['value']} {'`확인됨`' if r['verified'] else '`미확인`'} · {r['source']}{auto}")
        structure = page_structure(market)
        st.markdown(f"**{market['name']} 출력 뼈대** {'`확인됨`' if structure['verified'] else '`미확인`'} · {structure['source']}")
        st.markdown("  \n".join(
            f"- {s['section']} × {s.get('count', 1)}" + (f" — {s['note']}" if s.get('note') else "") for s in structure["sections"]))
        if structure["images"]:
            st.markdown("**이미지 규격**  \n" + "  \n".join(f"- {k}: {v}" for k, v in structure["images"].items()))
        st.caption(f"설정 검토일: {market['reviewed_at']}")

    facts = {f.id: f for f in ex.facts}
    chosen = []
    for s in sorted(sr.strategies, key=lambda s: s.priority):
        name = CFG["strategies"].get(s.strategy_id, {}).get("name", s.strategy_id)
        with st.container(border=True):
            if st.checkbox(f"**{s.priority}. {s.title}** · {name}", value=True, key=f"strat_{s.strategy_id}"):
                chosen.append(s)
            st.markdown(f"**추천 이유** — {s.reason}")
            evidence = [f"`{fid}` {facts[fid].content}" if fid in facts else f"`{fid}` ⚠ 존재하지 않는 ID"
                        for fid in s.evidence_fact_ids]
            st.markdown("**근거 사실**  \n" + "  \n".join(evidence))
            c1, c2, c3, c4 = st.columns(4)
            c1.markdown("**적용 영역**  \n" + ", ".join(s.target_sections))
            c2.markdown(f"**예상 효과**  \n{s.expected_effect}")
            c3.markdown("**검증 지표**  \n" + ", ".join(s.metrics))
            c4.markdown("**추가 확인**  \n" + (", ".join(s.to_confirm) or "없음"))
    if sr.caveats:
        st.warning("**추천의 한계**\n\n" + "\n".join(f"- {c}" for c in sr.caveats))

    if mode == "demo":
        st.caption("데모 모드에서는 전략 선택과 관계없이 저장된 결과를 보여 줍니다.")
    if st.button("현지화 상세페이지 생성", type="primary", disabled=not chosen):
        do_generate(chosen, mode)


# ── 여러 쇼핑몰 작업 공간 ─────────────────────────────────────
# 한 상품(같은 추출 결과)으로 쇼핑몰마다 결과를 따로 만들고, 화면에는 한 번에 한 쇼핑몰만 올린다.
# 전환할 때 지금 쇼핑몰의 결과와 검수 결정을 통째로 보관하고(save), 고른 쇼핑몰의 것을 꺼낸다(load).
WORK_KEYS = ["product", "strategy", "chosen_ids", "page", "refine_log", "auto_accepted", "auto_images",
             "locate_notes", "new_cards", "card_error", "kept_uploads", "review_idx"]
SAVED_WIDGETS = ("dec_", "txt_", "gdec_", "gord_", "guse_")        # 값을 다시 넣을 수 있는 입력칸
ALL_WIDGETS = ("dec_", "txt_", "gdec_", "gedit_", "ginst_", "gkeep_", "gord_", "gimg_", "gjpeg_", "guse_")


def call_limit() -> int:
    """이 세션의 AI 호출 한도. 쇼핑몰을 추가로 만들 때마다 한 쇼핑몰 몫만큼 늘어난다."""
    return int(get_secret("LIVE_CALL_LIMIT", "9")) * ss.get("ws_budget", 1)


def save_workspace() -> None:
    """지금 화면의 쇼핑몰 결과를 보관한다. 표로 고친 이미지 지시서와 올린 교체 이미지는 결과에 합쳐 둔다
    (표 편집기와 파일 올리기 칸은 값을 다시 넣을 수 없어서, 전환 뒤에는 '고친 상태'가 새 기준이 된다)."""
    if "page" not in ss:
        return
    kept = dict(ss.get("kept_uploads", {}))
    for g in ss.page.image_guides:
        cached = ss.get(f"gjpeg_{g.image_id}")
        if ss.get(f"gimg_{g.image_id}") is not None and cached:
            kept[g.image_id] = cached[1]
    if kept:
        ss.kept_uploads = kept
    ss.page = current_page(ss.page)
    snapshot = {k: ss[k] for k in WORK_KEYS if k in ss}
    snapshot["widgets"] = {k: ss[k] for k in list(ss.keys()) if k.startswith(SAVED_WIDGETS)}
    ss.setdefault("workspaces", {})[ss.product.marketplace] = snapshot


def clear_workspace() -> None:
    for key in WORK_KEYS:
        if key not in ("product", "strategy", "chosen_ids"):
            ss.pop(key, None)
    for key in [k for k in ss.keys() if k.startswith(ALL_WIDGETS)]:
        del ss[key]


def load_workspace(marketplace_id: str) -> None:
    snapshot = ss.workspaces[marketplace_id]
    clear_workspace()
    for key, value in snapshot.items():
        if key != "widgets":
            ss[key] = value
    for key, value in snapshot["widgets"].items():
        ss[key] = value


def switch_workspace() -> None:
    """'지금 보는 쇼핑몰' 선택이 바뀌었을 때(입력칸이 그려지기 전에 실행된다)."""
    target = ss.get("ws_choice")
    if target and target != ss.product.marketplace and target in ss.get("workspaces", {}):
        save_workspace()
        load_workspace(target)


def generate_for(marketplace_id: str, base: dict, mode: str) -> bool:
    """같은 추출 결과로 다른 쇼핑몰용 결과를 만든다. 나라가 다르면 전략 추천부터 다시 한다."""
    target = CFG["marketplaces"][marketplace_id]
    clear_workspace()
    product = base["product"].model_copy(update={"marketplace": marketplace_id, "country": target["country"]})
    ss.product, ss.strategy = product, base["strategy"]
    ss.ws_budget = ss.get("ws_budget", 1) + 1
    if target["country"] != base["product"].country:
        strategy = run_ai(f"{target['name']}: 그 나라 고객에 맞는 전략을 다시 추천받는 중입니다…", pipeline.recommend, product, ss.extraction, mode=mode)
        if not strategy:
            return False
        ss.strategy, chosen = strategy, strategy.strategies
    else:
        picked = set(base.get("chosen_ids", []))
        chosen = [s for s in base["strategy"].strategies if s.strategy_id in picked] or base["strategy"].strategies
    ss.chosen_ids = [s.strategy_id for s in chosen]
    result = run_ai(f"{target['name']}용 상세페이지를 만들고 다듬고 스스로 검수하는 중입니다… (3~6분 걸릴 수 있습니다)",
                    refine.generate_with_review, product, ss.extraction, chosen, mode=mode)
    if not result:
        return False
    ss.page, ss.refine_log = result.page, result
    do_auto_images(mode)
    return True


def pending_count(page, widgets: dict, auto: tuple) -> int:
    """사람이 아직 수락·거절을 정하지 않은 항목 수(보관된 쇼핑몰은 보관된 결정으로 센다)."""
    auto_items, auto_guides = auto
    items = sum(widgets.get(f"dec_{i.id}", "수락" if i.id in auto_items else "미검토") == "미검토" for i in page.items)
    guides = sum(widgets.get(f"gdec_{g.image_id}", "수락" if g.image_id in auto_guides else "미검토") == "미검토" for g in page.image_guides)
    return items + guides


def marketplace_section(mode: str) -> None:
    """④ 위: 같은 상품을 다른 쇼핑몰용으로도 만들고, 쇼핑몰을 오가며 검수하고, 차이를 표로 본다."""
    markets, current = CFG["marketplaces"], ss.product.marketplace
    made = [current] + [m for m in ss.get("workspaces", {}) if m != current]

    def label(mid: str) -> str:
        return f"{markets[mid]['name']} ({CFG['countries'][markets[mid]['country']]['name']})"

    st.subheader("🌐 여러 쇼핑몰용으로 만들기")
    st.caption("같은 상품 자료로 다른 쇼핑몰용 결과를 추가로 만듭니다. 쇼핑몰마다 등록 칸 구성·글자 수 한도·금지 표현·디자인 형식이 달라서 결과도 따로 만들고 따로 검수합니다.")
    if len(made) > 1:
        ordered = sorted(made, key=list(markets).index)
        ss.ws_choice = current                      # 선택 칸이 실제 상태와 어긋나지 않게 먼저 맞춘다
        st.radio("지금 보는 쇼핑몰", ordered, format_func=label, key="ws_choice", horizontal=True, on_change=switch_workspace,
                 help="고르면 아래 ④ 검수와 ⑤ 내보내기가 그 쇼핑몰 것으로 바뀝니다. 검수 결정과 고친 문구는 쇼핑몰별로 보관됩니다.")
        entries = []
        for mid in ordered:
            if mid == current:
                widgets = {k: ss[k] for k in ss.keys() if k.startswith(("dec_", "gdec_"))}
                page, auto = ss.page, ss.get("auto_accepted")
            else:
                snap = ss.workspaces[mid]
                page, widgets, auto = snap["page"], snap["widgets"], snap.get("auto_accepted")
            if auto is None:                       # 아직 한 번도 화면에 올리지 않은 쇼핑몰은 여기서 자동 수락을 계산한다
                product = ss.product if mid == current else ss.workspaces[mid]["product"]
                auto = refine.auto_decisions(page, full_review(page, ss.extraction, risk_rules_for(product.country, product.category), product))
            entries.append((markets[mid], page, pending_count(page, widgets, auto)))
        with st.expander(f"쇼핑몰별 차이 보기 ({len(ordered)}곳)", expanded=True):
            st.dataframe(compare_rows(entries), hide_index=True, width="stretch")
            st.caption("내려받기(⑤)는 지금 보는 쇼핑몰 것만 나옵니다. 다른 쇼핑몰 것은 위에서 전환한 뒤 받으세요. "
                       "직접 올린 교체 이미지와 표로 고친 지시서는 전환할 때 결과에 합쳐집니다.")

    available = [m for m in markets if m not in made]
    if mode == "demo":
        ready = pipeline.demo_marketplaces()
        waiting = [label(m) for m in available if m not in ready]
        available = [m for m in available if m in ready]
        if waiting:
            st.caption("데모 모드에는 예시가 준비된 쇼핑몰만 나옵니다. 실제 AI 호출 모드에서는 " + ", ".join(waiting) + " 도 만들 수 있습니다.")
    if not available:
        return
    c1, c2 = st.columns([3, 1], vertical_alignment="bottom")
    targets = c1.multiselect("추가로 만들 쇼핑몰", available, format_func=label, key="ws_targets")
    if mode == "live":
        st.caption("쇼핑몰 하나에 AI 호출 2~7회가 더 듭니다(시험 실행 기준 약 $0.7~1.7, 4~9분). 다른 나라 쇼핑몰은 전략 추천 1회가 추가됩니다.")
    if c2.button("선택한 쇼핑몰용 만들기", disabled=not targets, width="stretch"):
        save_workspace()
        base = ss.workspaces[current]
        last, failed = current, None
        for mid in targets:
            if generate_for(mid, base, mode):
                save_workspace()
                last = mid
            else:
                failed = mid
                break
        load_workspace(last)
        ss.pop("ws_targets", None)
        if failed:
            ss.ws_error = f"{label(failed)} 생성이 중간에 멈췄습니다. 위 오류를 확인한 뒤 다시 시도하세요."
        else:
            st.rerun()
    if ss.get("ws_error"):
        st.error(ss.pop("ws_error"))


# ── ④ 생성 결과 검수 ─────────────────────────────────────────
LAYOUTS = ["편집 + 미리보기", "편집만", "미리보기만"]
PANEL_HEIGHT = 860          # 나란히 보기에서 편집 칸과 미리보기 칸의 높이(각각 따로 스크롤)


def text_height(text: str) -> int:
    """문구 길이에 맞춘 입력칸 높이. 원본 문구 기준이라 편집 중에 칸 크기가 흔들리지 않는다."""
    lines = sum(max(1, len(line) // 48 + 1) for line in (text.splitlines() or [""]))
    return min(240, max(68, 30 + 24 * lines))


def needs_attention(item_id: str, status: str, flags: list, auto: set) -> bool:
    """자동 수락됐고 사람이 손대지 않았고 표시도 없는 항목만 숨긴다. 나머지는 모두 사람이 본다."""
    return not (item_id in auto and status == "수락" and not flags)


def length_caption(item, limits: list[dict]) -> str:
    """섹션에 글자 수 한도가 있으면 '글자 수 72 / 75' 를 보여 준다(편집 중 실시간)."""
    parts = []
    for lim in limits:
        if lim["section"] != item.section:
            continue
        n = text_length(ss.get(f"txt_{item.id}", item.localized), lim.get("unit", "chars"), lim.get("counts_spaces", True))
        mark = "🔴 " if n > lim["max_chars"] else ""
        parts.append(f"{mark}글자 수 {n:g} / {lim['max_chars']} ({lim['rule']}{'' if lim['verified'] else ' · 미확인 규칙'})")
    return " · ".join(parts)


def item_card(item, facts: dict, flags: list, auto: bool = False, limits: list[dict] = ()) -> None:
    with st.container(border=True):
        kind = "🧪 AI 제안 (사실 아님)" if item.is_ai_suggestion else "📌 사실 기반"
        st.markdown(f"**{item.id}** · {kind}" + (" · ✅ 검수 통과로 자동 수락" if auto else ""))
        st.text_area(f"{item.id} 현지화 문구", key=f"txt_{item.id}", height=text_height(item.localized),
                     label_visibility="collapsed")
        length = length_caption(item, list(limits))
        st.caption(f"역번역: {item.back_translation_ko}" + (f"  \n{length}" if length else ""))
        for f in flags:
            st.markdown(flag_line(f))
        st.radio("결정", ["미검토", "수락", "거절"], key=f"dec_{item.id}", horizontal=True,
                 label_visibility="collapsed")
        with st.expander("원본 · 수정 이유 · 근거 · 대안"):
            st.markdown(f"**원본 (한국어)**  \n{item.original_ko or '— 새로 추가한 항목'}")
            st.markdown(f"**수정 이유** — {item.reason}")
            if item.fact_ids:
                st.markdown("**근거**  \n" + "  \n".join(
                    f"`{fid}` {facts[fid].content}" if fid in facts else f"`{fid}` ⚠ 존재하지 않는 ID" for fid in item.fact_ids
                ))
            if item.variants:
                st.markdown("**테스트용 대안**  \n" + "  \n".join(f"- {v}" for v in item.variants))


def auto_result(g, col, has_upload: bool) -> None:
    """이미지 속 문구 자동 교체 결과(있을 때만): 결과 이미지, 사용 여부, 항목별 상태."""
    result = ss.get("auto_images", {}).get(g.image_id)
    if result is None:
        return
    if not result.jpeg:
        col.caption("🤖 자동 교체: 바꿀 수 있는 글자가 없었습니다. " + " / ".join(f"{r.original_ko or r.localized}: {r.status[5:]}" for r in result.skipped))
        return
    ss.setdefault(f"guse_{g.image_id}", True)
    a1, a2 = col.columns([1, 2.2])
    a1.image(result.jpeg, caption=f"{g.image_id} 자동 교체 결과")
    a2.checkbox("자동 교체 이미지 사용", key=f"guse_{g.image_id}", disabled=has_upload,
                help="끄면 원본 이미지와 '바꿀 문구' 표가 들어갑니다. 직접 올린 교체 이미지가 있으면 그것이 우선입니다.")
    done = result.done
    summary = f"교체 {sum(r.status == '교체' for r in done)}건 · 삭제 {sum(r.status == '삭제' for r in done)}건"
    if result.skipped:
        summary += f" · 건너뜀 {len(result.skipped)}건(디자이너 작업)"
    a2.caption(summary)
    for r in done:
        if r.note:
            a2.caption(f"⚠ {r.original_ko}: {r.note}")
    for r in result.skipped:
        a2.caption(f"✋ {r.original_ko or r.localized}: {r.status[5:]}")


def card_result(g, col, has_upload: bool) -> None:
    """'새로 추가' 지시서를 카드 템플릿으로 그린 결과(있을 때만): 카드 이미지와 사용 여부."""
    if g.action != cards.NEW_ACTION:
        return
    card = new_card(edited_guide(g))
    if card is None:
        if ss.get("card_error"):
            col.caption(f"🖼 자동 생성 카드를 그리지 못했습니다: {ss.card_error}")
        else:
            col.caption("🖼 자동 생성 카드: 지시서에 그릴 문구가 없습니다. 아래 '지시서 편집'에서 문구를 넣으면 카드가 그려집니다.")
        return
    ss.setdefault(f"guse_{g.image_id}", True)
    a1, a2 = col.columns([1, 2.2])
    a1.image(card, caption=f"{g.image_id} 자동 생성 카드")
    a2.checkbox("자동 생성 카드 사용", key=f"guse_{g.image_id}", disabled=has_upload,
                help="지시서의 '바꿀 문구'를 카드 템플릿(제목·질문답·표·문단)으로 그린 초안입니다. 끄면 미리보기에 자리 표시만 남고 ZIP 에서 빠집니다. "
                     "직접 올린 완성 이미지가 있으면 그것이 우선입니다.")
    a2.caption("문구를 고치면 카드도 다시 그려집니다. 제품 사진은 넣지 않으며(지시서의 '바꾸면 안 되는 요소' 준수), 디자이너가 이 카드를 바탕으로 다듬을 수 있습니다.")


def auto_replace_section(page, mode: str) -> None:
    """④ 상단의 '이미지 속 한국어 문구 자동 교체' 버튼과 요약."""
    guides = overlay.eligible(current_page(page).image_guides, set(media_by_id()))
    if not guides:
        return
    c1, c2 = st.columns([3, 2])
    label = "이미지 속 한국어 문구 자동 교체" + (" (지시서를 고쳤으면 다시 실행)" if "auto_images" in ss else "")
    if c1.button(label, help="단색 배경 위 글자를 지우고 지시서의 현지어 문구를 같은 자리·같은 색으로 그립니다."):
        if do_auto_images(mode):
            st.rerun()
    c1.caption(
        "흰 바탕·색 띠·색 원처럼 단색 배경 위의 글자만 바꿉니다. 사진·그라데이션 위 글자와 새로 넣는 문구는 건너뛰고 "
        "디자이너 지시서로 남깁니다. 결과는 각 지시서 카드에서 확인하고 끌 수 있으며, 직접 올린 이미지가 있으면 그것이 우선입니다."
        + (" 실제 AI 모드에서는 글자 위치를 찾기 위해 해당 이미지를 한 번 더 보냅니다(이미지 토큰 비용)." if mode == "live" else "")
    )
    if "auto_images" in ss:
        results = list(ss.auto_images.values())
        done = sum(len(r.done) for r in results)
        skipped = sum(len(r.skipped) for r in results)
        c2.metric("자동 교체된 문구", f"{done}건", help=f"이미지 {sum(1 for r in results if r.jpeg)}장 · 건너뜀 {skipped}건")
        for note in ss.get("locate_notes", []):
            c2.caption(f"ℹ {note}")


def guide_card(g, thumbs: dict, flags: list, auto: bool = False) -> None:
    """g 는 AI 원본 지시서. 표 편집기에는 원본을 넘기고, 변경분은 Streamlit 이 따로 기억한다."""
    ss.setdefault(f"ginst_{g.image_id}", "\n".join(g.edit_instructions))
    ss.setdefault(f"gkeep_{g.image_id}", "\n".join(g.keep_unchanged))
    ss.setdefault(f"gord_{g.image_id}", 0 if g.action == "삭제" else g.recommended_order)
    with st.container(border=True):
        c1, c2 = st.columns([1, 3])
        if g.image_id in thumbs:
            c1.image(thumbs[g.image_id].jpeg, caption=f"{g.image_id} (현재)")
        else:
            c1.markdown(f"**{g.image_id}**  \n🆕 새로 만들 이미지")
        order = "삭제 권장" if g.action == "삭제" else f"{g.recommended_order}번째"
        c2.markdown(f"**{g.image_id} · {g.action}** ({order})" + (" · ✅ 검수 통과로 자동 수락" if auto else ""))
        c2.caption(g.reason)
        if is_edited(g, edited_guide(g)):
            c2.caption("✏️ 직접 수정됨 — 고친 행의 역번역은 결과 파일에 '역번역 없음'으로 표시됩니다.")
        c2.radio("결정", ["미검토", "수락", "거절"], key=f"gdec_{g.image_id}", horizontal=True,
                 label_visibility="collapsed")
        o1, o2 = c2.columns([1, 2.2])
        o1.number_input("순서", min_value=0, max_value=99, step=1, key=f"gord_{g.image_id}",
                        help="미리보기와 내보내기에서 이미지가 놓이는 순서입니다. 0 이면 상세페이지에서 뺍니다.")
        o2.file_uploader("완성된 교체 이미지 (선택)", type=["jpg", "jpeg", "png", "webp"], key=f"gimg_{g.image_id}",
                         help="디자이너가 지시서대로 고친 이미지를 올리면 미리보기와 내보내기에 이 이미지가 들어갑니다.")
        uploaded = ss.get(f"gimg_{g.image_id}")
        if uploaded is not None:
            try:
                media.open_image(uploaded.getvalue())
                c2.caption("🖼 교체 이미지가 미리보기와 내보내기에 들어갑니다. 원본 지시서는 참고용으로 남습니다.")
            except media.MediaError as e:
                c2.error(str(e))
        auto_result(g, c2, uploaded is not None)
        card_result(g, c2, uploaded is not None)
        for f in flags:
            st.markdown(flag_line(f))
        with st.expander(f"지시서 편집 — 바꿀 문구 {len(g.text_replacements)}건 · 수정 지시 · 보존 요소"):
            st.data_editor(
                table_rows(g), key=f"gedit_{g.image_id}", num_rows="dynamic", hide_index=True, width="stretch",
                column_config={
                    COL_ORIGINAL: st.column_config.TextColumn(COL_ORIGINAL, help="AI가 이미지 글자를 잘못 읽었다면 고치세요. 새 문구면 빈 칸"),
                    COL_LOCALIZED: st.column_config.TextColumn(COL_LOCALIZED, help="빈 칸이면 이미지에서 이 문구를 지운다는 뜻"),
                    COL_BACK: st.column_config.TextColumn(COL_BACK, disabled=True),
                },
            )
            st.caption("칸을 눌러 바로 고칠 수 있습니다. '바꿀 문구'가 빈 칸이면 삭제, 표 맨 아래 빈 행에서 새 문구를 추가합니다.")
            left, right = st.columns(2)
            left.text_area("수정 지시 (한 줄에 하나)", key=f"ginst_{g.image_id}", height=140)
            right.text_area("🔒 바꾸면 안 되는 요소 (한 줄에 하나)", key=f"gkeep_{g.image_id}", height=140)


def preview_panel(page, product, decisions: dict, guide_decisions: dict) -> None:
    st.caption(
        "현지 고객이 보게 될 모양입니다. 거절한 항목은 빠지고, 점선 테두리는 미검토, 초록 테두리는 직접 수정한 항목입니다. "
        "교체 이미지를 올리기 전까지 이미지는 원본이며, 그 아래 표가 이미지에서 바꿀 문구입니다. "
        "이미지 순서는 지시서 카드의 '순서' 칸으로 바꿀 수 있습니다."
    )
    images, order, replaced, generated = image_overrides(page)
    st.html(render_preview(product, page, decisions, guide_decisions, images,
                           include_unreviewed=True, image_order=order, replaced=replaced, generated=generated))


def one_click_summary(page, ex, pending: int) -> None:
    """원클릭으로 여기까지 왔을 때, 무엇이 자동으로 끝났고 사람이 볼 것이 몇 개인지 한눈에."""
    auto_items, auto_guides = ss.auto_accepted
    results = list(ss.get("auto_images", {}).values())
    replaced = sum(len(r.done) for r in results)
    elapsed = time.time() - ss.started_at if "started_at" in ss else None
    lines = [
        f"- 확인된 사실 {len(ex.facts)}개, 추가 확인 질문 {len(ex.questions)}건 (②에서 접힘)",
        f"- 추천 전략 {len(ss.strategy.strategies)}개 모두 채택 (③에서 접힘)",
        f"- 문구 {len(page.items)}개 중 {len(auto_items)}개, 이미지 지시서 {len(page.image_guides)}개 중 {len(auto_guides)}개 자동 수락",
    ]
    if results:
        lines.append(f"- 이미지 속 한국어 문구 {replaced}건 자동 교체 (이미지 {sum(1 for r in results if r.jpeg)}장)")
    head = f"**자동 진행이 끝났습니다. 사람이 볼 항목은 {pending}개입니다.**" if pending else "**자동 진행이 끝났습니다. 사람이 볼 항목이 없습니다. ⑤에서 바로 내보낼 수 있습니다.**"
    if elapsed is not None:
        head += f" (걸린 시간 {round(elapsed)}초)"
    st.success(head + "\n\n" + "\n".join(lines))


def refine_log_section() -> None:
    """생성 직후 AI 가 스스로 고친 기록. 데모 모드에서는 건너뛴 이유를 보여 준다."""
    log = ss.get("refine_log")
    if log is None:
        return
    if getattr(log, "added_guides", None):
        st.caption(f"이미지 지시서 보충: 처음 생성에서 빠진 이미지({', '.join(log.added_guides)})의 지시서를 AI 가 한 번 더 호출해 채웠습니다.")
    polish = log.polish
    if polish.skipped:
        st.caption(f"현지어 다듬기: {polish.skipped}")
    elif not polish.changed:
        st.caption("현지어 다듬기: 현지 카피라이터 검토에서 고칠 문구가 없었습니다.")
    else:
        with st.expander(f"현지어 다듬기 기록 — 번역투·경어·표기를 고친 항목 {len(polish.changed)}개"):
            st.caption("생성 직후 현지 카피라이터 역할의 AI 가 전체 문구를 한 번 더 손질한 기록입니다. 고친 문구도 아래 검수를 다시 거쳤습니다.")
            st.markdown("\n".join(f"- {n}" for n in polish.notes) or "- (변경 기록 없음)")
    if log.skipped:
        st.caption(f"AI 자기검수: {log.skipped}")
        return
    if not log.rounds:
        st.caption("AI 자기검수: 생성 직후 검수에 걸린 항목이 없어 다시 쓰지 않았습니다.")
        return
    first, last = log.rounds[0], log.rounds[-1]
    with st.expander(f"AI 자기검수 기록 {len(log.rounds)}회 — 검수에 걸린 항목 {len(first.flagged_before)}개 → 남은 항목 {len(last.flagged_after)}개"):
        st.caption("남은 항목은 AI 가 문구만으로는 해결할 수 없다고 본 것(동의·정책·증빙 확인 등)이라 아래 '검수 필요'에 들어 있습니다.")
        for r in log.rounds:
            st.markdown(f"**{r.round}회차** — 다시 쓴 항목: {', '.join(r.sent)} → 남은 항목: {', '.join(r.flagged_after) or '없음'}")
            st.markdown("\n".join(f"- {n}" for n in r.notes) or "- (변경 기록 없음)")


def step_review() -> None:
    page, product, ex = ss.page, ss.product, ss.extraction
    st.header(STEPS[3])
    st.caption(
        "위험·근거·숫자 검수를 모두 통과한 항목은 자동으로 수락되어 있고, 표시가 남은 항목만 '검수 필요'로 보여 줍니다. "
        "문구를 고치거나 수락·거절을 고르면 미리보기에 바로 반영됩니다. "
        "직접 고친 뒤 수락하면 '직접 수정'으로 기록되고, 위험 표현·숫자 검사도 고친 내용으로 다시 실행됩니다."
    )
    rules = risk_rules_for(product.country, product.category)
    if "auto_accepted" not in ss:          # 자동 승인은 AI 결과 그대로를 기준으로 한 번만 정한다
        ss.auto_accepted = refine.auto_decisions(page, full_review(page, ex, rules, product))
    auto_items, auto_guides = ss.auto_accepted

    for item in page.items:      # 위젯 기본값을 먼저 넣어 둔다
        ss.setdefault(f"txt_{item.id}", item.localized)
        ss.setdefault(f"dec_{item.id}", "수락" if item.id in auto_items else "미검토")
    for g in page.image_guides:
        ss.setdefault(f"gdec_{g.image_id}", "수락" if g.image_id in auto_guides else "미검토")

    decisions, guide_decisions = collect_decisions(page), collect_guide_decisions(page)
    edited_page = current_page(page)
    flags = full_review(edited_page, ex, rules, product, final_texts(page, decisions))
    by_item: dict[str, list] = {}
    for f in flags:
        by_item.setdefault(f.item_id, []).append(f)
    original_flags = [f for f in flags if f.item_id.startswith(ORIGINAL_ITEM_ID)]

    statuses = [d["status"] for d in decisions.values()] + list(guide_decisions.values())
    if ss.get("one_click"):
        one_click_summary(page, ex, statuses.count("미검토"))
    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("문구 · 이미지 지시서", f"{len(page.items)} · {len(page.image_guides)}")
    c2.metric("자동 수락", f"{len(auto_items)} · {len(auto_guides)}", help="검수를 모두 통과해 사람이 보지 않아도 되는 항목")
    c3.metric("검수 필요", statuses.count("미검토"), help="표시가 남아 사람이 수락·거절을 정해야 하는 항목")
    c4.metric("결과물 위험 표시", len(flags) - len(original_flags))
    c5.metric("원본의 위험 표현", len(original_flags))
    c6.metric("AI 제안(사실 아님)", sum(i.is_ai_suggestion for i in page.items))

    refine_log_section()
    auto_replace_section(page, ss.get("active_mode", "demo"))
    main_image_warning(edited_page, guide_decisions, True)
    if original_flags:
        with st.expander(f"원본(텍스트·이미지)에서 발견된 위험 표현 ({len(original_flags)}건)"):
            for f in original_flags:
                st.markdown(f"**{f.item_id}** · " + flag_line(f))
    if page.missing_info:
        with st.expander(f"사용하지 않은 주장과 빠진 정보 ({len(page.missing_info)}건)"):
            st.markdown("\n".join(f"- {m}" for m in page.missing_info))

    left, mid, right = st.columns([3, 2, 2])
    layout = left.segmented_control("보기 방식", LAYOUTS, default=LAYOUTS[0], key="review_layout") or LAYOUTS[0]
    only_pending = mid.toggle("검수 필요 항목만 보기", value=True, key="review_only_pending",
                              help="자동 수락된 항목은 숨깁니다. 미리보기에는 모두 보입니다. 직접 고치거나 결정을 바꾼 항목은 다시 보입니다.")
    if right.button("검토하지 않은 항목 모두 수락"):
        for key in [k for k in ss.keys() if k.startswith(("dec_", "gdec_"))]:
            if ss[key] == "미검토":
                ss[key] = "수락"
        st.rerun()

    if layout == LAYOUTS[0]:
        edit_col, prev_col = st.columns([1.1, 0.9], gap="medium")
        edit_box, prev_box = edit_col.container(height=PANEL_HEIGHT), prev_col.container(height=PANEL_HEIGHT)
    elif layout == LAYOUTS[1]:
        edit_box, prev_box = st.container(), None
    else:
        edit_box, prev_box = None, st.container()

    if edit_box is not None:
        with edit_box:
            facts = {f.id: f for f in ex.facts}
            limits = format_limits(CFG["marketplaces"][product.marketplace])
            items = [i for i in page.items if not only_pending
                     or needs_attention(i.id, decisions[i.id]["status"], by_item.get(i.id, []), auto_items)]
            guides = [g for g in page.image_guides if not only_pending or g.image_id in ss.get("auto_images", {})
                      or needs_attention(g.image_id, guide_decisions[g.image_id], by_item.get(g.image_id, []), auto_guides)]
            hidden = len(page.items) - len(items) + len(page.image_guides) - len(guides)
            if hidden:
                st.caption(f"자동 수락되어 숨긴 항목 {hidden}개. 모두 보려면 '검수 필요 항목만 보기'를 끄세요.")
            if not items and not guides:
                st.success("검수가 필요한 항목이 없습니다. 모든 문구와 지시서가 검수를 통과했습니다.")
            ordered_guides = sorted(guides, key=lambda g: (g.recommended_order == 0, g.recommended_order))
            if st.toggle("한 항목씩 보기", key="review_step",
                         help="검수할 항목을 하나씩 넘기며 봅니다. 단축키: Alt+A 수락 후 다음, Alt+X 거절 후 다음, Alt+J 이전, Alt+K 다음"):
                step_view(items, ordered_guides, facts, by_item, auto_items, auto_guides, limits)
                items, guides = [], []
            section = None
            for item in items:
                if item.section != section:
                    section = item.section
                    st.subheader(section)
                item_card(item, facts, by_item.get(item.id, []), auto=item.id in auto_items, limits=limits)
            if guides:
                st.subheader("이미지 수정 지시서")
                st.caption(
                    "디자이너나 이미지 편집 도구에 넘길 지시서입니다. 추천 순서대로 정렬했습니다. "
                    "'바꾸면 안 되는 요소'는 이미지 편집 중 제품 외형·인증 표시·수치가 왜곡되지 않았는지 확인하는 목록입니다."
                )
                thumbs = media_by_id()
                for g in ordered_guides:
                    guide_card(g, thumbs, by_item.get(g.image_id, []), auto=g.image_id in auto_guides)
    if prev_box is not None:
        with prev_box:
            preview_panel(edited_page, product, decisions, guide_decisions)


def _step_move(delta: int, key: str | None = None, status: str | None = None) -> None:
    """스텝 뷰 버튼 콜백: 결정을 적고(있으면) 위치를 옮긴다."""
    if key and status:
        ss[key] = status
    ss.review_idx = ss.get("review_idx", 0) + delta


def step_view(items: list, guides: list, facts: dict, by_item: dict, auto_items: set, auto_guides: set, limits: list) -> None:
    """검수할 항목을 한 번에 하나만 보여 준다(문구 → 이미지 지시서 순). 긴 카드 목록을 스크롤하지 않아도 된다."""
    sequence = [("item", i) for i in items] + [("guide", g) for g in guides]
    if not sequence:
        return
    idx = min(max(0, ss.get("review_idx", 0)), len(sequence) - 1)
    ss.review_idx = idx
    kind, obj = sequence[idx]
    key = f"dec_{obj.id}" if kind == "item" else f"gdec_{obj.image_id}"
    name = f"{obj.section} · {obj.id}" if kind == "item" else f"이미지 지시서 · {obj.image_id}"
    st.progress((idx + 1) / len(sequence), text=f"{idx + 1} / {len(sequence)} — {name}")
    b1, b2, b3, b4 = st.columns(4)
    b1.button("← 이전", key="step_prev", shortcut="Alt+J", disabled=idx == 0, on_click=_step_move, args=(-1,), width="stretch")
    b2.button("수락 후 다음", key="step_accept", shortcut="Alt+A", type="primary", on_click=_step_move, args=(1, key, "수락"), width="stretch")
    b3.button("거절 후 다음", key="step_reject", shortcut="Alt+X", on_click=_step_move, args=(1, key, "거절"), width="stretch")
    b4.button("다음 →", key="step_next", shortcut="Alt+K", disabled=idx == len(sequence) - 1, on_click=_step_move, args=(1,), width="stretch")
    if kind == "item":
        item_card(obj, facts, by_item.get(obj.id, []), auto=obj.id in auto_items, limits=limits)
    else:
        guide_card(obj, media_by_id(), by_item.get(obj.image_id, []), auto=obj.image_id in auto_guides)


# ── ⑤ 내보내기 ──────────────────────────────────────────────
def design_section(page, decisions: dict):
    """수락한 문구를 디자인된 상세페이지 이미지로 조립한다(비용 0원). 만든 design.Design 또는 None."""
    st.subheader("디자인 상세페이지 (자동 조립)")
    st.caption("수락·직접 수정한 문구를 첫 화면 → 소구점 → 제품 소개 → 사용법 → 사양 → FAQ → 마무리 순서의 디자인 이미지로 자동 조립합니다. "
               "제품 사진을 올리면 첫 화면과 소개 사이에 들어가고, 강조색은 첫 사진에서 뽑습니다. 검색 키워드처럼 구매자에게 보이지 않는 칸은 넣지 않습니다.")
    marketplace = CFG["marketplaces"][ss.product.marketplace]
    layout = design.layout_for(marketplace)
    shape = "1:1 카드 여러 장(갤러리 보조 이미지)" if layout.format == "square" else "세로 통이미지"
    st.info(f"**{marketplace['name']} 형식** — {shape}, 폭 {layout.width}px. {layout.note}"
            + ("" if layout.verified else "  \n⚠ 이 규격은 공식 문서로 확인하지 못한 값입니다. 올리기 전에 쇼핑몰 안내에서 확인하세요."))
    widths = sorted(set(design.WIDTHS) | {layout.width})
    c1, c2, c3 = st.columns([3, 1, 1])
    uploads = c1.file_uploader("제품 사진 (선택, 여러 장 가능 · 한국어 글자가 없는 사진)", type=["jpg", "jpeg", "png", "webp"],
                               accept_multiple_files=True, key="design_photos")
    width = c2.selectbox("이미지 폭(px)", widths, index=widths.index(layout.width), key=f"design_width_{marketplace['id']}",
                         help="쇼핑몰 상세 영역의 폭에 맞춥니다. 정확한 규격은 쇼핑몰 안내에서 확인하세요.")
    custom = c3.toggle("강조색 직접 고르기", key="design_custom_color")
    accent = None
    if custom:
        hex_color = c3.color_picker("강조색", "#2E7D46", key="design_color").lstrip("#")
        accent = tuple(int(hex_color[i:i + 2], 16) for i in (0, 2, 4))
    photos = []
    for up in uploads or []:
        try:
            photos.append(media.to_jpeg(up.getvalue()))
        except media.MediaError as e:
            st.error(f"{up.name}: {e}")
    if not photos and ss.get("active_mode") == "demo" and DEMO_PRODUCT_PHOTO.exists():
        photos = [DEMO_PRODUCT_PHOTO.read_bytes()]
        st.caption("데모 모드: 제품 사진을 올리지 않아 예시 제품 그림을 넣었습니다.")
    items = [(i.section, decisions[i.id]["text"]) for i in page.items if decisions[i.id]["status"] in INCLUDED]
    try:
        result = design.render(items, page.language, width, photos, accent, layout)
    except fonts.FontError as e:
        st.error(str(e))
        return None
    if result is None:
        st.info("디자인으로 조립할 문구가 없습니다. ④에서 문구를 수락하세요.")
        return None
    if result.omitted:
        st.warning("빈칸 표시가 남은 줄은 디자인에서 뺐습니다. ④에서 내용을 채우면 다시 들어갑니다: " + " / ".join(result.omitted))
    if result.format == "square":
        st.caption(f"{result.width}×{result.height}px 카드 {len(result.parts)}장")
    else:
        st.caption(f"폭 {result.width}px · 세로 {result.height:,}px · 섹션 {len(result.parts)}개")
    with st.expander("디자인 상세페이지 보기", expanded=True):
        box = st.container(height=PANEL_HEIGHT)
        if result.format == "square":
            cols = box.columns(3)
            for n, (name, data) in enumerate(result.parts):
                cols[n % 3].image(data, caption=name)
        else:
            for _, data in result.parts:
                box.image(data, width=min(result.width, 560))
    return result


def step_export() -> None:
    page, product, ex, sr = ss.page, ss.product, ss.extraction, ss.strategy
    st.header(STEPS[4])
    decisions = collect_decisions(page)
    guide_decisions = collect_guide_decisions(page)
    page = current_page(page)            # 이후 결과물에는 사용자가 고친 이미지 지시서가 들어간다
    rules = risk_rules_for(product.country, product.category)
    flags = full_review(page, ex, rules, product, final_texts(page, decisions))
    elapsed = time.time() - ss.started_at if "started_at" in ss else None
    auto_items, auto_guides = ss.get("auto_accepted", (set(), set()))
    metrics = compute_metrics(page, decisions, guide_decisions, sr, ss.get("chosen_ids", []), elapsed,
                              ss.get("usages", []), auto_items, auto_guides)

    accepted = any(status in INCLUDED for status in [d["status"] for d in decisions.values()] + list(guide_decisions.values()))
    if not accepted:
        st.info("수락한 항목이 아직 없습니다. ④에서 문구나 이미지 지시서를 수락하면 여기에서 내보낼 수 있습니다.")
        return
    unreviewed = metrics["미검토"] + list(guide_decisions.values()).count("미검토")
    if unreviewed:
        st.warning(f"아직 검토하지 않은 항목이 {unreviewed}개 있습니다. 미검토 항목은 결과에 포함되지 않습니다.")
    main_image_warning(page, guide_decisions, False)

    md = to_markdown(product, page, decisions, guide_decisions, flags, ex, metrics)
    labels = {m.id: m.label for m in ss.get("media", [])}
    js = to_json(product, ex, sr, ss.get("chosen_ids", []), page, decisions, guide_decisions, flags, metrics, labels)
    stem = re.sub(r'[\\/:*?"<>|\s]+', "_", product.name)
    images, order, replaced, generated = image_overrides(page)
    html_doc = render_preview(product, page, decisions, guide_decisions, images,
                              include_unreviewed=False, full_document=True, image_order=order, replaced=replaced, generated=generated)
    image_files = final_images(page, guide_decisions, images, image_order=order)
    designed = design_section(page, decisions)
    design_files = {}
    if designed:
        design_files = {f"design/{name}": data for name, data in designed.parts}
        if designed.full:
            design_files[f"design/{stem}_{page.language}_{designed.width}px.jpg"] = designed.full
    st.subheader("내려받기")
    if designed:
        d1, d2 = st.columns(2)
        if designed.full:
            d1.download_button("디자인 상세페이지 통이미지 (JPG)", designed.full, f"{stem}_{page.language}_{designed.width}px.jpg",
                               "image/jpeg", type="primary", help="쇼핑몰 상세 영역에 그대로 올리는 세로 통이미지 한 장")
        elif designed.format == "square":
            d1.caption("이 쇼핑몰은 세로 통이미지 대신 1:1 카드로 나눠 올립니다. 오른쪽 ZIP 을 받으세요.")
        else:
            d1.info("세로가 너무 길어 통이미지 한 장으로 저장할 수 없습니다. 섹션별 이미지를 쓰세요.")
        d2.download_button(f"디자인 {'카드' if designed.format == 'square' else '섹션별 이미지'} ZIP ({len(designed.parts)}장)", to_zip(dict(designed.parts)),
                           f"{stem}_{page.language}_design.zip", "application/zip",
                           help="섹션마다 나눈 이미지. 이미지 장수·크기 제한이 있는 쇼핑몰에 씁니다.")
    package = to_zip({"index.html": html_doc, f"{stem}_{page.language}.md": md, f"{stem}_{page.language}.json": js,
                      **{f"images/{name}": data for name, data in image_files}, **design_files})
    c1, c2, c3, c4 = st.columns(4)
    c1.download_button("상세페이지 HTML", html_doc, f"{stem}_{page.language}.html", "text/html", type="primary",
                       help="이미지가 들어 있는 파일 하나입니다. 브라우저에서 바로 열립니다.")
    c2.download_button(f"전체 묶음 ZIP (이미지 {len(image_files)}장)", package, f"{stem}_{page.language}.zip", "application/zip",
                       help="HTML, Markdown, JSON 과 순서대로 번호를 붙인 이미지 파일")
    c3.download_button("Markdown", md, f"{stem}_{page.language}.md", "text/markdown")
    c4.download_button("JSON", js, f"{stem}_{page.language}.json", "application/json")
    st.caption("이미지는 내려받는 파일에만 들어가며 서버에 저장하지 않습니다. '새로 추가' 이미지는 카드 템플릿으로 그린 초안이 들어가고, "
               "완성 이미지를 올렸으면 그것이 들어갑니다." + (f" 자동 생성 카드 {len(generated)}장 포함." if generated else ""))
    with st.expander("최종 미리보기 (수락·직접 수정한 항목만)", expanded=True):
        st.html(render_preview(product, page, decisions, guide_decisions, images,
                               include_unreviewed=False, image_order=order, replaced=replaced, generated=generated))
    with st.expander("Markdown 원문 (오른쪽 위 복사 버튼으로 전체 복사)"):
        st.code(md, language="markdown")

    st.subheader("작업 지표")
    st.dataframe([{"지표": k, "값": v} for k, v in metrics.items()], hide_index=True)


# ── 화면 구성 ────────────────────────────────────────────────
mode = sidebar()
step_input(mode)
folded = ss.get("one_click") and "page" in ss        # 원클릭으로 끝까지 왔으면 중간 단계는 접어서 보여 준다
if "extraction" in ss:
    st.divider()
    if folded:
        with st.expander("② 추출 결과 확인 — 자동 진행됨 (펼쳐서 확인·질문 답하기)"):
            step_extraction(mode)
    else:
        step_extraction(mode)
if "strategy" in ss:
    st.divider()
    if folded:
        with st.expander("③ 마케팅 전략 선택 — 추천 전략 모두 채택됨 (펼쳐서 바꾸기)"):
            step_strategy(mode)
    else:
        step_strategy(mode)
if "page" in ss:
    st.divider()
    marketplace_section(mode)
    step_review()
    st.divider()
    step_export()

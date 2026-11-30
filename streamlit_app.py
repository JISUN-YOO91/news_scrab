"""네이버 뉴스 자동 수집 & 카카오톡 브리핑 Streamlit 웹 UI (GitHub + Streamlit Cloud 배포용)."""

from __future__ import annotations

import csv
from datetime import date, datetime, timedelta, timezone
import html
import importlib
import io
import json
import logging
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
import streamlit as st

import classifier as _classifier_mod
if "남미" not in _classifier_mod.OVERSEAS_REGIONS:
    _classifier_mod = importlib.reload(_classifier_mod)
OVERSEAS_REGIONS = _classifier_mod.OVERSEAS_REGIONS

from collector import supplement_overseas_regions
import curriculum as _curriculum_mod

if not hasattr(_curriculum_mod, "DIRECT_INPUT_PROFILE"):
    _curriculum_mod = importlib.reload(_curriculum_mod)

DEFAULT_CONFIG_PATH = _curriculum_mod.DEFAULT_CONFIG_PATH
DIRECT_INPUT_PROFILE = getattr(_curriculum_mod, "DIRECT_INPUT_PROFILE", "직접 입력")
get_active_week_plan = _curriculum_mod.get_active_week_plan
load_config = _curriculum_mod.load_config
from kakao_notifier import (
    DEFAULT_TOKEN_PATH,
    KakaoNotifier,
    KakaoNotifierError,
    build_kakao_messages,
)
from naver_news_client import NaverNewsAPIError, NaverNewsClient, NewsArticle
from press_filter import DEFAULT_PRESS_NAMES, PRESS_CATALOG, resolve_press_names
from ranker import (
    filter_articles_by_hours,
    rank_articles,
    resolve_auto_collection_hours,
    select_top_diverse_articles,
)
from sent_history import SentHistoryStore
from storage import EXCEL_HEADERS, FIELDNAMES, NewsArchiveStore, NewsStorage, group_articles_by_region
from summarizer import enrich_articles_with_summaries
from web_app import filter_articles_by_date

BASE_DIR = Path(__file__).resolve().parent
KST = timezone(timedelta(hours=9))
logger = logging.getLogger("streamlit_news")

st.set_page_config(
    page_title="뉴스 검색",
    page_icon="📰",
    layout="wide",
)


def sync_secrets_to_env() -> None:
    """로컬 .env와 Streamlit Cloud Secrets를 환경변수에 통합 로드한다."""
    load_dotenv(BASE_DIR / ".env")
    try:
        for key, value in st.secrets.items():
            if isinstance(value, (str, int, float, bool)):
                os.environ.setdefault(str(key), str(value))
    except Exception:  # noqa: BLE001
        pass


def check_team_password() -> bool:
    """APP_PASSWORD가 설정된 경우 팀원 비밀번호 인증 화면을 표시한다."""
    app_password = os.getenv("APP_PASSWORD", "").strip()
    if not app_password:
        return True

    if st.session_state.get("authenticated"):
        return True

    st.markdown("### 🔒 팀원 전용 로그인")
    st.caption("네이버 뉴스 브리핑 & 카카오톡 전송 대시보드에 접속하려면 비밀번호를 입력하세요.")
    with st.form("login_form"):
        entered = st.text_input("팀원 비밀번호", type="password")
        submitted = st.form_submit_button("로그인", type="primary")
        if submitted:
            if entered == app_password:
                st.session_state["authenticated"] = True
                st.rerun()
            else:
                st.error("비밀번호가 올바르지 않습니다.")
    return False


def make_kakao_notifier() -> KakaoNotifier:
    return KakaoNotifier(
        rest_api_key=os.getenv("KAKAO_REST_API_KEY", ""),
        client_secret=os.getenv("KAKAO_CLIENT_SECRET", ""),
        access_token=os.getenv("KAKAO_ACCESS_TOKEN", ""),
        refresh_token=os.getenv("KAKAO_REFRESH_TOKEN", ""),
        token_path=DEFAULT_TOKEN_PATH,
    )


def articles_to_csv_bytes(articles: list[NewsArticle]) -> bytes:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=FIELDNAMES, extrasaction="ignore")
    writer.writeheader()
    for art in articles:
        writer.writerow(art.to_dict())
    return buf.getvalue().encode("utf-8-sig")


def articles_to_xlsx_bytes(articles: list[NewsArticle]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "NaverNews"
    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    for col_idx, (title, width) in enumerate(EXCEL_HEADERS, start=1):
        cell = ws.cell(row=1, column=col_idx, value=title)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.column_dimensions[cell.column_letter].width = width
    ws.freeze_panes = "A2"

    for art in articles:
        ws.append(
            [
                art.collected_at,
                "Y" if art.sent_to_kakao else "N",
                art.topic,
                art.scope,
                art.region,
                art.category,
                art.press,
                art.keyword,
                art.pub_date,
                art.title,
                art.summary,
                art.description,
                art.content,
                art.originallink,
                art.link,
            ]
        )
    ws.auto_filter.ref = ws.dimensions
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def run_news_search(
    config: dict[str, Any],
    profile: str,
    week_override: int | None,
    custom_keywords: list[str],
    keyword_mode: str,
    press_list: list[str],
    hours: int | None,
    date_from: str | None,
    date_to: str | None,
) -> dict[str, Any]:
    plan = get_active_week_plan(
        config=config,
        profile_override=profile,
        week_override=week_override,
        cli_keywords=custom_keywords,
        cli_keyword_mode=keyword_mode,
    )
    allowed_press = resolve_press_names(press_list) if press_list else []
    press_names = [p.name for p in allowed_press]

    client = NaverNewsClient(
        client_id=os.getenv("NAVER_CLIENT_ID", "").strip(),
        client_secret=os.getenv("NAVER_CLIENT_SECRET", "").strip(),
    )

    all_fetched: list[NewsArticle] = []
    sim_rank_keys: set[str] = set()
    has_time_filter = bool(hours or date_from or date_to)
    target_per_kw = 12 if has_time_filter else int(config.get("target_per_keyword", 8))

    for kw in plan.effective_keywords:
        try:
            recent_batch = client.search_news_by_press(
                keyword=kw,
                allowed_press=allowed_press,
                target_count=target_per_kw,
                sort="date",
                topic=plan.topic_label,
                max_pages=2,
            )
            sim_batch = client.search_news_by_press(
                keyword=kw,
                allowed_press=allowed_press,
                target_count=max(6, target_per_kw // 2),
                sort="sim",
                topic=plan.topic_label,
                max_pages=1,
            )
            sim_rank_keys.update(a.unique_key for a in sim_batch if a.unique_key)
            all_fetched.extend(recent_batch + sim_batch)
        except NaverNewsAPIError as exc:
            st.warning(f"키워드 '{kw}' 조회 중 오류: {exc}")

    if hours and hours > 0:
        all_fetched = filter_articles_by_hours(all_fetched, hours=hours)
    else:
        all_fetched = filter_articles_by_date(all_fetched, date_from, date_to)

    min_per_region = int(config.get("min_per_overseas_region", 2))
    extra = supplement_overseas_regions(
        client=client,
        existing_articles=all_fetched,
        allowed_press=allowed_press,
        plan=plan,
        min_per_region=min_per_region,
        sort="date",
        logger=logger,
    )
    if hours and hours > 0:
        extra = filter_articles_by_hours(extra, hours=hours)
    else:
        extra = filter_articles_by_date(extra, date_from, date_to)
    all_fetched.extend(extra)

    storage = NewsStorage(output_dir=BASE_DIR / os.getenv("OUTPUT_DIR", "data"))
    deduped, _ = storage.deduplicate(all_fetched, use_history=False)

    # 중요도·관심도 + 최신성 종합 랭킹 정렬
    deduped = rank_articles(deduped, sim_rank_keys=sim_rank_keys)

    # 보낼 기사를 포함해 수집된 모든 기사의 원문 본문 + 핵심 한 문장 요약 생성
    summary_method = enrich_articles_with_summaries(deduped)

    kakao_cfg = config.get("kakao", {})
    max_dom = int(kakao_cfg.get("max_domestic", 3))
    max_ov = int(kakao_cfg.get("max_per_overseas_region", 2))

    # 이미 카카오톡으로 발송된 기사는 자동 추천에서 제외 (동일 사건/내용 겹침 방지 포함)
    sent_store = SentHistoryStore()
    already_sent_keys = {a.unique_key for a in deduped if sent_store.is_already_sent(a)}
    unsent_ranked, _ = sent_store.filter_unsent(deduped)
    recommended = select_top_diverse_articles(
        unsent_ranked,
        max_domestic=max_dom,
        max_per_overseas=max_ov,
    )
    selected_keys = {a.unique_key for a in recommended}

    # 분석용 누적 아카이브에도 저장
    NewsArchiveStore().upsert_articles(deduped)

    return {
        "topic_label": plan.topic_label,
        "effective_keywords": plan.effective_keywords,
        "press_names": press_names,
        "articles": deduped,
        "selected_keys": selected_keys,
        "already_sent_keys": already_sent_keys,
        "summary_method": summary_method,
    }


def render_kakao_chat_preview(messages: list[Any], target_desc: str, summary_method: str) -> None:
    bubbles: list[str] = []
    for idx, msg in enumerate(messages):
        is_special = idx == 0 or msg.label.startswith("요약표")
        bg = "#fee500" if is_special else "#ffffff"
        safe_text = html.escape(msg.text).replace("\n", "<br>")
        safe_url = html.escape(msg.url)
        safe_btn = html.escape(msg.button_title)
        safe_label = html.escape(msg.label)
        btn_html = (
            f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer" '
            f'style="display:block;margin-top:8px;padding:7px;text-align:center;border-radius:8px;'
            f'background:rgba(241,245,249,0.92);color:#1e293b;text-decoration:none;'
            f'font-size:12px;font-weight:700;border:1px solid #e2e8f0;">{safe_btn}</a>'
            if safe_btn and safe_url
            else ""
        )
        bubbles.append(
            f'<div style="background:{bg};border-radius:12px;padding:11px 13px;margin-bottom:10px;'
            f'box-shadow:0 1px 5px rgba(15,23,42,0.08);color:#191919;">'
            f'<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;'
            f'font-size:11.5px;font-weight:700;color:#475569;padding-bottom:6px;margin-bottom:6px;'
            f'border-bottom:1px dashed #cbd5e1;">'
            f'<span>{idx + 1}/{len(messages)} · {safe_label}</span>'
            f'<span style="flex-shrink:0;">{len(msg.text)}/200자</span>'
            f"</div>"
            f'<div style="font-size:13px;line-height:1.55;word-break:break-word;">{safe_text}</div>'
            f"{btn_html}"
            f"</div>"
        )

    preview_html = (
        '<div style="border-radius:12px;overflow:hidden;border:1px solid #cbd5e1;'
        'box-shadow:0 4px 16px rgba(15,23,42,0.08);font-family:Pretendard,Malgun Gothic,sans-serif;">'
        '<div style="background:#a9bdce;padding:12px 14px;color:#0f172a;border-bottom:1px solid rgba(15,23,42,0.08);">'
        '<div style="font-weight:700;font-size:15px;">💬 카카오톡 전송 미리보기</div>'
        f'<div style="font-size:12px;color:#334155;margin-top:2px;">대상: {html.escape(target_desc)} · 총 {len(messages)}건 · {html.escape(summary_method)}</div>'
        "</div>"
        '<div style="background:#bacee0;padding:14px;max-height:680px;overflow-y:auto;">'
        f'{"".join(bubbles)}'
        "</div>"
        "</div>"
    )
    if hasattr(st, "html"):
        st.html(preview_html)
    else:
        st.markdown(preview_html, unsafe_allow_html=True)


def main() -> None:
    sync_secrets_to_env()
    if not check_team_password():
        return

    config = load_config(DEFAULT_CONFIG_PATH)
    notifier = make_kakao_notifier()
    friend_names = ", ".join(notifier.receiver_names)

    st.title("📰 뉴스 검색")

    # 상단 상태 표시
    status_cols = st.columns([2, 2, 1])
    with status_cols[0]:
        if notifier.is_configured:
            st.success(f"카카오톡 연동됨 · 수신 친구: {friend_names or '미지정 (나에게 보내기 가능)'}")
        else:
            st.warning("카카오톡 토큰 미설정 (Streamlit Secrets 또는 .kakao_tokens.json 확인)")
    with status_cols[1]:
        plan_now = get_active_week_plan(config)
        st.info(f"자동 주간 주제: **{plan_now.topic_label}**")
    with status_cols[2]:
        if st.session_state.get("authenticated"):
            if st.button("로그아웃", use_container_width=True):
                st.session_state["authenticated"] = False
                st.rerun()

    # 검색 조건 컨트롤 패널
    with st.container(border=True):
        c1, c2, c3 = st.columns([1.2, 1.4, 2.4])
        profiles = config.get("profiles", {})
        profile_names = [DIRECT_INPUT_PROFILE] + list(profiles.keys())
        with c1:
            selected_profile = st.selectbox("학년 / 주제 프로필", profile_names, index=0)

        is_direct_mode = selected_profile == DIRECT_INPUT_PROFILE
        if is_direct_mode:
            st.session_state.setdefault("direct_keywords", list(config.get("custom_keywords", [])))
            st.session_state.setdefault("kw_draft_input", "")

            def _add_keyword_from_draft() -> None:
                raw = str(st.session_state.get("kw_draft_input", ""))
                for tok in raw.split(","):
                    word = tok.strip()
                    if word and word not in st.session_state["direct_keywords"]:
                        st.session_state["direct_keywords"].append(word)
                st.session_state["kw_draft_input"] = ""

            def _remove_keyword(word_to_remove: str) -> None:
                st.session_state["direct_keywords"] = [
                    w for w in st.session_state["direct_keywords"] if w != word_to_remove
                ]

            def _clear_keywords() -> None:
                st.session_state["direct_keywords"] = []
                st.session_state["kw_draft_input"] = ""

            with c2:
                st.selectbox("커리큘럼 주차", ["직접 입력 모드 (주차 미사용)"], index=0, disabled=True)
            week_override = None
            with c3:
                in_col, add_col = st.columns([3.2, 1.0], vertical_alignment="bottom")
                with in_col:
                    st.text_input(
                        "키워드 입력 (단어 입력 후 Enter / 모바일 완료·다음)",
                        key="kw_draft_input",
                        placeholder="예: 반도체 입력 후 엔터 → 계속 추가",
                        on_change=_add_keyword_from_draft,
                    )
                with add_col:
                    st.button(
                        "+ 추가",
                        use_container_width=True,
                        on_click=_add_keyword_from_draft,
                    )
                keyword_mode = "replace"
                raw_keywords = ""

            added_kws: list[str] = st.session_state["direct_keywords"]
            if added_kws:
                st.caption("추가된 검색 키워드 (누르면 삭제):")
                cols_per_row = 5
                for start_i in range(0, len(added_kws), cols_per_row):
                    row_words = added_kws[start_i : start_i + cols_per_row]
                    tag_cols = st.columns(cols_per_row + 1)
                    for idx_in_row, word in enumerate(row_words):
                        tag_cols[idx_in_row].button(
                            f"#{word} ✕",
                            key=f"rm_kw_{start_i + idx_in_row}_{word}",
                            on_click=_remove_keyword,
                            args=(word,),
                            use_container_width=True,
                        )
                    if start_i + cols_per_row >= len(added_kws):
                        tag_cols[-1].button(
                            "전체 지우기",
                            key="clear_all_direct_kws",
                            on_click=_clear_keywords,
                            use_container_width=True,
                        )
            else:
                st.caption(
                    f"✏️ 단어를 하나씩 입력하고 **Enter(모바일: 다음/완료)**를 누르면 아래에 키워드가 차곡차곡 추가됩니다. "
                    f"*(매일 오전 6시 30분 자동 발송은 **{plan_now.topic_label}** 기준 유지)*"
                )
        else:
            weeks = profiles[selected_profile].get("weeks", [])
            week_options = ["자동 (이번 주)"] + [f"{w['week']}주차 · {w['title']}" for w in weeks]
            with c2:
                selected_week_label = st.selectbox("커리큘럼 주차", week_options, index=0)
            week_override = None if selected_week_label.startswith("자동") else int(selected_week_label.split("주차")[0])

            preview_plan = get_active_week_plan(config, profile_override=selected_profile, week_override=week_override)
            with c3:
                kw_col1, kw_col2 = st.columns([2.2, 1.1])
                with kw_col1:
                    raw_keywords = st.text_input(
                        "추가 키워드 입력 (선택 · 쉼표 구분)",
                        value="",
                        placeholder="비워두면 이번 주 커리큘럼 키워드 사용",
                    )
                with kw_col2:
                    keyword_mode_label = st.radio(
                        "키워드 적용",
                        ["주제+추가", "입력만"],
                        horizontal=True,
                    )
                    keyword_mode = "replace" if keyword_mode_label == "입력만" else "append"

            st.caption(
                f"📚 **{preview_plan.topic_label}** 기본 키워드: "
                + " · ".join(f"`#{k}`" for k in preview_plan.curriculum_keywords)
            )

        d1, d2, d3 = st.columns([1.2, 1.4, 2.4])
        now_kst = datetime.now(KST)
        today = now_kst.date()
        is_monday = now_kst.weekday() == 0
        period_options = [
            "최근 24시간",
            "주말 통합 (금·토·일·월)",
            "최근 3일",
            "최근 7일",
            "최근 30일",
            "전체",
            "직접 날짜 지정",
        ]
        with d1:
            period_preset = st.selectbox(
                "수집 기간",
                period_options,
                index=1 if is_monday else 0,
            )
        hours_val: int | None = None
        with d2:
            if period_preset == "최근 24시간":
                hours_val = 24
                date_from_val, date_to_val = None, None
            elif period_preset == "주말 통합 (금·토·일·월)":
                auto_h, _ = resolve_auto_collection_hours(now_kst)
                hours_val = auto_h if is_monday else 84
                date_from_val, date_to_val = None, None
            elif period_preset == "최근 3일":
                date_from_val, date_to_val = today - timedelta(days=2), today
            elif period_preset == "최근 7일":
                date_from_val, date_to_val = today - timedelta(days=6), today
            elif period_preset == "최근 30일":
                date_from_val, date_to_val = today - timedelta(days=29), today
            elif period_preset == "전체":
                date_from_val, date_to_val = None, None
            else:
                picked = st.date_input("시작일 ~ 종료일", value=(today - timedelta(days=2), today))
                if isinstance(picked, tuple) and len(picked) == 2:
                    date_from_val, date_to_val = picked[0], picked[1]
                else:
                    date_from_val, date_to_val = today - timedelta(days=2), today

            if period_preset != "직접 날짜 지정":
                if period_preset == "최근 24시간":
                    range_text = "현재 시각 기준 최근 24시간 이내"
                elif period_preset == "주말 통합 (금·토·일·월)":
                    range_text = f"금·토·일·월 오전 포함 (최근 {hours_val}시간)"
                else:
                    range_text = f"{date_from_val} ~ {date_to_val}" if date_from_val else "전체 기간"
                st.text_input("적용 수집 범위", value=range_text, disabled=True)

        with d3:
            press_catalog_names = [p.name for p in PRESS_CATALOG]
            default_press = [p for p in config.get("press_filter", DEFAULT_PRESS_NAMES) if p in press_catalog_names]
            selected_press = st.multiselect("지정 언론사", press_catalog_names, default=default_press)

        btn_c1, btn_c2, btn_c3 = st.columns([1.4, 1.6, 1.6])
        with btn_c1:
            search_clicked = st.button("🔍 뉴스 검색", type="primary", use_container_width=True)
        with btn_c2:
            mode_options = {
                f"친구에게 보내기 ({friend_names or '미선택'})": "friends",
                "나에게 보내기 (나와의 채팅)": "me",
                f"나 + 친구 둘 다 ({friend_names or '미선택'})": "both",
            }
            selected_mode_label = st.selectbox("카카오톡 전송 대상", list(mode_options.keys()), label_visibility="collapsed")
            kakao_mode = mode_options[selected_mode_label]
        with btn_c3:
            send_top_clicked = st.button(
                "💬 카카오톡 메시지 전송",
                use_container_width=True,
                disabled="search_data" not in st.session_state,
            )

    if search_clicked:
        if selected_profile == DIRECT_INPUT_PROFILE:
            # 엔터를 안 누르고 바로 검색 버튼을 누른 경우 입력창에 남은 단어도 자동 포함
            pending = str(st.session_state.get("kw_draft_input", ""))
            for tok in pending.split(","):
                word = tok.strip()
                if word and word not in st.session_state["direct_keywords"]:
                    st.session_state["direct_keywords"].append(word)
            custom_kws = list(st.session_state["direct_keywords"])
        else:
            custom_kws = [k.strip() for k in raw_keywords.split(",") if k.strip()]

        if selected_profile == DIRECT_INPUT_PROFILE and not custom_kws:
            st.warning("직접 입력 모드입니다. 검색할 키워드를 1개 이상 입력한 뒤 **[🔍 뉴스 검색]**을 눌러주세요.")
        else:
            with st.spinner("지정 언론사 뉴스를 수집하고 원문 핵심 한 문장을 요약하는 중입니다..."):
                try:
                    result = run_news_search(
                        config=config,
                        profile=selected_profile,
                        week_override=week_override,
                        custom_keywords=custom_kws,
                        keyword_mode=keyword_mode,
                        press_list=selected_press,
                        hours=hours_val,
                        date_from=date_from_val.isoformat() if date_from_val else None,
                        date_to=date_to_val.isoformat() if date_to_val else None,
                    )
                    st.session_state["search_data"] = result
                    st.session_state["selected_article_keys"] = set(result["selected_keys"])
                except Exception as exc:  # noqa: BLE001
                    st.error(f"검색 중 오류가 발생했습니다: {exc}")

    search_data = st.session_state.get("search_data")
    if not search_data:
        st.info("상단에서 키워드·수집 기간·언론사를 확인하고 **[🔍 뉴스 검색]** 버튼을 눌러주세요.")
        return

    articles: list[NewsArticle] = search_data["articles"]
    if not articles:
        st.warning("선택한 조건과 기간에 맞는 기사가 없습니다. 수집 기간을 넓히거나 키워드를 조정해 보세요.")
        return

    domestic, overseas = group_articles_by_region(articles)
    selected_key_set: set[str] = st.session_state.setdefault(
        "selected_article_keys",
        set(search_data.get("selected_keys", set())),
    )

    def _toggle_article(article_key: str, widget_key: str) -> None:
        if st.session_state.get(widget_key, False):
            st.session_state["selected_article_keys"].add(article_key)
        else:
            st.session_state["selected_article_keys"].discard(article_key)

    # 현재 선택된 기사 목록 계산 (권역 탭을 전환해도 다른 권역의 선택 상태 유지)
    selected_articles = [art for art in articles if art.unique_key in selected_key_set]
    if any(not a.summary for a in selected_articles):
        with st.spinner("추가 선택한 기사의 원문 핵심 요약을 생성하는 중..."):
            search_data["summary_method"] = enrich_articles_with_summaries(selected_articles)

    kakao_messages = (
        build_kakao_messages(
            articles=selected_articles,
            topic_label=search_data["topic_label"],
            press_names=search_data["press_names"],
            max_domestic=len(selected_articles),
            max_per_overseas_region=len(selected_articles),
        )
        if selected_articles
        else []
    )

    # 좌측 뉴스 결과 / 우측 카카오톡 미리보기
    left_col, right_col = st.columns([1.45, 1.0], gap="large")

    with left_col:
        st.subheader(f"수집 결과: {search_data['topic_label']} ({len(articles)}건)")
        m_cols = st.columns(2 + len(OVERSEAS_REGIONS))
        m_cols[0].metric("전체", len(articles))
        m_cols[1].metric("국내", len(domestic))
        for i, region in enumerate(OVERSEAS_REGIONS, start=2):
            m_cols[i].metric(region, len(overseas.get(region, [])))

        # 파일 다운로드 버튼 (오늘 검색 결과 + 누적 분석용 아카이브)
        archive_store = NewsArchiveStore()
        dl1, dl2, dl3, dl4 = st.columns([1, 1, 1, 1.3])
        today_str = datetime.now(KST).strftime("%Y-%m-%d")
        dl1.download_button(
            "⬇ 오늘 CSV",
            data=articles_to_csv_bytes(articles),
            file_name=f"news_{today_str}.csv",
            mime="text/csv",
            use_container_width=True,
        )
        dl2.download_button(
            "⬇ 오늘 Excel",
            data=articles_to_xlsx_bytes(articles),
            file_name=f"news_{today_str}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True,
        )
        dl3.download_button(
            "⬇ 오늘 JSON",
            data=json.dumps([a.to_dict() for a in articles], ensure_ascii=False, indent=2).encode("utf-8"),
            file_name=f"news_{today_str}.json",
            mime="application/json",
            use_container_width=True,
        )
        if archive_store.csv_path.exists():
            dl4.download_button(
                "📊 누적 아카이브 CSV",
                data=archive_store.csv_path.read_bytes(),
                file_name="news_archive.csv",
                mime="text/csv",
                use_container_width=True,
            )

        region_filter = st.radio(
            "권역 필터",
            ["전체", "국내", *OVERSEAS_REGIONS],
            horizontal=True,
            label_visibility="collapsed",
        )

        already_sent_keys = search_data.get("already_sent_keys", set())
        for idx, art in enumerate(articles):
            if region_filter == "국내" and art.scope == "해외":
                continue
            if region_filter in OVERSEAS_REGIONS and not (art.scope == "해외" and art.region == region_filter):
                continue

            is_sent = art.unique_key in already_sent_keys
            scope_tag = f"해외·{art.region}" if art.scope == "해외" else "국내"
            sent_label = " · `✅ 이미 전송됨`" if is_sent else ""
            with st.container(border=True):
                row_l, row_r = st.columns([0.08, 0.92])
                with row_l:
                    wkey = f"pick_{idx}"
                    st.checkbox(
                        "선택",
                        value=(art.unique_key in selected_key_set) and not is_sent,
                        key=wkey,
                        disabled=is_sent,
                        on_change=_toggle_article,
                        args=(art.unique_key, wkey),
                        label_visibility="collapsed",
                    )
                with row_r:
                    st.caption(
                        f"**[{scope_tag}]** `{art.category}` · **{art.press}** · {art.pub_date} · `#{art.keyword}`{sent_label}"
                    )
                    st.markdown(f"**[{art.title}]({art.display_url})**")
                    if art.summary:
                        st.markdown(f"▶ **핵심요약:** {art.summary}")
                    elif art.description:
                        st.caption(art.description)

    with right_col:
        if kakao_messages:
            render_kakao_chat_preview(
                kakao_messages,
                target_desc=selected_mode_label,
                summary_method=search_data.get("summary_method", "원문 핵심 요약"),
            )
            st.write("")
            send_bottom_clicked = st.button(
                "💬 위 내용 그대로 카카오톡 전송하기",
                type="primary",
                use_container_width=True,
            )
        else:
            st.info("왼쪽 목록에서 카카오톡으로 보낼 기사를 1건 이상 체크해 주세요.")
            send_bottom_clicked = False

    if send_top_clicked or send_bottom_clicked:
        if not selected_articles:
            st.error("전송할 기사를 1건 이상 선택해 주세요.")
        elif not notifier.is_configured:
            st.error("카카오톡 토큰이 설정되지 않았습니다. Streamlit Secrets를 확인해 주세요.")
        else:
            sent_store = SentHistoryStore()
            unsent_to_send, skipped_dupes = sent_store.filter_unsent(selected_articles)
            if not unsent_to_send:
                st.warning("선택한 기사가 모두 이미 전송된 기사입니다. (중복 발송이 차단되었습니다.)")
            else:
                enrich_articles_with_summaries(unsent_to_send)
                final_messages = build_kakao_messages(
                    articles=unsent_to_send,
                    topic_label=search_data["topic_label"],
                    press_names=search_data["press_names"],
                    max_domestic=len(unsent_to_send),
                    max_per_overseas_region=len(unsent_to_send),
                )
                with st.spinner(f"[{selected_mode_label}]로 카카오톡 전송 중..."):
                    try:
                        sent = notifier.send_digest(final_messages, mode=kakao_mode, dry_run=False)
                        for art in unsent_to_send:
                            art.sent_to_kakao = True
                        sent_store.record_sent(unsent_to_send)
                        NewsArchiveStore().upsert_articles(unsent_to_send)
                        search_data.setdefault("already_sent_keys", set()).update(
                            a.unique_key for a in unsent_to_send
                        )
                        extra_note = f" (이미 보낸 중복 {skipped_dupes}건 제외)" if skipped_dupes else ""
                        st.success(f"전송 완료! [{selected_mode_label}]로 {sent}개 메시지를 보냈습니다.{extra_note}")
                    except KakaoNotifierError as exc:
                        st.error(f"카카오톡 전송 실패: {exc}")


if __name__ == "__main__":
    main()

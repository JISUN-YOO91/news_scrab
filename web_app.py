"""네이버 뉴스 자동 수집 & 카카오톡 브리핑 웹 UI (FastAPI)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import schedule
import uvicorn

from classifier import DOMESTIC_SCOPE, OVERSEAS_REGIONS, OVERSEAS_SCOPE
from collector import supplement_overseas_regions
from curriculum import DEFAULT_CONFIG_PATH, DIRECT_INPUT_PROFILE, get_active_week_plan, load_config, save_config
from kakao_notifier import (
    DEFAULT_TOKEN_PATH,
    KakaoMessagePayload,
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
from storage import NewsArchiveStore, NewsStorage, group_articles_by_region, parse_output_formats
from summarizer import enrich_articles_with_summaries

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
KST = timezone(timedelta(hours=9))

load_dotenv(BASE_DIR / ".env")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("news_web")

app = FastAPI(title="네이버 뉴스 자동 수집 & 카카오톡 브리핑")
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# Pydantic 요청 모델
# ---------------------------------------------------------------------------
class SearchRequest(BaseModel):
    profile: str | None = None
    week: int | None = None
    custom_keywords: list[str] = Field(default_factory=list)
    keyword_mode: str = "append"  # append | replace
    press_list: list[str] = Field(default_factory=lambda: list(DEFAULT_PRESS_NAMES))
    hours: int | None = None  # 예: 24 (최근 24시간 정확한 필터)
    date_from: str | None = None  # YYYY-MM-DD
    date_to: str | None = None  # YYYY-MM-DD
    sort: str = "date"  # date | sim
    target_per_keyword: int = 8
    min_per_overseas_region: int = 2
    save_files: bool = True
    save_config_changes: bool = False


class ArticlePayload(BaseModel):
    collected_at: str = ""
    topic: str = ""
    scope: str = DOMESTIC_SCOPE
    region: str = DOMESTIC_SCOPE
    category: str = "사회"
    press: str = "기타"
    keyword: str = ""
    title: str
    description: str = ""
    pub_date: str = ""
    originallink: str = ""
    link: str = ""
    summary: str = ""


class KakaoPreviewRequest(BaseModel):
    articles: list[ArticlePayload]
    topic_label: str = ""
    press_names: list[str] = Field(default_factory=list)
    max_domestic: int = 10
    max_per_overseas_region: int = 10


class KakaoSendRequest(BaseModel):
    articles: list[ArticlePayload]
    topic_label: str = ""
    press_names: list[str] = Field(default_factory=list)
    mode: str = "friends"  # friends | me | both


class ConfigUpdateRequest(BaseModel):
    active_profile: str | None = None
    week_override: int | None = None
    use_auto_week: bool = False
    custom_keywords: list[str] | None = None
    custom_keyword_mode: str | None = None
    press_filter: list[str] | None = None
    schedule_time: str | None = None
    kakao_mode: str | None = None


class SchedulerToggleRequest(BaseModel):
    enabled: bool
    schedule_time: str | None = None


# ---------------------------------------------------------------------------
# 헬퍼 및 백그라운드 일일 스케줄러
# ---------------------------------------------------------------------------
def _make_naver_client() -> NaverNewsClient:
    load_dotenv(BASE_DIR / ".env", override=True)
    return NaverNewsClient(
        client_id=os.getenv("NAVER_CLIENT_ID", "").strip(),
        client_secret=os.getenv("NAVER_CLIENT_SECRET", "").strip(),
    )


def _make_kakao_notifier() -> KakaoNotifier:
    load_dotenv(BASE_DIR / ".env", override=True)
    return KakaoNotifier(
        rest_api_key=os.getenv("KAKAO_REST_API_KEY", ""),
        client_secret=os.getenv("KAKAO_CLIENT_SECRET", ""),
        access_token=os.getenv("KAKAO_ACCESS_TOKEN", ""),
        refresh_token=os.getenv("KAKAO_REFRESH_TOKEN", ""),
        token_path=DEFAULT_TOKEN_PATH,
    )


def _parse_iso_date(raw: str | None) -> date | None:
    if not raw or not raw.strip():
        return None
    return date.fromisoformat(raw.strip()[:10])


def filter_articles_by_date(
    articles: list[NewsArticle],
    date_from: str | None,
    date_to: str | None,
) -> list[NewsArticle]:
    """발행일(pub_date) 기준으로 수집 기간(date_from ~ date_to) 내의 기사만 남긴다."""
    start_d = _parse_iso_date(date_from)
    end_d = _parse_iso_date(date_to)
    if start_d is None and end_d is None:
        return articles

    filtered: list[NewsArticle] = []
    for art in articles:
        pub_d = _parse_iso_date(art.pub_date)
        if pub_d is None:
            continue
        if start_d is not None and pub_d < start_d:
            continue
        if end_d is not None and pub_d > end_d:
            continue
        filtered.append(art)
    return filtered


def _payloads_to_articles(items: list[ArticlePayload]) -> list[NewsArticle]:
    return [
        NewsArticle(
            collected_at=item.collected_at,
            topic=item.topic,
            scope=item.scope,
            region=item.region,
            category=item.category,
            press=item.press,
            keyword=item.keyword,
            title=item.title,
            description=item.description,
            pub_date=item.pub_date,
            originallink=item.originallink,
            link=item.link,
            summary=item.summary,
        )
        for item in items
    ]


def _serialize_kakao_messages(messages: list[KakaoMessagePayload]) -> list[dict[str, Any]]:
    return [
        {
            "label": m.label,
            "category": m.category,
            "one_line_summary": m.one_line_summary,
            "text": m.text,
            "url": m.url,
            "button_title": m.button_title,
            "char_count": len(m.text),
        }
        for m in messages
    ]


def _default_kakao_selected_keys(
    articles: list[NewsArticle],
    max_domestic: int = 3,
    max_per_overseas: int = 2,
) -> set[str]:
    domestic, overseas = group_articles_by_region(articles)
    keys: set[str] = {a.unique_key for a in domestic[:max_domestic]}
    for region in OVERSEAS_REGIONS:
        for art in overseas[region][:max_per_overseas]:
            keys.add(art.unique_key)
    return keys


def execute_search_pipeline(req: SearchRequest) -> dict[str, Any]:
    """웹 요청 또는 일일 자동 스케줄러에서 호출되는 공통 뉴스 수집 파이프라인."""
    config = load_config(DEFAULT_CONFIG_PATH)

    if req.save_config_changes:
        if req.profile and req.profile != DIRECT_INPUT_PROFILE:
            config["active_profile"] = req.profile
        config["week_override"] = req.week
        config["custom_keywords"] = [k.strip() for k in req.custom_keywords if k.strip()]
        config["custom_keyword_mode"] = req.keyword_mode
        if req.press_list:
            config["press_filter"] = [p.name for p in resolve_press_names(req.press_list)]
        save_config(config, DEFAULT_CONFIG_PATH)

    plan = get_active_week_plan(
        config=config,
        profile_override=req.profile,
        week_override=req.week,
        cli_keywords=req.custom_keywords,
        cli_keyword_mode=req.keyword_mode,
    )

    allowed_press = resolve_press_names(req.press_list) if req.press_list else []
    press_names = [p.name for p in allowed_press]
    client = _make_naver_client()

    all_fetched: list[NewsArticle] = []
    sim_rank_keys: set[str] = set()
    has_time_filter = bool(req.hours or req.date_from or req.date_to)
    for kw in plan.effective_keywords:
        try:
            recent_batch = client.search_news_by_press(
                keyword=kw,
                allowed_press=allowed_press,
                target_count=max(req.target_per_keyword, 12 if has_time_filter else req.target_per_keyword),
                sort="date",
                topic=plan.topic_label,
                max_pages=2,
            )
            sim_batch = client.search_news_by_press(
                keyword=kw,
                allowed_press=allowed_press,
                target_count=max(6, req.target_per_keyword // 2),
                sort="sim",
                topic=plan.topic_label,
                max_pages=1,
            )
            sim_rank_keys.update(a.unique_key for a in sim_batch if a.unique_key)
            all_fetched.extend(recent_batch + sim_batch)
        except NaverNewsAPIError as exc:
            logger.warning("키워드 '%s' 조회 실패: %s", kw, exc)

    # 최근 N시간 또는 날짜 범위 필터 적용
    if req.hours and req.hours > 0:
        all_fetched = filter_articles_by_hours(all_fetched, hours=req.hours)
    else:
        all_fetched = filter_articles_by_date(all_fetched, req.date_from, req.date_to)

    # 해외 5권역 보충 수집
    extra = supplement_overseas_regions(
        client=client,
        existing_articles=all_fetched,
        allowed_press=allowed_press,
        plan=plan,
        min_per_region=req.min_per_overseas_region,
        sort=req.sort,
        logger=logger,
    )
    if req.hours and req.hours > 0:
        extra = filter_articles_by_hours(extra, hours=req.hours)
    else:
        extra = filter_articles_by_date(extra, req.date_from, req.date_to)
    all_fetched.extend(extra)

    # 배치 내 중복 제거
    storage = NewsStorage(output_dir=BASE_DIR / os.getenv("OUTPUT_DIR", "data"))
    deduped, duplicate_count = storage.deduplicate(all_fetched, use_history=False)

    # 중요도·관심도 + 최신성 종합 랭킹 정렬
    deduped = rank_articles(deduped, sim_rank_keys=sim_rank_keys)

    # 보낼 기사를 포함해 수집된 모든 기사의 원문 본문 + 핵심 한 문장 요약 생성
    summary_method = enrich_articles_with_summaries(deduped)

    saved_files: list[str] = []
    if req.save_files and deduped:
        formats = parse_output_formats(os.getenv("OUTPUT_FORMAT", "csv,json,xlsx"))
        saved_paths = storage.save(
            deduped,
            formats=formats,
            topic_label=plan.topic_label,
            press_names=press_names,
        )
        saved_files = [p.name for p in saved_paths]
        NewsArchiveStore().upsert_articles(deduped)

    domestic, overseas = group_articles_by_region(deduped)
    kakao_cfg = config.get("kakao", {})
    max_dom = int(kakao_cfg.get("max_domestic", 3))
    max_ov = int(kakao_cfg.get("max_per_overseas_region", 2))

    # 이미 카카오톡으로 발송된 기사는 자동 추천 선택에서 제외 (동일 사건/내용 겹침 방지 포함)
    sent_store = SentHistoryStore()
    unsent_ranked, _ = sent_store.filter_unsent(deduped)
    recommended_articles = select_top_diverse_articles(
        unsent_ranked,
        max_domestic=max_dom,
        max_per_overseas=max_ov,
    )
    selected_keys = {a.unique_key for a in recommended_articles}

    selected_articles = [a for a in deduped if a.unique_key in selected_keys]
    kakao_messages = build_kakao_messages(
        articles=selected_articles,
        topic_label=plan.topic_label,
        press_names=press_names,
        max_domestic=max(max_dom, len(selected_articles)),
        max_per_overseas_region=max(max_ov, len(selected_articles)),
    )

    articles_json = []
    for idx, art in enumerate(deduped):
        row = art.to_dict()
        row["id"] = idx
        row["display_url"] = art.display_url
        row["already_sent"] = sent_store.is_already_sent(art)
        row["selected_for_kakao"] = art.unique_key in selected_keys
        articles_json.append(row)

    return {
        "topic_label": plan.topic_label,
        "profile_name": plan.profile_name,
        "week_number": plan.week_number,
        "topic_title": plan.topic_title,
        "curriculum_keywords": plan.curriculum_keywords,
        "effective_keywords": plan.effective_keywords,
        "press_names": press_names,
        "date_from": req.date_from,
        "date_to": req.date_to,
        "duplicate_count": duplicate_count,
        "counts": {
            "total": len(deduped),
            "domestic": len(domestic),
            "overseas": sum(len(v) for v in overseas.values()),
            "regions": {r: len(overseas[r]) for r in OVERSEAS_REGIONS},
        },
        "articles": articles_json,
        "kakao_preview": _serialize_kakao_messages(kakao_messages),
        "summary_method": summary_method,
        "saved_files": saved_files,
    }


class DailyWebScheduler:
    """웹 UI가 실행 중일 때 백그라운드에서 매일(24시간 주기) 자동 수집+전송을 수행."""

    def __init__(self) -> None:
        self.enabled: bool = False
        self.schedule_time: str = "06:30"
        self.last_run_at: str | None = None
        self.last_status: str = "대기 중"
        self._lock = threading.Lock()
        self._runner = schedule.Scheduler()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def configure(self, enabled: bool, schedule_time: str) -> None:
        with self._lock:
            self.enabled = enabled
            self.schedule_time = schedule_time
            self._runner.clear()
            if enabled:
                self._runner.every().day.at(schedule_time).do(self._run_daily_job)
                self.last_status = f"활성화됨 (매일 {schedule_time})"
            else:
                self.last_status = "비활성화됨"

    def _run_daily_job(self) -> None:
        logger.info("[자동 스케줄러] 일일 뉴스 수집 및 카카오톡 전송 시작")
        try:
            config = load_config(DEFAULT_CONFIG_PATH)
            today = datetime.now(KST).date()
            yesterday = today - timedelta(days=1)
            auto_hours, _ = resolve_auto_collection_hours()
            result = execute_search_pipeline(
                SearchRequest(
                    profile=config.get("active_profile"),
                    week=config.get("week_override"),
                    custom_keywords=config.get("custom_keywords", []),
                    keyword_mode=config.get("custom_keyword_mode", "append"),
                    press_list=config.get("press_filter", DEFAULT_PRESS_NAMES),
                    hours=auto_hours,
                    save_files=True,
                )
            )
            notifier = _make_kakao_notifier()
            selected_payloads = [
                ArticlePayload(**{k: v for k, v in a.items() if k in ArticlePayload.model_fields})
                for a in result["articles"]
                if a.get("selected_for_kakao") and not a.get("already_sent")
            ]
            if selected_payloads and notifier.is_configured:
                selected_articles = _payloads_to_articles(selected_payloads)
                sent_store = SentHistoryStore()
                unsent_articles, _ = sent_store.filter_unsent(selected_articles)
                if not unsent_articles:
                    self.last_status = "미발송 신규 기사 없음 (중복 제외)"
                    return
                enrich_articles_with_summaries(unsent_articles)
                messages = build_kakao_messages(
                    articles=unsent_articles,
                    topic_label=result["topic_label"],
                    press_names=result["press_names"],
                    max_domestic=10,
                    max_per_overseas_region=10,
                )
                mode = str(config.get("kakao", {}).get("mode", "friends"))
                sent = notifier.send_digest(messages, mode=mode, dry_run=False)
                sent_store.record_sent(unsent_articles)
                self.last_status = f"성공 (수집 {result['counts']['total']}건, 카톡 {sent}건 전송)"
            else:
                self.last_status = f"수집 완료 ({result['counts']['total']}건, 카톡 미전송)"
        except Exception as exc:  # noqa: BLE001
            logger.error("[자동 스케줄러] 오류: %s", exc)
            self.last_status = f"오류: {exc}"
        finally:
            self.last_run_at = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")

    def _loop(self) -> None:
        while True:
            with self._lock:
                if self.enabled:
                    self._runner.run_pending()
            time.sleep(15)

    def status_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "schedule_time": self.schedule_time,
            "last_run_at": self.last_run_at,
            "last_status": self.last_status,
        }


daily_scheduler = DailyWebScheduler()


@app.on_event("startup")
def _init_scheduler() -> None:
    try:
        cfg = load_config(DEFAULT_CONFIG_PATH)
        daily_scheduler.configure(
            enabled=True,
            schedule_time=str(cfg.get("schedule_time", "08:00")),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("초기 스케줄러 로드 실패: %s", exc)


# ---------------------------------------------------------------------------
# API 엔드포인트
# ---------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def serve_index() -> HTMLResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="static/index.html 파일을 찾을 수 없습니다.")
    return HTMLResponse(index_path.read_text(encoding="utf-8"))


@app.get("/api/config")
def get_config_api() -> dict[str, Any]:
    config = load_config(DEFAULT_CONFIG_PATH)
    plan = get_active_week_plan(config)
    notifier = _make_kakao_notifier()

    profiles_meta = {
        name: {
            "description": pdata.get("description", ""),
            "weeks": [
                {
                    "week": w["week"],
                    "title": w["title"],
                    "keywords": w.get("keywords", []),
                }
                for w in pdata.get("weeks", [])
            ],
        }
        for name, pdata in config.get("profiles", {}).items()
    }

    today = datetime.now(KST).date()
    return {
        "active_profile": plan.profile_name,
        "week_override": config.get("week_override"),
        "active_week": {
            "week_number": plan.week_number,
            "total_weeks": plan.total_weeks,
            "topic_title": plan.topic_title,
            "topic_label": plan.topic_label,
            "curriculum_keywords": plan.curriculum_keywords,
            "custom_keywords": plan.custom_keywords,
            "effective_keywords": plan.effective_keywords,
        },
        "custom_keyword_mode": config.get("custom_keyword_mode", "append"),
        "press_filter": config.get("press_filter", DEFAULT_PRESS_NAMES),
        "press_catalog": [p.name for p in PRESS_CATALOG],
        "schedule_time": config.get("schedule_time", "08:00"),
        "profiles": profiles_meta,
        "today": today.isoformat(),
        "default_date_from": (today - timedelta(days=2)).isoformat(),
        "kakao": {
            "configured": notifier.is_configured,
            "mode": config.get("kakao", {}).get("mode", "friends"),
            "receiver_names": notifier.receiver_names,
            "max_domestic": int(config.get("kakao", {}).get("max_domestic", 3)),
            "max_per_overseas_region": int(config.get("kakao", {}).get("max_per_overseas_region", 2)),
        },
        "scheduler": daily_scheduler.status_dict(),
    }


@app.post("/api/config")
def update_config_api(req: ConfigUpdateRequest) -> dict[str, Any]:
    config = load_config(DEFAULT_CONFIG_PATH)

    if req.active_profile is not None and req.active_profile != DIRECT_INPUT_PROFILE:
        if req.active_profile not in config.get("profiles", {}):
            raise HTTPException(status_code=400, detail="존재하지 않는 프로필입니다.")
        config["active_profile"] = req.active_profile

    if req.use_auto_week:
        config["week_override"] = None
    elif req.week_override is not None:
        config["week_override"] = req.week_override

    if req.custom_keywords is not None:
        config["custom_keywords"] = [k.strip() for k in req.custom_keywords if k.strip()]

    if req.custom_keyword_mode in {"append", "replace"}:
        config["custom_keyword_mode"] = req.custom_keyword_mode

    if req.press_filter is not None:
        try:
            config["press_filter"] = [p.name for p in resolve_press_names(req.press_filter)]
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if req.schedule_time:
        config["schedule_time"] = req.schedule_time
        daily_scheduler.configure(enabled=daily_scheduler.enabled, schedule_time=req.schedule_time)

    if req.kakao_mode in {"friends", "me", "both"}:
        config.setdefault("kakao", {})["mode"] = req.kakao_mode

    save_config(config, DEFAULT_CONFIG_PATH)
    return {"ok": True, "config": get_config_api()}


@app.post("/api/search")
def search_news_api(req: SearchRequest) -> dict[str, Any]:
    try:
        return execute_search_pipeline(req)
    except (ValueError, NaverNewsAPIError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/kakao/preview")
def kakao_preview_api(req: KakaoPreviewRequest) -> dict[str, Any]:
    articles = _payloads_to_articles(req.articles)
    summary_method = enrich_articles_with_summaries(articles)
    messages = build_kakao_messages(
        articles=articles,
        topic_label=req.topic_label,
        press_names=req.press_names,
        max_domestic=req.max_domestic,
        max_per_overseas_region=req.max_per_overseas_region,
    )
    return {
        "kakao_preview": _serialize_kakao_messages(messages),
        "summary_method": summary_method,
    }


@app.post("/api/kakao/send")
def kakao_send_api(req: KakaoSendRequest) -> dict[str, Any]:
    if not req.articles:
        raise HTTPException(status_code=400, detail="전송할 기사를 1건 이상 선택해 주세요.")

    notifier = _make_kakao_notifier()
    if not notifier.is_configured:
        raise HTTPException(
            status_code=400,
            detail="카카오톡 토큰이 설정되지 않았습니다. 먼저 kakao_auth.py로 인증을 완료해 주세요.",
        )

    articles = _payloads_to_articles(req.articles)
    sent_store = SentHistoryStore()
    unsent_articles, skipped_dupes = sent_store.filter_unsent(articles)
    if not unsent_articles:
        raise HTTPException(
            status_code=400,
            detail=f"선택한 기사 {len(articles)}건이 모두 이미 카카오톡으로 발송된 기사입니다. (중복 발송 차단됨)",
        )

    enrich_articles_with_summaries(unsent_articles)
    messages = build_kakao_messages(
        articles=unsent_articles,
        topic_label=req.topic_label,
        press_names=req.press_names,
        max_domestic=len(unsent_articles),
        max_per_overseas_region=len(unsent_articles),
    )

    try:
        sent_count = notifier.send_digest(messages, mode=req.mode, dry_run=False)
        for art in unsent_articles:
            art.sent_to_kakao = True
        sent_store.record_sent(unsent_articles)
        NewsArchiveStore().upsert_articles(unsent_articles)
    except (KakaoNotifierError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    target_label = {
        "friends": f"친구 ({', '.join(notifier.receiver_names) or '미지정'})",
        "me": "나와의 채팅",
        "both": f"나와의 채팅 + 친구 ({', '.join(notifier.receiver_names) or '미지정'})",
    }.get(req.mode, req.mode)

    return {
        "ok": True,
        "sent_count": sent_count,
        "message_cards": len(messages),
        "skipped_duplicates": skipped_dupes,
        "target_label": target_label,
    }


@app.post("/api/scheduler/toggle")
def toggle_scheduler_api(req: SchedulerToggleRequest) -> dict[str, Any]:
    config = load_config(DEFAULT_CONFIG_PATH)
    schedule_time = req.schedule_time or str(config.get("schedule_time", "08:00"))
    config["schedule_time"] = schedule_time
    save_config(config, DEFAULT_CONFIG_PATH)
    daily_scheduler.configure(enabled=req.enabled, schedule_time=schedule_time)
    return {"ok": True, "scheduler": daily_scheduler.status_dict()}


@app.get("/api/download/{filename}")
def download_file_api(filename: str) -> FileResponse:
    safe_name = Path(filename).name
    data_dir = (BASE_DIR / os.getenv("OUTPUT_DIR", "data")).resolve()
    target = (data_dir / safe_name).resolve()
    if not str(target).startswith(str(data_dir)) or not target.exists():
        raise HTTPException(status_code=404, detail="파일을 찾을 수 없습니다.")
    return FileResponse(path=str(target), filename=safe_name)


if __name__ == "__main__":
    uvicorn.run("web_app:app", host="127.0.0.1", port=8000, reload=False)

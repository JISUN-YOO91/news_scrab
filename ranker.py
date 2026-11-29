"""기사 중요도·관심도 + 최신성 종합 랭킹 및 최근 N시간 필터링 모듈."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import math
import re
from typing import Iterable

from classifier import OVERSEAS_REGIONS, OVERSEAS_SCOPE
from naver_news_client import NewsArticle

KST = timezone(timedelta(hours=9))
_TOKEN_RE = re.compile(r"[가-힣]{2,}|[A-Za-z0-9]{2,}")
_COMMON_NEWS_STOPWORDS: set[str] = {
    "있다",
    "있는",
    "했다",
    "하는",
    "한다",
    "된다",
    "됐다",
    "위한",
    "대한",
    "통해",
    "대해",
    "관련",
    "따르면",
    "밝혔다",
    "말했다",
    "전했다",
    "것으로",
    "이번",
    "지난",
    "오늘",
    "이날",
    "오전",
    "오후",
    "기자",
    "뉴스",
    "보도",
    "사진",
    "한국",
    "국내",
    "해외",
    "정부",
    "국회",
    "미국",
    "중국",
    "일본",
    "유럽",
    "인권",
    "기본권",
    "차별",
    "경제",
    "사회",
    "정치",
    "문제",
    "논란",
    "발표",
    "추진",
    "계획",
    "예정",
    "상황",
    "가운데",
    "이상",
    "이하",
    "에서",
    "으로",
    "까지",
    "부터",
    "라며",
    "라고",
    "했다며",
    "한겨레",
    "중앙일보",
    "경향신문",
    "jtbc",
}
_LOW_VALUE_MARKERS: tuple[str, ...] = (
    "[만평]",
    "[포토]",
    "[사진]",
    "[영상]",
    "[인사]",
    "[부고]",
    "[부음]",
    "[동정]",
    "[알림]",
    "[화보]",
    "오늘의 날씨",
    "운세",
    "퀴즈",
)
_HIGH_IMPORTANCE_MARKERS: tuple[str, ...] = (
    "단독",
    "속보",
    "긴급",
    "통과",
    "발표",
    "합의",
    "판결",
    "선고",
    "개정",
    "전망",
    "위기",
    "정상회담",
    "기준금리",
    "대법원",
    "헌법재판소",
    "유엔",
)


def parse_pub_datetime(pub_date: str) -> datetime | None:
    """'YYYY-MM-DD HH:MM:SS' 형식의 KST 발행 시각을 datetime으로 변환한다."""
    if not pub_date or not pub_date.strip():
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(pub_date.strip()[:19], fmt)
            return dt.replace(tzinfo=KST)
        except ValueError:
            continue
    return None


def filter_articles_by_hours(
    articles: Iterable[NewsArticle],
    hours: int | None,
    now: datetime | None = None,
) -> list[NewsArticle]:
    """발행 시각 기준으로 최근 N시간 이내에 작성된 기사만 남긴다."""
    if hours is None or hours <= 0:
        return list(articles)
    current = now or datetime.now(KST)
    cutoff = current - timedelta(hours=hours)
    result: list[NewsArticle] = []
    for art in articles:
        dt = parse_pub_datetime(art.pub_date)
        if dt is not None and dt >= cutoff:
            result.append(art)
    return result


def resolve_auto_collection_hours(
    now: datetime | None = None,
    default_hours: int = 24,
) -> tuple[int, str]:
    """요일별 자동 수집 기간(시간)을 계산한다.

    - 월요일(weekday == 0): 직전 금요일 00:00 ~ 월요일 현재 시각 (금·토·일·월 오전 주말 통합 수집)
    - 화~일요일: 최근 default_hours시간 (기본 24시간)
    """
    current = (now or datetime.now(KST)).astimezone(KST)
    if current.weekday() == 0:
        friday_start = (current - timedelta(days=3)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        hours = max(72, math.ceil((current - friday_start).total_seconds() / 3600.0))
        return hours, f"월요일 주말 통합(금·토·일·월 오전, 최근 {hours}시간)"
    return default_hours, f"최근 {default_hours}시간"


def normalize_title_tokens(title: str) -> set[str]:
    return {w.lower() for w in _TOKEN_RE.findall(title or "")}


def _extract_content_tokens(text: str) -> set[str]:
    return {
        w.lower()
        for w in _TOKEN_RE.findall(text or "")
        if w.lower() not in _COMMON_NEWS_STOPWORDS and len(w) >= 2
    }


def titles_are_similar(title_a: str, title_b: str, threshold: float = 0.45) -> bool:
    """두 기사 제목이 같은 사건을 다루는 유사 기사인지 판별한다."""
    tokens_a = _extract_content_tokens(title_a) or normalize_title_tokens(title_a)
    tokens_b = _extract_content_tokens(title_b) or normalize_title_tokens(title_b)
    if not tokens_a or not tokens_b:
        return False
    inter = len(tokens_a & tokens_b)
    union = len(tokens_a | tokens_b)
    min_len = min(len(tokens_a), len(tokens_b))
    jaccard = inter / union
    overlap = inter / min_len
    return jaccard >= threshold or (inter >= 3 and overlap >= 0.55)


def texts_describe_same_story(
    title_a: str,
    body_a: str,
    title_b: str,
    body_b: str,
) -> bool:
    """제목 + 요약/본문 전체를 비교해 언론사가 달라도 동일한 사건·내용인지 판별한다."""
    if titles_are_similar(title_a, title_b, threshold=0.40):
        return True

    tok_a = _extract_content_tokens(f"{title_a} {body_a}")
    tok_b = _extract_content_tokens(f"{title_b} {body_b}")
    if len(tok_a) < 3 or len(tok_b) < 3:
        return False

    shared = tok_a & tok_b
    inter = len(shared)
    union = len(tok_a | tok_b)
    min_len = min(len(tok_a), len(tok_b))
    jaccard = inter / union
    overlap = inter / min_len

    # 요약·본문 핵심 명사가 다수 겹치면 같은 사건 기사로 판단
    if jaccard >= 0.28 or (inter >= 5 and overlap >= 0.42):
        return True

    # 제목 핵심어 중 2개 이상이 상대 기사의 제목+요약에도 그대로 등장하고 전체 공유어가 4개 이상이면 동일 이슈
    title_tok_a = _extract_content_tokens(title_a)
    title_tok_b = _extract_content_tokens(title_b)
    cross_hits = len((title_tok_a & tok_b) | (title_tok_b & tok_a))
    if cross_hits >= 3 and inter >= 4:
        return True

    return False


def articles_are_same_story(art_a: NewsArticle, art_b: NewsArticle) -> bool:
    """두 NewsArticle이 동일한 사건·내용을 다루고 있는지 확인한다."""
    if art_a.unique_key and art_a.unique_key == art_b.unique_key:
        return True
    body_a = f"{art_a.summary} {art_a.description}"
    body_b = f"{art_b.summary} {art_b.description}"
    return texts_describe_same_story(art_a.title, body_a, art_b.title, body_b)


def score_article(
    article: NewsArticle,
    topic_token_freq: Counter[str],
    sim_rank_keys: set[str],
    now: datetime,
) -> float:
    """기사의 최신성 + 관심도(화제성·교차보도·정확도) + 중요성을 종합 점수화한다."""
    score = 0.0

    # 1. 최신성 점수 (최근 24시간 기사 강력 우대)
    pub_dt = parse_pub_datetime(article.pub_date)
    if pub_dt is not None:
        age_hours = max(0.0, (now - pub_dt).total_seconds() / 3600.0)
        if age_hours <= 6:
            score += 8.0
        elif age_hours <= 12:
            score += 7.0
        elif age_hours <= 24:
            score += 6.0
        elif age_hours <= 48:
            score += 3.0
        elif age_hours <= 72:
            score += 1.0
        else:
            score -= min(6.0, age_hours / 48.0)

    # 2. 네이버 정확도/관련도(sim) 상위 노출 보너스 (관심도/주요성 지표)
    if article.unique_key in sim_rank_keys:
        score += 3.5

    # 3. 교차 보도 화제성 점수 (여러 기사/언론사에서 공통으로 다룬 핵심 이슈)
    tokens = normalize_title_tokens(article.title)
    if tokens:
        shared_hits = sum(1 for tok in tokens if topic_token_freq[tok] >= 2)
        score += min(4.0, shared_hits * 0.9)

    # 4. 복수 커리큘럼 키워드에 동시 적중한 기사 보너스
    kw_count = len([k for k in article.keyword.split(",") if k.strip()])
    if kw_count >= 2:
        score += 1.5 * (kw_count - 1)

    # 5. 주요 기사 시그널 가점 / 단신·만평·부고 감점
    title = article.title or ""
    if any(m in title for m in _HIGH_IMPORTANCE_MARKERS):
        score += 1.5
    if any(m in title for m in _LOW_VALUE_MARKERS):
        score -= 6.0

    # 6. 요약 정보가 충실한 기사 소폭 가점
    if len(article.description or "") >= 60:
        score += 0.5

    return round(score, 3)


def rank_articles(
    articles: list[NewsArticle],
    sim_rank_keys: set[str] | None = None,
    now: datetime | None = None,
) -> list[NewsArticle]:
    """기사 목록을 (중요도·관심도 + 최신성) 종합 점수 내림차순으로 정렬한다."""
    if not articles:
        return []

    current = now or datetime.now(KST)
    sim_keys = sim_rank_keys or set()

    token_freq: Counter[str] = Counter()
    for art in articles:
        for tok in normalize_title_tokens(art.title):
            token_freq[tok] += 1

    scored = [
        (score_article(art, token_freq, sim_keys, current), art.pub_date, art)
        for art in articles
    ]
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in scored]


def select_top_diverse_articles(
    ranked_articles: list[NewsArticle],
    max_domestic: int = 3,
    max_per_overseas: int = 2,
) -> list[NewsArticle]:
    """랭킹 상위 기사 중 동일 사건·내용 중복을 철저히 피해 국내/해외 권역별 대표 기사를 선별한다."""
    selected: list[NewsArticle] = []
    domestic_count = 0
    overseas_counts: dict[str, int] = {r: 0 for r in OVERSEAS_REGIONS}

    for art in ranked_articles:
        if any(articles_are_same_story(art, picked) for picked in selected):
            continue

        if art.scope == OVERSEAS_SCOPE and art.region in overseas_counts:
            if overseas_counts[art.region] < max_per_overseas:
                selected.append(art)
                overseas_counts[art.region] += 1
        else:
            if domestic_count < max_domestic:
                selected.append(art)
                domestic_count += 1

    return selected

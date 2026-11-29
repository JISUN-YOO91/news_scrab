"""기사 중요도·관심도 + 최신성 종합 랭킹 및 최근 N시간 필터링 모듈."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import re
from typing import Iterable

from classifier import OVERSEAS_REGIONS, OVERSEAS_SCOPE
from naver_news_client import NewsArticle

KST = timezone(timedelta(hours=9))
_TOKEN_RE = re.compile(r"[가-힣]{2,}|[A-Za-z0-9]{2,}")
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


def normalize_title_tokens(title: str) -> set[str]:
    return {w.lower() for w in _TOKEN_RE.findall(title or "")}


def titles_are_similar(title_a: str, title_b: str, threshold: float = 0.55) -> bool:
    """두 기사 제목이 같은 사건을 다루는 유사 기사인지 자카드 유사도로 판별한다."""
    tokens_a = normalize_title_tokens(title_a)
    tokens_b = normalize_title_tokens(title_b)
    if not tokens_a or not tokens_b:
        return False
    inter = len(tokens_a & tokens_b)
    union = len(tokens_a | tokens_b)
    return (inter / union) >= threshold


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
    """랭킹 상위 기사 중 유사 제목 중복을 피해 국내/해외 권역별 대표 기사를 선별한다."""
    selected: list[NewsArticle] = []
    domestic_count = 0
    overseas_counts: dict[str, int] = {r: 0 for r in OVERSEAS_REGIONS}

    for art in ranked_articles:
        if any(titles_are_similar(art.title, picked.title) for picked in selected):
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

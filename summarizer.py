"""기사 원문 전체 수집 및 핵심 한 문장 요약 모듈 (LLM + 원문 기반 추출 요약 지원)."""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import re
from typing import Iterable

from bs4 import BeautifulSoup
import requests

from naver_news_client import NewsArticle

logger = logging.getLogger("news_summarizer")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)

_BYLINE_RE = re.compile(
    r"(\[[^\]]{1,30}\]|\([^\)]{1,25}기자[^\)]*\)|[가-힣]{2,4}\s*기자\s*=\s*|"
    r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}|무단\s*전재.*|ⓒ\s*.*|사진\s*=\s*\S+)"
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[다요까죠됨함음임]\.)\s+|(?<=[.!?])\s+|\n+")
_WORD_RE = re.compile(r"[가-힣]{2,}|[A-Za-z0-9]{2,}")
_STOPWORDS: set[str] = {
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
    "연합뉴스",
    "한겨레",
    "중앙일보",
    "경향신문",
    "JTBC",
}

# 프로세스 내 URL별 요약 캐시: (summary, method, content)
_SUMMARY_CACHE: dict[str, tuple[str, str, str]] = {}
MAX_ARCHIVE_CONTENT_CHARS = 3000


def fetch_article_content(url: str, timeout: int = 6) -> tuple[str, str]:
    """기사 URL에서 (기자 소제목 요약, 원문 본문 전체)를 추출한다."""
    if not url:
        return "", ""

    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
        if resp.status_code != 200:
            return "", ""
    except requests.RequestException:
        return "", ""

    soup = BeautifulSoup(resp.text, "html.parser")

    # 네이버 뉴스 기사 상단 기자 요약문(부제) 확인
    subtitle = ""
    sub_el = soup.select_one("strong.media_end_summary")
    if sub_el:
        subtitle = " ".join(sub_el.get_text(" ", strip=True).split())

    # 본문 컨테이너 탐색 (네이버 뉴스 표준 선택자 -> 일반 언론사 article 태그 순)
    body_el = (
        soup.select_one("#dic_area")
        or soup.select_one("#newsct_article")
        or soup.select_one("#articeBody")
        or soup.select_one("article")
    )
    if not body_el:
        return subtitle, ""

    # 불필요 요소(이미지 캡션, 스크립트, 광고, 기자 요약 중복) 제거
    for tag in body_el.select(
        "script, style, .img_desc, .end_photo_org, .media_end_summary, .byline, figure, figcaption"
    ):
        tag.decompose()

    raw_text = body_el.get_text("\n", strip=True)
    lines = []
    for line in raw_text.splitlines():
        cleaned = _BYLINE_RE.sub("", line).strip()
        cleaned = re.sub(r"\s+", " ", cleaned)
        if len(cleaned) >= 12:
            lines.append(cleaned)

    return subtitle, "\n".join(lines)


def _summarize_with_gemini(title: str, body: str, api_key: str, max_chars: int = 58) -> str:
    """Gemini API로 원문 전체를 한 문장 핵심 요약한다."""
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-2.5-flash:generateContent?key={api_key}"
    )
    prompt = (
        "아래 한국어 뉴스 기사의 원문 전체를 읽고, 핵심 내용을 중학생도 이해하기 쉽게 "
        f"공백 포함 {max_chars}자 이내의 **완결된 한 문장**으로 요약해 주세요.\n"
        "규칙:\n"
        "- 말줄임표(... 또는 …) 절대 사용 금지\n"
        "- '이 기사는~' 같은 메타 표현 금지, 바로 핵심 사실만 간결하게 작성\n"
        "- 한 문장만 출력 (따옴표·번호·머리말 없이)\n\n"
        f"제목: {title}\n"
        f"본문:\n{body[:3500]}"
    )
    try:
        resp = requests.post(
            url,
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.2, "maxOutputTokens": 120},
            },
            timeout=12,
        )
        if resp.status_code != 200:
            return ""
        data = resp.json()
        text = (
            data.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "")
        )
        cleaned = " ".join(text.strip().strip('"“”\'').splitlines()).strip()
        return cleaned if len(cleaned) >= 10 else ""
    except (requests.RequestException, ValueError, IndexError, KeyError):
        return ""


def _summarize_with_openai(title: str, body: str, api_key: str, max_chars: int = 58) -> str:
    """OpenAI API로 원문 전체를 한 문장 핵심 요약한다."""
    try:
        resp = requests.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": "gpt-4o-mini",
                "temperature": 0.2,
                "max_tokens": 120,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            f"한국어 뉴스 원문 전체의 핵심을 공백 포함 {max_chars}자 이내의 "
                            "완결된 한 문장으로 요약하세요. 말줄임표(...)와 머리말 없이 문장만 출력하세요."
                        ),
                    },
                    {"role": "user", "content": f"제목: {title}\n본문:\n{body[:3500]}"},
                ],
            },
            timeout=12,
        )
        if resp.status_code != 200:
            return ""
        text = resp.json()["choices"][0]["message"]["content"]
        cleaned = " ".join(text.strip().strip('"“”\'').splitlines()).strip()
        return cleaned if len(cleaned) >= 10 else ""
    except (requests.RequestException, ValueError, KeyError, IndexError):
        return ""


def _clean_sentence_end(sentence: str, max_chars: int) -> str:
    """문장이 길면 괄호 부연을 줄이고, 온전한 문장/쉼표 경계에서 깔끔하게 정리한다."""
    s = " ".join(sentence.split()).strip(" -·•▶■□★")
    if len(s) <= max_chars:
        return s

    # 괄호 부연 설명을 먼저 제거해 핵심만 압축
    compact = re.sub(r"\([^)]{3,}\)", "", s)
    compact = re.sub(r"\s+", " ", compact).strip()
    if len(compact) <= max_chars:
        return compact

    # 완결된 문장 끝(다. / 요. / .)이 한도 안에 있으면 거기서 끊는다
    for sep in ("다. ", "요. ", "까. ", ". "):
        idx = compact.rfind(sep, 16, max_chars)
        if idx != -1:
            return compact[: idx + len(sep.strip())].strip()

    # 쉼표 경계 확인
    comma_idx = compact.rfind(", ", 20, max_chars)
    if comma_idx != -1:
        cand = compact[:comma_idx].strip(" ,·\"'“”‘’")
        if cand.count("“") > cand.count("”"):
            cand = cand.replace("“", "", 1)
        return cand

    cut = compact[:max_chars]
    sp = cut.rfind(" ")
    if sp >= int(max_chars * 0.6):
        cut = cut[:sp]
    cut = cut.rstrip(" ,·\"'“”‘’")
    if cut.count("“") > cut.count("”"):
        cut = cut.replace("“", "", 1)
    return cut


def extractive_one_sentence_summary(
    title: str,
    body: str,
    subtitle: str = "",
    fallback_desc: str = "",
    max_chars: int = 72,
) -> str:
    """원문 전체의 단어 중요도·제목 연관성·문장 완결성을 종합해 가장 핵심적인 한 문장을 추출한다."""
    # 1. 기자가 직접 작성한 핵심 요약 부제(줄바꿈 기준 첫 줄)가 적절한 길이면 최우선 활용
    if subtitle:
        sub_lines = [p.strip() for p in subtitle.splitlines() if len(p.strip()) >= 14]
        if sub_lines and len(sub_lines[0]) <= max_chars:
            return sub_lines[0]

    source = body.strip() if len(body.strip()) >= 40 else fallback_desc.replace("...", " ")
    if not source:
        return _clean_sentence_end(title, max_chars)

    raw_sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(source) if len(s.strip()) >= 16]
    if not raw_sentences:
        return _clean_sentence_end(source, max_chars)

    # 원문 전체 단어 빈도(TF) 계산
    all_words = [w.lower() for w in _WORD_RE.findall(source) if w not in _STOPWORDS]
    tf = Counter(all_words)
    title_words = {w.lower() for w in _WORD_RE.findall(title or "") if w not in _STOPWORDS}

    best_sentence = raw_sentences[0]
    best_score = -1.0
    total = len(raw_sentences)

    for idx, sent in enumerate(raw_sentences[:25]):
        if any(bad in sent for bad in ("무단 전재", "재배포 금지", "저작권자", "구독", "제보")):
            continue

        words = [w.lower() for w in _WORD_RE.findall(sent) if w not in _STOPWORDS]
        if len(words) < 3:
            continue

        tf_score = sum(tf[w] for w in set(words)) / (len(words) + 2)
        title_overlap = len(set(words) & title_words) * 1.8

        # 완결된 평서문 보너스
        complete_bonus = 2.5 if re.search(r"(다|됐다|했다|밝혔다|전했다|나타났다|전망이다|보인다|예정이다)\.$", sent) else 0.0

        # 자르지 않고 통째로 들어가는 한 문장을 강하게 우대
        length = len(sent)
        if 24 <= length <= max_chars:
            len_bonus = 4.5
        elif length <= max_chars + 15:
            len_bonus = 1.0
        else:
            len_bonus = -2.0

        pos_bonus = 0.8 if idx <= 2 else (0.5 if idx >= total - 2 else 0.0)

        if sent.strip() == (title or "").strip():
            continue

        score = tf_score + title_overlap + complete_bonus + len_bonus + pos_bonus
        if score > best_score:
            best_score = score
            best_sentence = sent

    return _clean_sentence_end(best_sentence, max_chars)


def summarize_article(article: NewsArticle, max_chars: int = 72) -> tuple[str, str, str]:
    """기사 1건의 원문을 수집해 (핵심 한 문장 요약, 요약 방식 라벨, 원문 본문)을 반환한다."""
    cache_key = article.unique_key or article.display_url
    if cache_key and cache_key in _SUMMARY_CACHE:
        return _SUMMARY_CACHE[cache_key]

    # 네이버 뉴스 링크 우선, 실패 시 원문 링크로 본문 수집
    subtitle, body = fetch_article_content(article.link)
    if not body and article.originallink and article.originallink != article.link:
        subtitle2, body = fetch_article_content(article.originallink)
        subtitle = subtitle or subtitle2

    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()

    summary = ""
    method = "원문 핵심 요약"

    if body:
        if gemini_key:
            summary = _summarize_with_gemini(article.title, body, gemini_key, max_chars=max_chars)
            if summary:
                method = "AI 요약(Gemini)"
        if not summary and openai_key:
            summary = _summarize_with_openai(article.title, body, openai_key, max_chars=max_chars)
            if summary:
                method = "AI 요약(OpenAI)"

    if not summary:
        summary = extractive_one_sentence_summary(
            title=article.title,
            body=body,
            subtitle=subtitle,
            fallback_desc=article.description,
            max_chars=max_chars,
        )

    archived_body = body[:MAX_ARCHIVE_CONTENT_CHARS] if body else article.description
    result = (summary, method, archived_body)
    if cache_key:
        _SUMMARY_CACHE[cache_key] = result
    return result


def enrich_articles_with_summaries(
    articles: Iterable[NewsArticle],
    max_chars: int = 72,
    max_workers: int = 8,
) -> str:
    """여러 기사의 원문 본문과 핵심 한 문장 요약을 병렬로 채워 넣고 사용된 요약 방식을 반환한다."""
    targets = [a for a in articles if not a.summary or not a.content]
    if not targets:
        return "AI 요약" if (os.getenv("GEMINI_API_KEY") or os.getenv("OPENAI_API_KEY")) else "원문 핵심 요약"

    method_used = "원문 핵심 요약"
    with ThreadPoolExecutor(max_workers=min(max_workers, max(1, len(targets)))) as pool:
        results = list(pool.map(lambda art: summarize_article(art, max_chars=max_chars), targets))

    for art, (summary, method, content) in zip(targets, results):
        if not art.summary:
            art.summary = summary
        if not art.content and content:
            art.content = content
        if "AI" in method:
            method_used = method

    return method_used

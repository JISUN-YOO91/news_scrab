"""NAVER API HUB 뉴스 검색 API 클라이언트 (언론사 필터 및 국내/해외 분류 연동)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import html
import re
from typing import Any

import requests

from classifier import classify_category, classify_region
from press_filter import PressInfo, detect_press, is_allowed_press

API_URL = "https://naverapihub.apigw.ntruss.com/search/v1/news"
KST = timezone(timedelta(hours=9))
HTML_TAG_RE = re.compile(r"<[^>]+>")


class NaverNewsAPIError(RuntimeError):
    """네이버 뉴스 API 호출 중 발생한 오류."""


@dataclass
class NewsArticle:
    """정제된 네이버 뉴스 기사 레코드."""

    collected_at: str
    keyword: str
    title: str
    description: str
    pub_date: str
    originallink: str
    link: str
    press: str = "기타"
    scope: str = "국내"
    region: str = "국내"
    category: str = "사회"
    topic: str = ""
    summary: str = ""
    content: str = ""
    sent_to_kakao: bool = False

    @property
    def unique_key(self) -> str:
        """중복 제거에 사용할 고유 키."""
        return (self.originallink or self.link).strip()

    @property
    def display_url(self) -> str:
        """카카오톡/리포트 표시용 URL (네이버 뉴스 URL 우선, 없으면 원문 URL)."""
        return (self.link or self.originallink).strip()

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def clean_html_text(text: str) -> str:
    """API 응답의 HTML 태그(<b> 등)와 엔티티(&quot; 등)를 정리한다."""
    if not text:
        return ""
    without_tags = HTML_TAG_RE.sub("", text)
    unescaped = html.unescape(without_tags)
    return re.sub(r"\s+", " ", unescaped).strip()


def format_pub_date(raw_date: str) -> str:
    """RFC 2822 형식의 pubDate를 KST 'YYYY-MM-DD HH:MM:SS'로 변환한다."""
    if not raw_date:
        return ""
    try:
        dt = parsedate_to_datetime(raw_date)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=KST)
        return dt.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return raw_date.strip()


class NaverNewsClient:
    """네이버 클라우드 플랫폼(NAVER API HUB) 뉴스 검색 클라이언트."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        timeout: int = 10,
        session: requests.Session | None = None,
    ) -> None:
        if not client_id or not client_secret:
            raise ValueError(
                "NAVER_CLIENT_ID와 NAVER_CLIENT_SECRET이 설정되어 있지 않습니다. "
                ".env 파일을 확인해 주세요."
            )
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.timeout = timeout
        self.session = session or requests.Session()

    def search_news(
        self,
        keyword: str,
        display: int = 20,
        start: int = 1,
        sort: str = "date",
        topic: str = "",
        record_keyword: str | None = None,
    ) -> list[NewsArticle]:
        """키워드로 네이버 뉴스를 검색하고 정제된 기사 목록을 반환한다."""
        if not keyword or not keyword.strip():
            raise ValueError("검색 키워드가 비어 있습니다.")
        if not 1 <= display <= 100:
            raise ValueError("display 값은 1에서 100 사이여야 합니다.")
        if not 1 <= start <= 1000:
            raise ValueError("start 값은 1에서 1000 사이여야 합니다.")
        if sort not in {"date", "sim"}:
            raise ValueError("sort 값은 'date' 또는 'sim'이어야 합니다.")

        headers = {
            "X-NCP-APIGW-API-KEY-ID": self.client_id,
            "X-NCP-APIGW-API-KEY": self.client_secret,
        }
        params: dict[str, Any] = {
            "query": keyword.strip(),
            "display": display,
            "start": start,
            "sort": sort,
            "format": "json",
        }

        try:
            response = self.session.get(
                API_URL,
                headers=headers,
                params=params,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise NaverNewsAPIError(f"네트워크 요청 실패: {exc}") from exc

        if response.status_code != 200:
            hint = self._build_error_hint(response.status_code)
            raise NaverNewsAPIError(
                f"API 요청 실패 (HTTP {response.status_code}): {response.text.strip()}{hint}"
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise NaverNewsAPIError(f"JSON 응답 파싱 실패: {exc}") from exc

        collected_at = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
        label_keyword = (record_keyword or keyword).strip()
        articles: list[NewsArticle] = []

        for item in payload.get("items", []):
            title = clean_html_text(item.get("title", ""))
            description = clean_html_text(item.get("description", ""))
            originallink = item.get("originallink", "").strip()
            link = item.get("link", "").strip()
            press = detect_press(originallink, link)
            scope, region = classify_region(title, description, link=link)
            category = classify_category(title, description, link=link)

            articles.append(
                NewsArticle(
                    collected_at=collected_at,
                    keyword=label_keyword,
                    title=title,
                    description=description,
                    pub_date=format_pub_date(item.get("pubDate", "")),
                    originallink=originallink,
                    link=link,
                    press=press,
                    scope=scope,
                    region=region,
                    category=category,
                    topic=topic,
                )
            )
        return articles

    def search_news_by_press(
        self,
        keyword: str,
        allowed_press: list[PressInfo],
        target_count: int = 10,
        sort: str = "date",
        topic: str = "",
        max_pages: int = 2,
        record_keyword: str | None = None,
    ) -> list[NewsArticle]:
        """지정한 언론사 기사만 선별하여 목표 건수만큼 수집한다."""
        if not allowed_press:
            return self.search_news(
                keyword=keyword,
                display=min(100, max(1, target_count)),
                sort=sort,
                topic=topic,
                record_keyword=record_keyword,
            )

        matched: list[NewsArticle] = []
        seen_keys: set[str] = set()

        # 1단계: 일반 키워드 검색(최대 100건씩 max_pages 페이지)에서 지정 언론사 기사 추출
        for page in range(max_pages):
            start = 1 + page * 100
            batch = self.search_news(
                keyword=keyword,
                display=100,
                start=start,
                sort=sort,
                topic=topic,
                record_keyword=record_keyword,
            )
            if not batch:
                break

            for article in batch:
                if not is_allowed_press(article.press, allowed_press):
                    continue
                key = article.unique_key
                if key and key in seen_keys:
                    continue
                seen_keys.add(key)
                matched.append(article)
                if len(matched) >= target_count:
                    return matched

            if len(batch) < 100:
                break

        # 2단계: 목표 건수보다 부족하면 언론사명 힌트를 붙여 추가 보완 검색
        if len(matched) < target_count:
            for press in allowed_press:
                if len(matched) >= target_count:
                    break
                hint_query = f"{keyword.strip()} {press.search_hint}"
                try:
                    batch = self.search_news(
                        keyword=hint_query,
                        display=30,
                        start=1,
                        sort=sort,
                        topic=topic,
                        record_keyword=record_keyword or keyword,
                    )
                except NaverNewsAPIError:
                    continue

                for article in batch:
                    if article.press != press.name:
                        continue
                    key = article.unique_key
                    if key and key in seen_keys:
                        continue
                    seen_keys.add(key)
                    matched.append(article)
                    if len(matched) >= target_count:
                        break

        return matched

    @staticmethod
    def _build_error_hint(status_code: int) -> str:
        hints = {
            401: " (Client ID 또는 Client Secret이 올바른지 확인하세요.)",
            403: " (NAVER API HUB Application에서 '검색' API가 활성화되어 있는지 확인하세요.)",
            429: " (API 호출 한도를 초과했습니다. 잠시 후 다시 시도하세요.)",
        }
        return hints.get(status_code, "")

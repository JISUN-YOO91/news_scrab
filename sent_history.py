"""카카오톡으로 이미 발송한 기사 이력 관리 (중복 발송 방지)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Iterable

from naver_news_client import NewsArticle
from ranker import texts_describe_same_story

KST = timezone(timedelta(hours=9))
DEFAULT_SENT_HISTORY_PATH = Path(__file__).resolve().parent / "sent_history.json"


class SentHistoryStore:
    """이미 카카오톡으로 보낸 기사의 URL과 제목을 기록해 재발송을 차단한다."""

    def __init__(
        self,
        path: str | Path = DEFAULT_SENT_HISTORY_PATH,
        max_entries: int = 500,
    ) -> None:
        self.path = Path(path)
        self.max_entries = max_entries
        self.entries: list[dict[str, str]] = self._load()

    def _load(self) -> list[dict[str, str]]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("entries"), list):
                return [e for e in data["entries"] if isinstance(e, dict)]
        except (OSError, ValueError):
            pass
        return []

    def save(self) -> None:
        trimmed = self.entries[-self.max_entries :]
        self.entries = trimmed
        payload = {
            "updated_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
            "count": len(trimmed),
            "entries": trimmed,
        }
        try:
            self.path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass

    def _sent_keys(self) -> set[str]:
        keys: set[str] = set()
        for entry in self.entries:
            for field in ("key", "link", "originallink"):
                val = str(entry.get(field, "")).strip()
                if val:
                    keys.add(val)
        return keys

    def is_already_sent(self, article: NewsArticle) -> bool:
        """URL 일치 또는 제목+요약 내용 유사도로 이미 보낸 기사/동일 사건인지 확인한다."""
        sent_keys = self._sent_keys()
        for candidate in (article.unique_key, article.link, article.originallink):
            if candidate and candidate.strip() in sent_keys:
                return True

        article_body = f"{article.summary} {article.description}"
        for entry in self.entries[-200:]:
            prev_title = str(entry.get("title", ""))
            prev_body = f"{entry.get('summary', '')} {entry.get('description', '')}"
            if prev_title and texts_describe_same_story(article.title, article_body, prev_title, prev_body):
                return True
        return False

    def filter_unsent(self, articles: Iterable[NewsArticle]) -> tuple[list[NewsArticle], int]:
        """이미 보낸 기사를 제외하고 (미발송 기사 리스트, 제외된 중복 건수)를 반환한다."""
        unsent: list[NewsArticle] = []
        skipped = 0
        for art in articles:
            if self.is_already_sent(art):
                skipped += 1
            else:
                unsent.append(art)
        return unsent, skipped

    def record_sent(self, articles: Iterable[NewsArticle]) -> int:
        """발송 완료된 기사를 이력 파일에 기록한다."""
        sent_keys = self._sent_keys()
        now_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
        added = 0
        for art in articles:
            key = art.unique_key
            if key and key in sent_keys:
                continue
            self.entries.append(
                {
                    "sent_at": now_str,
                    "key": key,
                    "link": art.link,
                    "originallink": art.originallink,
                    "title": art.title,
                    "summary": art.summary,
                    "description": art.description[:200],
                    "category": art.category,
                    "press": art.press,
                }
            )
            if key:
                sent_keys.add(key)
            added += 1

        if added > 0:
            self.save()
        return added

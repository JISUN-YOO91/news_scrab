"""수집한 뉴스 기사 중복 제거 및 파일 저장(CSV, JSON, Excel, 일일 브리핑 텍스트)."""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Iterable

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

from classifier import DOMESTIC_SCOPE, OVERSEAS_REGIONS, OVERSEAS_SCOPE
from naver_news_client import NewsArticle

KST = timezone(timedelta(hours=9))
VALID_FORMATS = {"csv", "json", "xlsx"}
FIELDNAMES = [
    "collected_at",
    "sent_to_kakao",
    "topic",
    "scope",
    "region",
    "category",
    "press",
    "keyword",
    "pub_date",
    "title",
    "summary",
    "description",
    "content",
    "originallink",
    "link",
]
EXCEL_HEADERS = [
    ("수집 시각", 20),
    ("카톡 발송", 10),
    ("주간 주제", 28),
    ("국내/해외", 12),
    ("권역", 12),
    ("분야", 14),
    ("언론사", 14),
    ("키워드", 18),
    ("발행 시각", 20),
    ("제목", 48),
    ("핵심 한문장 요약", 54),
    ("네이버 요약", 56),
    ("원문 본문", 70),
    ("원문 링크", 42),
    ("네이버 링크", 42),
]
DEFAULT_ARCHIVE_DIR = Path(__file__).resolve().parent / "archive"


def parse_output_formats(raw_formats: str) -> list[str]:
    """쉼표로 구분된 저장 형식 문자열을 검증하여 정렬된 리스트로 반환한다."""
    tokens = [token.strip().lower() for token in raw_formats.split(",") if token.strip()]
    if not tokens:
        return ["csv", "json"]

    resolved: list[str] = []
    for token in tokens:
        if token == "all":
            for fmt in ("csv", "json", "xlsx"):
                if fmt not in resolved:
                    resolved.append(fmt)
        elif token == "both":
            for fmt in ("csv", "json"):
                if fmt not in resolved:
                    resolved.append(fmt)
        elif token in VALID_FORMATS:
            if token not in resolved:
                resolved.append(token)
        else:
            raise ValueError(
                f"지원하지 않는 저장 형식입니다: '{token}' (사용 가능: csv, json, xlsx, all)"
            )
    return resolved


def group_articles_by_region(
    articles: Iterable[NewsArticle],
) -> tuple[list[NewsArticle], dict[str, list[NewsArticle]]]:
    """기사를 국내 리스트와 해외 5개 권역 딕셔너리로 분류한다."""
    domestic: list[NewsArticle] = []
    overseas: dict[str, list[NewsArticle]] = {region: [] for region in OVERSEAS_REGIONS}

    for article in articles:
        if article.scope == OVERSEAS_SCOPE and article.region in overseas:
            overseas[article.region].append(article)
        else:
            domestic.append(article)

    return domestic, overseas


class NewsStorage:
    """날짜별 파일 저장 및 누적 중복 제거를 담당한다."""

    def __init__(self, output_dir: str | Path = "data", max_seen_history: int = 50000) -> None:
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.seen_file = self.output_dir / ".seen_links.json"
        self.max_seen_history = max_seen_history

    def load_seen_links(self) -> list[str]:
        if not self.seen_file.exists():
            return []
        try:
            data = json.loads(self.seen_file.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [str(item) for item in data]
        except (OSError, ValueError):
            pass
        return []

    def save_seen_links(self, seen_links: list[str]) -> None:
        trimmed = seen_links[-self.max_seen_history :]
        self.seen_file.write_text(
            json.dumps(trimmed, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def deduplicate(
        self,
        articles: Iterable[NewsArticle],
        use_history: bool = True,
    ) -> tuple[list[NewsArticle], int]:
        """중복 기사를 제거하고 (신규 기사 리스트, 제외된 중복 건수)를 반환한다."""
        history_list = self.load_seen_links() if use_history else []
        seen_history = set(history_list)

        new_articles: list[NewsArticle] = []
        batch_index: dict[str, NewsArticle] = {}
        duplicate_count = 0

        for article in articles:
            key = article.unique_key
            if not key:
                new_articles.append(article)
                continue

            if key in batch_index:
                existing = batch_index[key]
                existing_keywords = [k.strip() for k in existing.keyword.split(",")]
                if article.keyword and article.keyword not in existing_keywords:
                    existing.keyword = f"{existing.keyword}, {article.keyword}"
                duplicate_count += 1
                continue

            if use_history and key in seen_history:
                duplicate_count += 1
                continue

            batch_index[key] = article
            new_articles.append(article)
            history_list.append(key)
            seen_history.add(key)

        if use_history and new_articles:
            self.save_seen_links(history_list)

        return new_articles, duplicate_count

    def save(
        self,
        articles: list[NewsArticle],
        formats: list[str],
        date_str: str | None = None,
        topic_label: str = "",
        press_names: list[str] | None = None,
    ) -> list[Path]:
        """지정한 형식(csv, json, xlsx)과 일일 요약 리포트(txt)를 저장한다."""
        if not articles:
            return []

        today = date_str or datetime.now(KST).strftime("%Y-%m-%d")
        saved_paths: list[Path] = []

        if "csv" in formats:
            saved_paths.append(self._save_csv(articles, today))
        if "json" in formats:
            saved_paths.append(self._save_json(articles, today))
        if "xlsx" in formats:
            saved_paths.append(self._save_xlsx(articles, today))

        saved_paths.append(
            self._save_digest_txt(
                articles=articles,
                date_str=today,
                topic_label=topic_label,
                press_names=press_names or [],
            )
        )
        return saved_paths

    def _save_csv(self, articles: list[NewsArticle], date_str: str) -> Path:
        path = self.output_dir / f"news_{date_str}.csv"
        file_exists = path.exists() and path.stat().st_size > 0

        with path.open("a", encoding="utf-8-sig", newline="") as fp:
            writer = csv.DictWriter(fp, fieldnames=FIELDNAMES, extrasaction="ignore")
            if not file_exists:
                writer.writeheader()
            for article in articles:
                writer.writerow(article.to_dict())
        return path

    def _save_json(self, articles: list[NewsArticle], date_str: str) -> Path:
        path = self.output_dir / f"news_{date_str}.json"
        existing: list[dict[str, str]] = []

        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    existing = loaded
            except (OSError, ValueError):
                existing = []

        existing.extend(article.to_dict() for article in articles)
        path.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return path

    def _save_xlsx(self, articles: list[NewsArticle], date_str: str) -> Path:
        path = self.output_dir / f"news_{date_str}.xlsx"

        if path.exists():
            wb = load_workbook(path)
            ws = wb.active
        else:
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

        for article in articles:
            ws.append(
                [
                    article.collected_at,
                    "Y" if article.sent_to_kakao else "N",
                    article.topic,
                    article.scope,
                    article.region,
                    article.category,
                    article.press,
                    article.keyword,
                    article.pub_date,
                    article.title,
                    article.summary,
                    article.description,
                    article.content,
                    article.originallink,
                    article.link,
                ]
            )

        ws.auto_filter.ref = ws.dimensions
        wb.save(path)
        return path

    def _save_digest_txt(
        self,
        articles: list[NewsArticle],
        date_str: str,
        topic_label: str,
        press_names: list[str],
    ) -> Path:
        path = self.output_dir / f"digest_{date_str}.txt"
        domestic, overseas = group_articles_by_region(articles)

        lines: list[str] = [
            f"=== {date_str} 네이버 뉴스 일일 브리핑 ===",
        ]
        if topic_label:
            lines.append(f"주제: {topic_label}")
        if press_names:
            lines.append(f"언론사: {', '.join(press_names)}")
        lines.append(
            f"요약: {DOMESTIC_SCOPE} {len(domestic)}건 / "
            f"{OVERSEAS_SCOPE} {sum(len(v) for v in overseas.values())}건"
        )
        lines.append("")

        lines.append(f"[1. {DOMESTIC_SCOPE} 뉴스 ({len(domestic)}건)]")
        if not domestic:
            lines.append("- 수집된 국내 기사가 없습니다.")
        for idx, art in enumerate(domestic, start=1):
            sent_tag = "[카톡발송]" if art.sent_to_kakao else ""
            lines.append(f"{idx}. {sent_tag}[{art.press}|{art.category}] {art.title}")
            if art.summary:
                lines.append(f"   핵심요약: {art.summary}")
            lines.append(f"   내용: {art.description}")
            lines.append(f"   URL: {art.display_url}")
            lines.append(f"   발행: {art.pub_date} | 키워드: {art.keyword}")
        lines.append("")

        lines.append(f"[2. {OVERSEAS_SCOPE} 뉴스]")
        for region in OVERSEAS_REGIONS:
            region_items = overseas[region]
            lines.append(f"\n▶ {region} ({len(region_items)}건)")
            if not region_items:
                lines.append("  - 수집된 기사가 없습니다.")
                continue
            for idx, art in enumerate(region_items, start=1):
                sent_tag = "[카톡발송]" if art.sent_to_kakao else ""
                lines.append(f"  {idx}. {sent_tag}[{art.press}|{art.category}] {art.title}")
                if art.summary:
                    lines.append(f"     핵심요약: {art.summary}")
                lines.append(f"     내용: {art.description}")
                lines.append(f"     URL: {art.display_url}")
                lines.append(f"     발행: {art.pub_date} | 키워드: {art.keyword}")

        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path


def _article_to_archive_row(article: NewsArticle) -> dict[str, str]:
    row = article.to_dict()
    row["sent_to_kakao"] = "Y" if article.sent_to_kakao else "N"
    return {field: str(row.get(field, "") or "") for field in FIELDNAMES}


class NewsArchiveStore:
    """기사 분석용 영구 누적 아카이브(archive/news_archive.csv & .jsonl)를 관리한다."""

    def __init__(self, archive_dir: str | Path = DEFAULT_ARCHIVE_DIR) -> None:
        self.archive_dir = Path(archive_dir)
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        self.csv_path = self.archive_dir / "news_archive.csv"
        self.jsonl_path = self.archive_dir / "news_archive.jsonl"

    def _load_existing_rows(self) -> list[dict[str, str]]:
        if not self.csv_path.exists():
            return []
        try:
            with self.csv_path.open("r", encoding="utf-8-sig", newline="") as fp:
                return list(csv.DictReader(fp))
        except OSError:
            return []

    def upsert_articles(self, articles: Iterable[NewsArticle]) -> tuple[int, int]:
        """수집·발송된 기사를 아카이브에 누적 저장한다 (기존 기사는 카톡 발송 여부·요약·본문 갱신).

        반환: (신규 추가 건수, 누적 전체 건수)
        """
        existing_rows = self._load_existing_rows()
        index_by_key: dict[str, int] = {}
        for idx, row in enumerate(existing_rows):
            key = (row.get("originallink") or row.get("link") or "").strip()
            if key:
                index_by_key[key] = idx

        added = 0
        for art in articles:
            key = art.unique_key
            new_row = _article_to_archive_row(art)
            if key and key in index_by_key:
                cur = existing_rows[index_by_key[key]]
                if new_row["sent_to_kakao"] == "Y":
                    cur["sent_to_kakao"] = "Y"
                if new_row["summary"] and not cur.get("summary"):
                    cur["summary"] = new_row["summary"]
                if new_row["content"] and not cur.get("content"):
                    cur["content"] = new_row["content"]
                continue

            existing_rows.append(new_row)
            if key:
                index_by_key[key] = len(existing_rows) - 1
            added += 1

        try:
            with self.csv_path.open("w", encoding="utf-8-sig", newline="") as fp:
                writer = csv.DictWriter(fp, fieldnames=FIELDNAMES, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(existing_rows)

            jsonl_lines = [json.dumps(row, ensure_ascii=False) for row in existing_rows]
            self.jsonl_path.write_text("\n".join(jsonl_lines) + ("\n" if jsonl_lines else ""), encoding="utf-8")
        except OSError:
            pass

        return added, len(existing_rows)

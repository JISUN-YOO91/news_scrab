"""카카오톡 '친구에게 보내기' / '나에게 보내기' REST API 연동 및 토큰 자동 갱신 모듈."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import time
from typing import Any

import requests

from classifier import OVERSEAS_REGIONS
from naver_news_client import NewsArticle
from storage import group_articles_by_region

KST = timezone(timedelta(hours=9))
KAKAO_TOKEN_URL = "https://kauth.kakao.com/oauth/token"
KAKAO_MEMO_SEND_URL = "https://kapi.kakao.com/v2/api/talk/memo/default/send"
KAKAO_MEMO_CUSTOM_SEND_URL = "https://kapi.kakao.com/v2/api/talk/memo/send"
KAKAO_FRIENDS_URL = "https://kapi.kakao.com/v1/api/talk/friends"
KAKAO_FRIENDS_SEND_URL = "https://kapi.kakao.com/v1/api/talk/friends/message/default/send"
KAKAO_FRIENDS_CUSTOM_SEND_URL = "https://kapi.kakao.com/v1/api/talk/friends/message/send"
DEFAULT_TOKEN_PATH = Path(__file__).resolve().parent / ".kakao_tokens.json"
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "curriculum_config.json"
MAX_TEXT_LENGTH = 200
MAX_FRIENDS_PER_CALL = 5
VALID_KAKAO_MODES = {"friends", "me", "both"}


class KakaoNotifierError(RuntimeError):
    """카카오톡 메시지 전송 또는 토큰 갱신 중 발생한 오류."""


@dataclass
class KakaoFriend:
    """카카오톡 친구 정보."""

    uuid: str
    nickname: str
    allowed_msg: bool = True


@dataclass
class KakaoMessagePayload:
    """카카오톡 텍스트 템플릿 1건."""

    label: str
    text: str
    url: str
    button_title: str = "기사 보기"
    category: str = ""
    one_line_summary: str = ""

    def to_template_object(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "object_type": "text",
            "text": self.text[:MAX_TEXT_LENGTH],
            "link": (
                {
                    "web_url": self.url,
                    "mobile_web_url": self.url,
                }
                if self.url
                else {}
            ),
        }
        if self.button_title:
            payload["button_title"] = self.button_title
        return payload


def _truncate(text: str, limit: int) -> str:
    cleaned = " ".join(text.split())
    if limit <= 0:
        return ""
    if len(cleaned) <= limit:
        return cleaned
    if limit <= 1:
        return cleaned[:limit]
    return cleaned[: limit - 1].rstrip() + "…"


_NAVER_MNEWS_RE = re.compile(r"^https?://n\.news\.naver\.com/mnews/article/(\d+)/(\d+)")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[다요까죠됨함음임]\.)\s+|(?<=[.!?])\s+")


def compact_article_url(url: str) -> str:
    """네이버 뉴스 URL에서 불필요한 /mnews 및 ?sid 쿼리를 제거해 짧고 깔끔하게 만든다."""
    cleaned = (url or "").strip()
    match = _NAVER_MNEWS_RE.match(cleaned)
    if match:
        return f"https://n.news.naver.com/article/{match.group(1)}/{match.group(2)}"
    return cleaned


def _trim_at_word_boundary(text: str, limit: int) -> str:
    """단어 중간이 잘리지 않도록 공백·구두점 경계에서 깔끔하게 자른다."""
    cleaned = " ".join((text or "").split())
    if limit <= 0:
        return ""
    if len(cleaned) <= limit:
        return cleaned

    cut = cleaned[:limit]
    # 쉼표·마침표·중점·공백 순으로 가장 자연스러운 끊김 위치 탐색
    for sep in (". ", ", ", "·", " "):
        idx = cut.rfind(sep)
        if idx >= int(limit * 0.55):
            cut = cut[:idx].rstrip(" ,·\"'“”‘’")
            break
    else:
        cut = cut.rstrip(" ,·\"'“”‘’")

    # 열린 따옴표만 남았을 경우 정리
    if cut.count("“") > cut.count("”"):
        cut = cut.replace("“", "", 1)
    if cut.count("‘") > cut.count("’"):
        cut = cut.replace("‘", "", 1)
    return cut


def make_clean_summary(description: str, limit: int) -> str:
    """기사 요약에서 완결된 문장(또는 자연스러운 절)을 뽑아 '...' 없이 깔끔하게 정리한다."""
    cleaned = " ".join((description or "").split())
    if not cleaned or limit <= 0:
        return ""

    # 네이버 API가 본문 중간에 넣은 '...' 기준으로 앞쪽의 온전한 텍스트를 우선 사용
    parts = [p.strip() for p in cleaned.split("...") if p.strip()]
    primary = parts[0] if parts and len(parts[0]) >= 18 else cleaned.replace("...", " ")

    # 문장 단위로 분리해 한도 내에서 완결된 문장들을 최대한 포함
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(primary) if s.strip()]
    chosen: list[str] = []
    for sent in sentences:
        candidate = " ".join(chosen + [sent])
        if len(candidate) <= limit:
            chosen.append(sent)
        else:
            break

    if chosen:
        result = " ".join(chosen)
        if result.endswith((".", "!", "?")):
            return result
        # 온전한 문장인데 마침표가 빠져있으면 그대로 반환
        if len(result) >= 15:
            return result

    # 첫 문장 자체가 limit보다 긴 경우: 절 경계(며/고/지만/쉼표)에서 짧게 정리
    clause_markers = ("다. ", "요. ", "며 ", "고 ", "지만 ", "는데 ", ", ")
    first_sent = sentences[0] if sentences else primary
    if len(first_sent) <= limit:
        return first_sent

    best_clause = ""
    for marker in clause_markers:
        pos = first_sent.find(marker)
        while 16 <= pos < limit:
            end_pos = pos + (len(marker.strip()) if marker.strip() in {"다.", "요."} else 0)
            cand = first_sent[:end_pos].strip(" ,·")
            if len(cand) <= limit and len(cand) > len(best_clause):
                best_clause = cand
            pos = first_sent.find(marker, pos + 1)

    if best_clause:
        if best_clause.count("“") > best_clause.count("”"):
            best_clause = best_clause.replace("“", "", 1)
        return best_clause

    return _trim_at_word_boundary(first_sent, limit)


def make_one_line_summary(description: str, limit: int) -> str:
    """하위 호환용 별칭: 깔끔한 요약 문장을 반환한다."""
    return make_clean_summary(description, limit)


def format_article_card(article: NewsArticle, tag: str) -> KakaoMessagePayload:
    """기사 1건을 '분야 + 원문 핵심 한 문장 요약 + 제목 + URL' 형태로 구성한다 (헤드라인 아래 본문 생략)."""
    raw_url = article.display_url
    url = compact_article_url(raw_url)
    category = (article.category or "사회").strip()
    header_tag = f"[{tag}·{category}|{article.press}]"

    url_block = f"\n{url}" if url else ""
    base_len = len(header_tag) + len(url_block)
    remaining = MAX_TEXT_LENGTH - base_len

    if remaining <= 40:
        url_block = ""
        remaining = MAX_TEXT_LENGTH - len(header_tag)

    # 원문 전체를 분석해 만든 핵심 한 문장 요약 (미생성 시 description에서 정리)
    raw_summary = (article.summary or "").strip() or make_clean_summary(
        article.description or article.title,
        62,
    )
    clean_title = " ".join((article.title or "").split())

    summary_prefix = "\n요약: "
    title_prefix = "\n제목: "
    text_budget = remaining - len(summary_prefix) - len(title_prefix)

    # 제목과 핵심 한 문장 요약이 모두 200자 안에 잘림 없이 들어가도록 공간 배분
    title_limit = min(len(clean_title), max(34, text_budget // 2))
    summary_limit = max(24, text_budget - title_limit)
    if len(raw_summary) < summary_limit:
        title_limit = min(len(clean_title), text_budget - len(raw_summary))

    summary_text = (
        raw_summary
        if len(raw_summary) <= summary_limit
        else make_clean_summary(raw_summary, summary_limit)
    )
    title_text = (
        clean_title
        if len(clean_title) <= title_limit
        else _trim_at_word_boundary(clean_title, title_limit)
    )

    body = f"{header_tag}{summary_prefix}{summary_text}{title_prefix}{title_text}{url_block}"
    return KakaoMessagePayload(
        label=f"{tag} · {category}",
        text=body[:MAX_TEXT_LENGTH],
        url=url or "https://news.naver.com",
        button_title="기사 보기",
        category=category,
        one_line_summary=summary_text,
    )


def _format_short_month_day(date_str: str | None) -> str:
    """'YYYY-MM-DD' 문자열을 '11/30' 형식으로 변환한다."""
    if date_str:
        try:
            d = date.fromisoformat(date_str.strip()[:10])
            return f"{d.month}/{d.day}"
        except ValueError:
            pass
    today = datetime.now(KST).date()
    return f"{today.month}/{today.day}"


def build_summary_table_messages(
    articles: list[NewsArticle],
    date_str: str | None = None,
) -> list[KakaoMessagePayload]:
    """전송된 기사들의 (지역, 분야, 건수)를 한눈에 보는 요약표 메시지(200자 이내 자동 분할)를 생성한다."""
    if not articles:
        return []

    short_date = _format_short_month_day(date_str)
    region_order = {"국내": 0, **{r: idx + 1 for idx, r in enumerate(OVERSEAS_REGIONS)}}
    counts: Counter[tuple[str, str]] = Counter()
    for art in articles:
        region_label = art.region if art.scope == "해외" and art.region in region_order else "국내"
        category_label = (art.category or "사회").strip()
        counts[(region_label, category_label)] += 1

    sorted_rows = sorted(
        counts.items(),
        key=lambda item: (region_order.get(item[0][0], 99), -item[1], item[0][1]),
    )
    row_lines = [f"{reg} | {cat} | {cnt}건" for (reg, cat), cnt in sorted_rows]

    header_sample = f"[📊 기사 요약표(총 {len(articles)}건) - {short_date} ^^ 1/2]\n지역 | 분야 | 건수\n----------------"

    # 200자 제한을 넘지 않도록 행을 묶어 1개(또는 필요 시 2개 이상)의 표 카드로 분할
    chunks: list[list[str]] = []
    current: list[str] = []
    for line in row_lines:
        test_lines = current + [line]
        estimated = "\n".join([header_sample] + test_lines)
        if current and len(estimated) > MAX_TEXT_LENGTH:
            chunks.append(current)
            current = [line]
        else:
            current = test_lines
    if current:
        chunks.append(current)

    payloads: list[KakaoMessagePayload] = []
    total_chunks = len(chunks)
    for idx, chunk in enumerate(chunks, start=1):
        title_line = (
            f"[📊 기사 요약표(총 {len(articles)}건) - {short_date} ^^ ({idx}/{total_chunks})]"
            if total_chunks > 1
            else f"[📊 기사 요약표(총 {len(articles)}건) - {short_date} ^^]"
        )
        parts = [title_line, "지역 | 분야 | 건수", "----------------", *chunk]
        text = "\n".join(parts)[:MAX_TEXT_LENGTH]
        payloads.append(
            KakaoMessagePayload(
                label="요약표" if total_chunks == 1 else f"요약표 ({idx}/{total_chunks})",
                text=text,
                url="https://news.naver.com",
                button_title="네이버 뉴스",
            )
        )
    return payloads


def build_kakao_messages(
    articles: list[NewsArticle],
    topic_label: str,
    press_names: list[str],
    max_domestic: int = 3,
    max_per_overseas_region: int = 2,
    date_str: str | None = None,
) -> list[KakaoMessagePayload]:
    """일일 뉴스 브리핑(헤더 + 국내/해외 기사 카드 + 마지막 지역·분야·건수 요약표)을 구성한다."""
    today = date_str or datetime.now(KST).strftime("%Y-%m-%d")
    domestic, overseas = group_articles_by_region(articles)
    overseas_total = sum(len(items) for items in overseas.values())
    region_counts = " ".join(f"{r}{len(overseas[r])}" for r in OVERSEAS_REGIONS)

    press_text = "·".join(press_names) if press_names else "전체 언론사"
    header_lines = [
        f"[{today} 오늘의 뉴스]",
        _truncate(f"주제: {topic_label}", 55) if topic_label else "",
        _truncate(f"언론사: {press_text}", 45),
        f"국내 {len(domestic)}건 | 해외 {overseas_total}건",
        f"({region_counts})",
    ]
    header_text = "\n".join(line for line in header_lines if line)[:MAX_TEXT_LENGTH]

    messages: list[KakaoMessagePayload] = [
        KakaoMessagePayload(
            label="헤더",
            text=header_text,
            url="https://news.naver.com",
            button_title="네이버 뉴스",
        )
    ]

    included_articles: list[NewsArticle] = []
    for art in domestic[:max_domestic]:
        included_articles.append(art)
        messages.append(format_article_card(art, tag="국내"))

    for region in OVERSEAS_REGIONS:
        for art in overseas[region][:max_per_overseas_region]:
            included_articles.append(art)
            messages.append(format_article_card(art, tag=f"해외·{region}"))

    # 마지막에 지역 · 분야 · 건수 요약표 메시지 추가
    messages.extend(build_summary_table_messages(included_articles, date_str=today))

    return messages


class KakaoNotifier:
    """카카오톡 전송기 ('친구에게 보내기' 및 '나에게 보내기' 지원, 토큰 자동 갱신)."""

    def __init__(
        self,
        rest_api_key: str = "",
        client_secret: str = "",
        access_token: str = "",
        refresh_token: str = "",
        receiver_uuids: list[str] | None = None,
        receiver_names: list[str] | None = None,
        plain_template_id: int | None = None,
        token_path: str | Path = DEFAULT_TOKEN_PATH,
        timeout: int = 10,
        session: requests.Session | None = None,
    ) -> None:
        self.rest_api_key = rest_api_key.strip().strip("\"'")
        self.client_secret = client_secret.strip().strip("\"'")
        self.token_path = Path(token_path)
        self.timeout = timeout
        self.session = session or requests.Session()
        self.plain_template_id = self._resolve_plain_template_id(plain_template_id)

        saved = self._load_tokens()
        self.access_token = (access_token or saved.get("access_token", "")).strip().strip("\"'")
        self.refresh_token = (refresh_token or saved.get("refresh_token", "")).strip().strip("\"'")

        env_uuids = [u.strip().strip("\"'") for u in os.getenv("KAKAO_RECEIVER_UUIDS", "").split(",") if u.strip().strip("\"'")]
        env_names = [n.strip().strip("\"'") for n in os.getenv("KAKAO_RECEIVER_NAMES", "").split(",") if n.strip().strip("\"'")]

        raw_uuids = receiver_uuids if receiver_uuids is not None else (saved.get("receiver_uuids") or env_uuids)
        raw_names = receiver_names if receiver_names is not None else (saved.get("receiver_names") or env_names)

        self.receiver_uuids: list[str] = [str(u).strip().strip("\"'") for u in raw_uuids if str(u).strip().strip("\"'")]
        self.receiver_names: list[str] = [str(n).strip().strip("\"'") for n in raw_names if str(n).strip().strip("\"'")]

    @staticmethod
    def _resolve_plain_template_id(explicit: int | None) -> int | None:
        if explicit is not None:
            return int(explicit)
        env_val = os.getenv("KAKAO_PLAIN_TEMPLATE_ID", "").strip()
        if env_val.isdigit():
            return int(env_val)
        if DEFAULT_CONFIG_PATH.exists():
            try:
                cfg = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
                tid = cfg.get("kakao", {}).get("plain_template_id")
                if tid is not None and str(tid).strip().isdigit():
                    return int(str(tid).strip())
            except (OSError, ValueError):
                pass
        return None

    @property
    def is_configured(self) -> bool:
        return bool(self.access_token or (self.rest_api_key and self.refresh_token))

    def _load_tokens(self) -> dict[str, Any]:
        if not self.token_path.exists():
            return {}
        try:
            data = json.loads(self.token_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_tokens(self, token_data: dict[str, Any]) -> None:
        existing = self._load_tokens()
        existing.update(token_data)
        existing["updated_at"] = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
        try:
            self.token_path.write_text(
                json.dumps(existing, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError:
            # 클라우드(읽기 전용 컨테이너 등)에서는 메모리 토큰으로 계속 진행한다.
            pass

    def save_selected_friends(self, friends: list[KakaoFriend]) -> None:
        """전송 대상 친구 UUID와 닉네임을 토큰 파일에 저장한다."""
        self.receiver_uuids = [f.uuid for f in friends]
        self.receiver_names = [f.nickname for f in friends]
        self._save_tokens(
            {
                "receiver_uuids": self.receiver_uuids,
                "receiver_names": self.receiver_names,
            }
        )

    def refresh_access_token(self) -> str:
        """리프레시 토큰으로 새 액세스 토큰을 발급받고(회전된 리프레시 토큰 포함) 저장한다."""
        if not self.rest_api_key or not self.refresh_token:
            raise KakaoNotifierError(
                "카카오 토큰 갱신에 필요한 KAKAO_REST_API_KEY 또는 refresh_token이 없습니다. "
                "먼저 `python kakao_auth.py`를 실행해 카카오 인증을 완료해 주세요."
            )

        payload: dict[str, str] = {
            "grant_type": "refresh_token",
            "client_id": self.rest_api_key,
            "refresh_token": self.refresh_token,
        }
        if self.client_secret:
            payload["client_secret"] = self.client_secret

        try:
            response = self.session.post(KAKAO_TOKEN_URL, data=payload, timeout=self.timeout)
        except requests.RequestException as exc:
            raise KakaoNotifierError(f"카카오 토큰 갱신 네트워크 오류: {exc}") from exc

        if response.status_code != 200:
            raise KakaoNotifierError(
                f"카카오 토큰 갱신 실패 (HTTP {response.status_code}): {response.text.strip()}"
            )

        data = response.json()
        new_access = data.get("access_token", "").strip()
        if not new_access:
            raise KakaoNotifierError("카카오 토큰 갱신 응답에 access_token이 없습니다.")

        self.access_token = new_access
        updated: dict[str, Any] = {"access_token": new_access}
        if data.get("refresh_token"):
            self.refresh_token = str(data["refresh_token"]).strip()
            updated["refresh_token"] = self.refresh_token
        self._save_tokens(updated)
        return self.access_token

    def _request_with_refresh(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> requests.Response:
        if not self.access_token:
            self.refresh_access_token()

        for attempt in range(2):
            headers = {"Authorization": f"Bearer {self.access_token}"}
            if data is not None:
                headers["Content-Type"] = "application/x-www-form-urlencoded;charset=utf-8"

            try:
                if method == "GET":
                    response = self.session.get(
                        url,
                        headers=headers,
                        params=params,
                        timeout=self.timeout,
                    )
                else:
                    response = self.session.post(
                        url,
                        headers=headers,
                        data=data,
                        timeout=self.timeout,
                    )
            except requests.RequestException as exc:
                raise KakaoNotifierError(f"카카오 API 네트워크 오류: {exc}") from exc

            if response.status_code == 200:
                return response

            if response.status_code == 401 and attempt == 0 and self.refresh_token:
                self.refresh_access_token()
                continue

            raise KakaoNotifierError(
                f"카카오 API 요청 실패 (HTTP {response.status_code}): {response.text.strip()}"
            )

        raise KakaoNotifierError("카카오 API 요청에 실패했습니다.")

    def get_friends(self, limit: int = 100) -> list[KakaoFriend]:
        """메시지를 보낼 수 있는 카카오톡 친구 목록을 조회한다."""
        response = self._request_with_refresh(
            "GET",
            KAKAO_FRIENDS_URL,
            params={"limit": min(100, max(1, limit))},
        )
        payload = response.json()
        friends: list[KakaoFriend] = []
        for elem in payload.get("elements", []):
            uuid = str(elem.get("uuid", "")).strip()
            if not uuid:
                continue
            friends.append(
                KakaoFriend(
                    uuid=uuid,
                    nickname=str(elem.get("profile_nickname") or "이름없음").strip(),
                    allowed_msg=bool(elem.get("allowed_msg", True)),
                )
            )
        return friends

    def _use_plain_custom_template(self, message: KakaoMessagePayload) -> bool:
        return bool(self.plain_template_id and not message.url and not message.button_title)

    def send_single(self, message: KakaoMessagePayload) -> None:
        """'나와의 채팅'으로 메시지 1건을 전송한다. (버튼 없는 카드 + 커스텀 템플릿 ID 있으면 커스텀 전송)"""
        if self._use_plain_custom_template(message):
            data = {
                "template_id": str(self.plain_template_id),
                "template_args": json.dumps({"BODY": message.text}, ensure_ascii=False),
            }
            self._request_with_refresh("POST", KAKAO_MEMO_CUSTOM_SEND_URL, data=data)
            return

        data = {
            "template_object": json.dumps(
                message.to_template_object(),
                ensure_ascii=False,
            )
        }
        self._request_with_refresh("POST", KAKAO_MEMO_SEND_URL, data=data)

    def send_to_friends(
        self,
        message: KakaoMessagePayload,
        receiver_uuids: list[str] | None = None,
    ) -> None:
        """지정한 친구(들)에게 메시지 1건을 전송한다. (카카오 제한에 맞춰 5명씩 분할 호출)"""
        targets = [u.strip() for u in (receiver_uuids or self.receiver_uuids) if u.strip()]
        if not targets:
            raise KakaoNotifierError(
                "전송할 친구가 선택되어 있지 않습니다. "
                "먼저 `python kakao_auth.py --select-friends`를 실행해 친구를 선택해 주세요."
            )

        use_custom = self._use_plain_custom_template(message)
        if use_custom:
            url = KAKAO_FRIENDS_CUSTOM_SEND_URL
            body_fields = {
                "template_id": str(self.plain_template_id),
                "template_args": json.dumps({"BODY": message.text}, ensure_ascii=False),
            }
        else:
            url = KAKAO_FRIENDS_SEND_URL
            body_fields = {
                "template_object": json.dumps(
                    message.to_template_object(),
                    ensure_ascii=False,
                )
            }

        for idx in range(0, len(targets), MAX_FRIENDS_PER_CALL):
            chunk = targets[idx : idx + MAX_FRIENDS_PER_CALL]
            data = {"receiver_uuids": json.dumps(chunk), **body_fields}
            self._request_with_refresh("POST", url, data=data)

    def send_digest(
        self,
        messages: list[KakaoMessagePayload],
        mode: str = "friends",
        receiver_uuids: list[str] | None = None,
        delay_seconds: float = 0.4,
        dry_run: bool = False,
    ) -> int:
        """메시지 목록을 지정한 모드(friends/me/both)로 순차 전송한다."""
        normalized_mode = mode.strip().lower()
        if normalized_mode not in VALID_KAKAO_MODES:
            raise ValueError(f"지원하지 않는 카카오 전송 모드입니다: {mode} (friends/me/both)")

        if dry_run:
            target_desc = {
                "friends": f"친구에게 보내기 ({', '.join(self.receiver_names) if self.receiver_names else '미선택 - kakao_auth.py로 선택'})",
                "me": "나에게 보내기 (나와의 채팅)",
                "both": f"나에게 + 친구에게 ({', '.join(self.receiver_names) if self.receiver_names else '친구 미선택'})",
            }[normalized_mode]
            print("\n" + "=" * 56)
            print(f"[카카오톡 미리보기] 대상: {target_desc} | 총 {len(messages)}건")
            print("=" * 56)
            for idx, msg in enumerate(messages, start=1):
                print(f"\n--- 메시지 {idx}/{len(messages)} ({msg.label}, {len(msg.text)}자) ---")
                print(msg.text)
                print(f"[버튼: {msg.button_title}] -> {msg.url}")
            print("=" * 56 + "\n")
            return len(messages)

        sent = 0
        for idx, msg in enumerate(messages):
            if normalized_mode in {"me", "both"}:
                self.send_single(msg)
                sent += 1
            if normalized_mode in {"friends", "both"}:
                self.send_to_friends(msg, receiver_uuids=receiver_uuids)
                sent += 1
            if delay_seconds > 0 and idx < len(messages) - 1:
                time.sleep(delay_seconds)
        return sent

    def check_and_warn_refresh_token_expiry(
        self,
        issued_at_str: str,
        ttl_days: int = 60,
        warn_before_days: int = 1,
        today: date | None = None,
        dry_run: bool = False,
    ) -> tuple[bool, int | None]:
        """리프레시 토큰 만료 임박(기본 D-1 이하) 시 본인 '나와의 채팅'으로 경고 메시지를 보낸다.

        반환: (경고 발송 여부, 남은 일수)
        """
        raw = (issued_at_str or "").strip()
        if not raw:
            return False, None
        try:
            issued_date = date.fromisoformat(raw[:10])
        except ValueError:
            return False, None

        current_day = today or datetime.now(KST).date()
        expires_at = issued_date + timedelta(days=ttl_days)
        days_left = (expires_at - current_day).days

        if days_left > warn_before_days:
            return False, days_left

        if days_left > 0:
            headline = f"만료까지 {days_left}일 남았습니다 (만료 예정일: {expires_at.isoformat()})."
        elif days_left == 0:
            headline = f"오늘({expires_at.isoformat()}) 만료됩니다!"
        else:
            headline = f"만료 예정일({expires_at.isoformat()})이 {abs(days_left)}일 지났습니다!"

        warn_text = (
            f"⚠️ [카카오 리프레시 토큰 갱신 알림]\n"
            f"{headline}\n"
            f"PC에서 kakao_auth.py 실행 후 print_secrets_guide.py로 새 토큰을 Secrets에 반영해 주세요."
        )[:MAX_TEXT_LENGTH]

        warn_msg = KakaoMessagePayload(
            label="토큰 만료 경고",
            text=warn_text,
            url="https://developers.kakao.com",
            button_title="카카오 디벨로퍼스",
        )
        if dry_run:
            print(f"\n[토큰 만료 경고 미리보기]\n{warn_text}\n")
            return True, days_left

        self.send_single(warn_msg)
        return True, days_left

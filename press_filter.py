"""언론사 식별 및 필터링 모듈."""

from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import urlparse


@dataclass(frozen=True)
class PressInfo:
    """언론사 메타데이터."""

    name: str
    aliases: tuple[str, ...]
    domains: tuple[str, ...]
    naver_oids: tuple[str, ...]
    search_hint: str


# 주요 국내 언론사 카탈로그 (필요 시 자유롭게 확장 가능)
PRESS_CATALOG: tuple[PressInfo, ...] = (
    PressInfo(
        name="한겨레",
        aliases=("한겨레", "한겨레신문", "hani"),
        domains=("hani.co.kr",),
        naver_oids=("028",),
        search_hint="한겨레",
    ),
    PressInfo(
        name="JTBC",
        aliases=("jtbc", "제이티비씨", "제이티비시"),
        domains=("jtbc.co.kr",),
        naver_oids=("437",),
        search_hint="JTBC",
    ),
    PressInfo(
        name="중앙일보",
        aliases=("중앙일보", "중앙", "joongang"),
        domains=("joongang.co.kr", "joins.com"),
        naver_oids=("025",),
        search_hint="중앙일보",
    ),
    PressInfo(
        name="경향신문",
        aliases=("경향신문", "경향", "khan"),
        domains=("khan.co.kr",),
        naver_oids=("032",),
        search_hint="경향신문",
    ),
    PressInfo(
        name="연합뉴스",
        aliases=("연합뉴스", "연합", "yna"),
        domains=("yna.co.kr", "yonhapnews.co.kr"),
        naver_oids=("001",),
        search_hint="연합뉴스",
    ),
    PressInfo(
        name="KBS",
        aliases=("kbs", "한국방송"),
        domains=("news.kbs.co.kr", "kbs.co.kr"),
        naver_oids=("056",),
        search_hint="KBS",
    ),
    PressInfo(
        name="MBC",
        aliases=("mbc", "문화방송"),
        domains=("imnews.imbc.com", "imbc.com"),
        naver_oids=("214",),
        search_hint="MBC",
    ),
    PressInfo(
        name="SBS",
        aliases=("sbs",),
        domains=("news.sbs.co.kr", "sbs.co.kr"),
        naver_oids=("055",),
        search_hint="SBS",
    ),
    PressInfo(
        name="동아일보",
        aliases=("동아일보", "동아", "donga"),
        domains=("donga.com",),
        naver_oids=("020",),
        search_hint="동아일보",
    ),
    PressInfo(
        name="조선일보",
        aliases=("조선일보", "조선", "chosun"),
        domains=("chosun.com",),
        naver_oids=("023",),
        search_hint="조선일보",
    ),
    PressInfo(
        name="한국일보",
        aliases=("한국일보", "hankookilbo"),
        domains=("hankookilbo.com",),
        naver_oids=("469",),
        search_hint="한국일보",
    ),
    PressInfo(
        name="서울신문",
        aliases=("서울신문", "seoul"),
        domains=("seoul.co.kr",),
        naver_oids=("081",),
        search_hint="서울신문",
    ),
    PressInfo(
        name="매일경제",
        aliases=("매일경제", "매경", "mk"),
        domains=("mk.co.kr",),
        naver_oids=("009",),
        search_hint="매일경제",
    ),
    PressInfo(
        name="한국경제",
        aliases=("한국경제", "한경", "hankyung"),
        domains=("hankyung.com",),
        naver_oids=("015",),
        search_hint="한국경제",
    ),
    PressInfo(
        name="YTN",
        aliases=("ytn",),
        domains=("ytn.co.kr",),
        naver_oids=("052",),
        search_hint="YTN",
    ),
)

DEFAULT_PRESS_NAMES = ["한겨레", "JTBC", "중앙일보", "경향신문"]

_NAVER_OID_RE = re.compile(r"/article/(\d{3})/")
_ALIAS_MAP: dict[str, PressInfo] = {}
_OID_MAP: dict[str, PressInfo] = {}
for _info in PRESS_CATALOG:
    _ALIAS_MAP[_info.name.lower()] = _info
    for _alias in _info.aliases:
        _ALIAS_MAP[_alias.lower()] = _info
    for _oid in _info.naver_oids:
        _OID_MAP[_oid] = _info


def resolve_press_names(names: list[str]) -> list[PressInfo]:
    """사용자 입력 언론사명(별칭 포함)을 PressInfo 리스트로 변환한다."""
    resolved: list[PressInfo] = []
    seen: set[str] = set()
    unknown: list[str] = []

    for raw in names:
        token = raw.strip()
        if not token:
            continue
        info = _ALIAS_MAP.get(token.lower())
        if info is None:
            unknown.append(token)
            continue
        if info.name not in seen:
            resolved.append(info)
            seen.add(info.name)

    if unknown:
        available = ", ".join(p.name for p in PRESS_CATALOG)
        raise ValueError(
            f"지원하지 않는 언론사입니다: {', '.join(unknown)}\n"
            f"선택 가능한 언론사: {available}"
        )
    return resolved


def detect_press(originallink: str, naver_link: str) -> str:
    """기사의 원문 링크와 네이버 뉴스 링크에서 언론사명을 판별한다."""
    # 1. 네이버 뉴스 URL의 oid(언론사 고유 코드)로 우선 판별
    if naver_link:
        match = _NAVER_OID_RE.search(naver_link)
        if match:
            info = _OID_MAP.get(match.group(1))
            if info:
                return info.name

    # 2. 원문 링크 도메인으로 판별
    if originallink:
        host = (urlparse(originallink).hostname or "").lower()
        for info in PRESS_CATALOG:
            for domain in info.domains:
                if host == domain or host.endswith(f".{domain}"):
                    return info.name
        if host:
            return host.removeprefix("www.")

    return "기타"


def is_allowed_press(press_name: str, allowed_press: list[PressInfo]) -> bool:
    """지정된 언론사 목록에 포함되는지 확인한다. 목록이 비어 있으면 모두 허용."""
    if not allowed_press:
        return True
    allowed_names = {p.name for p in allowed_press}
    return press_name in allowed_names

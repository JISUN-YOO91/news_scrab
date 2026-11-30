"""국내/해외 및 해외 6개 권역(북미, 남미, 동북아, 중동, 유럽, 동남아) 분류기."""

from __future__ import annotations

import re

DOMESTIC_SCOPE = "국내"
OVERSEAS_SCOPE = "해외"
OVERSEAS_REGIONS: tuple[str, ...] = ("북미", "남미", "동북아", "중동", "유럽", "동남아")

# 권역별 판별 키워드 (제목 가중치 3, 요약 가중치 1)
REGION_KEYWORDS: dict[str, tuple[str, ...]] = {
    "북미": (
        "미국",
        "미국의",
        "워싱턴",
        "뉴욕",
        "백악관",
        "연준",
        "연방준비제도",
        "미 의회",
        "상원",
        "하원",
        "트럼프",
        "바이든",
        "펜타곤",
        "월가",
        "월스트리트",
        "실리콘밸리",
        "캘리포니아",
        "텍사스",
        "캐나다",
        "오타와",
        "토론토",
        "멕시코",
        "북미",
        "미국인",
        "미 국무부",
        "미 상무부",
        "미 재무부",
        "관세",
    ),
    "남미": (
        "남미",
        "중남미",
        "라틴아메리카",
        "브라질",
        "상파울루",
        "리우",
        "룰라",
        "아르헨티나",
        "부에노스아이레스",
        "밀레이",
        "칠레",
        "산티아고",
        "콜롬비아",
        "보고타",
        "페루",
        "리마",
        "베네수엘라",
        "카라카스",
        "마두로",
        "에콰도르",
        "우루과이",
        "파라과이",
        "볼리비아",
        "엘살바도르",
        "부켈레",
        "쿠바",
        "파나마",
    ),
    "동북아": (
        "중국",
        "중국의",
        "베이징",
        "상하이",
        "시진핑",
        "위안화",
        "중국군",
        "일본",
        "일본의",
        "도쿄",
        "엔화",
        "자민당",
        "기시다",
        "이시바",
        "다카이치",
        "대만",
        "타이베이",
        "양안",
        "홍콩",
        "몽골",
        "동북아",
        "중일",
        "한중일",
        "미중",
        "오키나와",
    ),
    "중동": (
        "중동",
        "이스라엘",
        "팔레스타인",
        "가자",
        "하마스",
        "헤즈볼라",
        "이란",
        "테헤란",
        "사우디",
        "사우디아라비아",
        "리야드",
        "아랍에미리트",
        "UAE",
        "두바이",
        "아부다비",
        "카타르",
        "도하",
        "레바논",
        "베이루트",
        "시리아",
        "예멘",
        "후티",
        "이라크",
        "요르단",
        "튀르키예",
        "터키",
        "호르무즈",
        "홍해",
        "네타냐후",
    ),
    "유럽": (
        "유럽",
        "EU",
        "유럽연합",
        "영국",
        "런던",
        "프랑스",
        "파리",
        "마크롱",
        "독일",
        "베를린",
        "이탈리아",
        "로마",
        "스페인",
        "마드리드",
        "우크라이나",
        "키이우",
        "젤렌스키",
        "러시아",
        "모스크바",
        "푸틴",
        "크렘린",
        "나토",
        "NATO",
        "브뤼셀",
        "폴란드",
        "네덜란드",
        "스위스",
        "스웨덴",
        "노르웨이",
        "핀란드",
        "유로존",
    ),
    "동남아": (
        "동남아",
        "동남아시아",
        "아세안",
        "ASEAN",
        "베트남",
        "하노이",
        "호찌민",
        "태국",
        "방콕",
        "인도네시아",
        "자카르타",
        "필리핀",
        "마닐라",
        "말레이시아",
        "쿠알라룸푸르",
        "싱가포르",
        "미얀마",
        "캄보디아",
        "라오스",
        "브루나이",
        "동티모르",
    ),
}

# "관세"처럼 국내 기사에도 자주 등장하는 약한 신호 키워드(단독으로는 해외로 분류하지 않음)
WEAK_KEYWORDS: set[str] = {"관세", "상원", "하원"}

# 국내 기사 여부를 강하게 시사하는 제목 키워드 (네이버 세계 섹션 sid=104가 아닐 때 참고)
DOMESTIC_TITLE_MARKERS: tuple[str, ...] = (
    "서울",
    "부산",
    "대구",
    "인천",
    "광주",
    "대전",
    "울산",
    "세종",
    "경기도",
    "제주",
    "국회",
    "여야",
    "더불어민주당",
    "국민의힘",
    "법무부",
    "교육부",
    "행안부",
    "경찰청",
    "검찰",
    "한국은행",
    "韓",
    "K뷰티",
    "K팝",
    "집유",
    "국내",
)

# 해외 권역별 보충 검색 시 사용할 대표 검색어
REGION_SEARCH_ANCHORS: dict[str, tuple[str, ...]] = {
    "북미": ("미국", "캐나다"),
    "남미": ("남미", "브라질", "아르헨티나", "중남미"),
    "동북아": ("중국", "일본", "대만"),
    "중동": ("중동", "이스라엘", "이란"),
    "유럽": ("유럽", "영국", "우크라이나"),
    "동남아": ("동남아", "베트남", "아세안"),
}


def _count_keyword_hits(text: str, keyword: str) -> int:
    if not text:
        return 0
    if keyword.isascii():
        return len(re.findall(rf"\b{re.escape(keyword)}\b", text, flags=re.IGNORECASE))
    return text.count(keyword)


def is_naver_world_section(link: str) -> bool:
    """네이버 뉴스 URL이 세계(국제) 섹션(sid=104)인지 확인한다."""
    return "sid=104" in (link or "")


SID_CATEGORY_MAP: dict[str, str] = {
    "100": "정치",
    "101": "경제",
    "102": "사회",
    "103": "생활·문화",
    "104": "국제",
    "105": "IT·과학",
    "110": "오피니언",
}

CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("환경", ("기후", "탄소", "환경", "재생에너지", "온실가스", "미세먼지", "생태")),
    ("교육", ("교육", "학교", "학생", "청소년", "수능", "대학", "교사")),
    ("인권", ("인권", "기본권", "차별", "난민", "소수자", "양심", "평등")),
    ("경제", ("경제", "물가", "금리", "환율", "무역", "관세", "수출", "증시", "기업", "고용", "실업", "GDP", "부동산", "금융", "소비자")),
    ("IT·과학", ("인공지능", "AI", "반도체", "우주", "로봇", "사이버", "해커", "플랫폼", "통신", "소프트웨어")),
    ("정치", ("국회", "대통령", "여야", "정당", "선거", "외교", "정상회담", "헌법", "법안", "법무", "의회", "정부", "전쟁", "안보")),
    ("생활·문화", ("문화", "영화", "전시", "책", "공연", "스포츠", "건강", "여행", "음식")),
)

_SID_RE = re.compile(r"[?&]sid=(\d{3})")


def classify_category(title: str, description: str = "", link: str = "") -> str:
    """네이버 뉴스 섹션(sid)과 기사 본문 키워드를 기반으로 분야(정치/경제/사회/인권 등)를 판별한다."""
    text = f"{title or ''} {description or ''}"
    sid_match = _SID_RE.search(link or "")
    sid_cat = SID_CATEGORY_MAP.get(sid_match.group(1), "") if sid_match else ""

    # 오피니언/칼럼이나 IT·과학/생활·문화는 네이버 섹션 분류가 매우 정확하다.
    if sid_cat in {"IT·과학", "생활·문화", "오피니언"}:
        return sid_cat

    # 키워드 기반으로 세밀한 분야(환경/교육/인권/경제/정치 등) 판별
    best_cat = ""
    best_score = 0
    for cat, kws in CATEGORY_KEYWORDS:
        score = sum(_count_keyword_hits(title or "", kw) * 2 + _count_keyword_hits(description or "", kw) for kw in kws)
        if score > best_score:
            best_score = score
            best_cat = cat

    if sid_cat == "국제":
        if best_cat in {"인권", "경제", "환경", "IT·과학"} and best_score >= 2:
            return f"국제·{best_cat}"
        return "국제·외교"

    if sid_cat in {"정치", "경제", "사회"}:
        if best_cat in {"인권", "환경", "교육"} and best_score >= 2:
            return best_cat
        return sid_cat

    return best_cat or "사회"


def classify_region(title: str, description: str = "", link: str = "") -> tuple[str, str]:
    """기사 제목, 요약, 네이버 섹션(sid=104)을 분석해 (국내/해외, 세부 권역)을 반환한다.

    반환 예시:
    - ("국내", "국내")
    - ("해외", "북미") / ("해외", "동북아") / ("해외", "중동") / ("해외", "유럽") / ("해외", "동남아")
    """
    scores: dict[str, int] = {region: 0 for region in OVERSEAS_REGIONS}
    title_strong_hit: dict[str, bool] = {region: False for region in OVERSEAS_REGIONS}
    any_strong_hit: dict[str, bool] = {region: False for region in OVERSEAS_REGIONS}

    for region, keywords in REGION_KEYWORDS.items():
        for kw in keywords:
            title_hits = _count_keyword_hits(title, kw)
            desc_hits = _count_keyword_hits(description, kw)
            if title_hits == 0 and desc_hits == 0:
                continue

            weight = 1 if kw in WEAK_KEYWORDS else 3
            scores[region] += title_hits * weight + desc_hits
            if kw not in WEAK_KEYWORDS:
                if title_hits > 0:
                    title_strong_hit[region] = True
                if title_hits > 0 or desc_hits > 0:
                    any_strong_hit[region] = True

    best_region = max(OVERSEAS_REGIONS, key=lambda r: scores[r])
    world_section = is_naver_world_section(link)

    if world_section and any_strong_hit[best_region]:
        return OVERSEAS_SCOPE, best_region

    has_domestic_title = any(marker in (title or "") for marker in DOMESTIC_TITLE_MARKERS)
    if has_domestic_title:
        return DOMESTIC_SCOPE, DOMESTIC_SCOPE

    if title_strong_hit[best_region] and scores[best_region] >= 3:
        return OVERSEAS_SCOPE, best_region

    if any_strong_hit[best_region] and scores[best_region] >= 4:
        return OVERSEAS_SCOPE, best_region

    return DOMESTIC_SCOPE, DOMESTIC_SCOPE

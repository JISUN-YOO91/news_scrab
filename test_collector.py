"""네이버 뉴스 일일 자동 수집기 종합 단위 테스트."""

from __future__ import annotations

import csv
from datetime import date
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock

from openpyxl import load_workbook

from classifier import DOMESTIC_SCOPE, OVERSEAS_SCOPE, classify_category, classify_region
from curriculum import DEFAULT_CONFIG_PATH, get_active_week_plan, load_config
from kakao_notifier import (
    KAKAO_FRIENDS_CUSTOM_SEND_URL,
    KAKAO_FRIENDS_SEND_URL,
    KAKAO_FRIENDS_URL,
    KAKAO_MEMO_CUSTOM_SEND_URL,
    MAX_TEXT_LENGTH,
    KakaoFriend,
    KakaoNotifier,
    build_kakao_messages,
    format_article_card,
)
from naver_news_client import (
    API_URL,
    NaverNewsAPIError,
    NaverNewsClient,
    NewsArticle,
    clean_html_text,
    format_pub_date,
)
from press_filter import detect_press, resolve_press_names
from ranker import (
    KST,
    articles_are_same_story,
    filter_articles_by_hours,
    rank_articles,
    resolve_auto_collection_hours,
    select_top_diverse_articles,
)
from sent_history import SentHistoryStore
from storage import NewsArchiveStore, NewsStorage, parse_output_formats
from summarizer import extractive_one_sentence_summary
from web_app import filter_articles_by_date


class TestPressAndClassifier(unittest.TestCase):
    def test_resolve_press_aliases(self) -> None:
        resolved = resolve_press_names(["한겨레", "제이티비씨", "중앙", "경향신문"])
        self.assertEqual([p.name for p in resolved], ["한겨레", "JTBC", "중앙일보", "경향신문"])

    def test_detect_press_by_oid_and_domain(self) -> None:
        self.assertEqual(
            detect_press("https://www.hani.co.kr/arti/123", "https://n.news.naver.com/mnews/article/028/0001"),
            "한겨레",
        )
        self.assertEqual(
            detect_press("https://news.jtbc.co.kr/article/NB1", "https://n.news.naver.com/mnews/article/437/0002"),
            "JTBC",
        )
        self.assertEqual(
            detect_press("https://www.joongang.co.kr/article/254", ""),
            "중앙일보",
        )
        self.assertEqual(
            detect_press("https://www.khan.co.kr/article/999", ""),
            "경향신문",
        )

    def test_classify_domestic_and_five_overseas_regions(self) -> None:
        self.assertEqual(classify_region("국회 인권법 개정안 본회의 통과", "국내 청소년 인권 보호 강화"), (DOMESTIC_SCOPE, DOMESTIC_SCOPE))
        self.assertEqual(classify_region("미국 연준 기준금리 동결 시사", "워싱턴 금융시장 반응"), (OVERSEAS_SCOPE, "북미"))
        self.assertEqual(classify_region("일본 도쿄 증시 급등…중국 경기 부양 기대", "엔화 약세 지속"), (OVERSEAS_SCOPE, "동북아"))
        self.assertEqual(classify_region("이스라엘·이란 긴장 고조", "중동 가자지구 휴전 협상 난항"), (OVERSEAS_SCOPE, "중동"))
        self.assertEqual(classify_region("EU, 탄소국경조정제도 시행 확대", "독일·프랑스 산업계 대응"), (OVERSEAS_SCOPE, "유럽"))
        self.assertEqual(classify_region("베트남·인도네시아 등 아세안 공급망 재편", "동남아 투자 확대"), (OVERSEAS_SCOPE, "동남아"))
        # 국내 사건에 외국인/해외노선이 언급된 경우 국내로 유지되는지 검증
        self.assertEqual(
            classify_region("‘통합 LCC’ 본사 유치 부산시, 미주·유럽 장거리 노선 기대", "부산시와 항공업계", link="https://n.news.naver.com/mnews/article/032/1?sid=102"),
            (DOMESTIC_SCOPE, DOMESTIC_SCOPE),
        )
        # 네이버 세계 섹션(sid=104)은 해외로 정확히 분류
        self.assertEqual(
            classify_region("이란 인권단체 성명 발표", "노르웨이 소재 단체 발표", link="https://n.news.naver.com/mnews/article/025/2?sid=104"),
            (OVERSEAS_SCOPE, "중동"),
        )
        # 분야 분류 검증
        self.assertEqual(
            classify_category("국회 법안 본회의 통과", "여야 합의", link="https://n.news.naver.com/mnews/article/032/1?sid=100"),
            "정치",
        )
        self.assertEqual(
            classify_category("이란 인권단체 성명", "인권 침해 비판", link="https://n.news.naver.com/mnews/article/025/2?sid=104"),
            "국제·인권",
        )


class TestCurriculum(unittest.TestCase):
    def test_weekly_rotation_and_custom_keywords(self) -> None:
        config = load_config(DEFAULT_CONFIG_PATH)

        week1 = get_active_week_plan(config, today=date(2026, 11, 25))
        week2 = get_active_week_plan(config, today=date(2026, 12, 2))
        self.assertEqual(week1.profile_name, "중2_사회")
        self.assertEqual(week1.week_number, 1)
        self.assertEqual(week2.week_number, 2)
        self.assertNotEqual(week1.topic_title, week2.topic_title)

        # 학년 변경 (중3_사회) 테스트
        grade3 = get_active_week_plan(config, profile_override="중3_사회", week_override=1)
        self.assertEqual(grade3.profile_name, "중3_사회")
        self.assertEqual(grade3.week_number, 1)

        # 사용자 키워드 추가(append) / 대체(replace) 테스트
        appended = get_active_week_plan(
            config,
            today=date(2026, 11, 25),
            cli_keywords=["기후변화", "인권"],
            cli_keyword_mode="append",
        )
        self.assertIn("기후변화", appended.effective_keywords)
        self.assertIn("기본권", appended.effective_keywords)

        replaced = get_active_week_plan(
            config,
            today=date(2026, 11, 25),
            cli_keywords=["AI교육", "지방소멸"],
            cli_keyword_mode="replace",
        )
        self.assertEqual(replaced.effective_keywords, ["AI교육", "지방소멸"])


class TestNaverNewsClient(unittest.TestCase):
    def test_clean_html_text_and_pub_date(self) -> None:
        raw = "<b>인공지능</b> &amp; &quot;반도체&quot;   신기술 &lt;속보&gt;"
        self.assertEqual(clean_html_text(raw), '인공지능 & "반도체" 신기술 <속보>')
        self.assertEqual(format_pub_date("Sun, 29 Nov 2026 21:30:00 +0900"), "2026-11-29 21:30:00")

    def test_search_news_by_press_filters_strictly(self) -> None:
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "items": [
                {
                    "title": "<b>인권</b> 위원회 권고 발표",
                    "originallink": "https://www.hani.co.kr/arti/society/1.html",
                    "link": "https://n.news.naver.com/mnews/article/028/000001",
                    "description": "국내 인권 정책 관련 기사입니다.",
                    "pubDate": "Sun, 29 Nov 2026 20:00:00 +0900",
                },
                {
                    "title": "기타 언론사 기사",
                    "originallink": "https://www.unknownpress.co.kr/1",
                    "link": "https://www.unknownpress.co.kr/1",
                    "description": "제외되어야 하는 언론사입니다.",
                    "pubDate": "Sun, 29 Nov 2026 20:01:00 +0900",
                },
            ]
        }

        mock_session = MagicMock()
        mock_session.get.return_value = mock_response

        client = NaverNewsClient("test-id", "test-secret", session=mock_session)
        allowed = resolve_press_names(["한겨레", "JTBC", "중앙일보", "경향신문"])
        articles = client.search_news_by_press("인권", allowed_press=allowed, target_count=1, topic="중2_사회 1주차")

        self.assertEqual(len(articles), 1)
        self.assertEqual(articles[0].press, "한겨레")
        self.assertEqual(articles[0].scope, DOMESTIC_SCOPE)
        self.assertEqual(articles[0].topic, "중2_사회 1주차")
        self.assertEqual(mock_session.get.call_args.args[0], API_URL)

    def test_search_news_http_error(self) -> None:
        mock_response = MagicMock()
        mock_response.status_code = 401
        mock_response.text = '{"error":"unauthorized"}'

        mock_session = MagicMock()
        mock_session.get.return_value = mock_response

        client = NaverNewsClient("bad-id", "bad-secret", session=mock_session)
        with self.assertRaises(NaverNewsAPIError):
            client.search_news("AI")


class TestStorageAndKakao(unittest.TestCase):
    def test_storage_and_kakao_messages(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = NewsStorage(output_dir=tmpdir)
            sample_articles = [
                NewsArticle(
                    collected_at="2026-11-29 22:00:00",
                    topic="중2_사회 1주차: 인권과 기본권",
                    scope=DOMESTIC_SCOPE,
                    region=DOMESTIC_SCOPE,
                    press="한겨레",
                    keyword="인권",
                    title="청소년 인권 조례 개정 논의 본격화",
                    description="서울시와 교육청이 학생 인권 보호 방안을 두고 협의를 이어가고 있습니다.",
                    pub_date="2026-11-29 21:00:00",
                    originallink="https://www.hani.co.kr/arti/1",
                    link="https://n.news.naver.com/mnews/article/028/000010",
                ),
                NewsArticle(
                    collected_at="2026-11-29 22:00:00",
                    topic="중2_사회 1주차: 인권과 기본권",
                    scope=OVERSEAS_SCOPE,
                    region="북미",
                    press="중앙일보",
                    keyword="해외:북미(미국 인권)",
                    title="미국 의회, 디지털 개인정보 보호 법안 상정",
                    description="워싱턴 상원에서 플랫폼 기업의 데이터 수집 규제를 강화하는 법안을 논의했습니다.",
                    pub_date="2026-11-29 20:30:00",
                    originallink="https://www.joongang.co.kr/article/2",
                    link="https://n.news.naver.com/mnews/article/025/000020",
                ),
            ]

            new_items, dupes = storage.deduplicate(sample_articles)
            self.assertEqual(len(new_items), 2)
            self.assertEqual(dupes, 0)

            saved = storage.save(
                new_items,
                formats=parse_output_formats("all"),
                date_str="2026-11-29",
                topic_label="중2_사회 1주차: 인권과 기본권",
                press_names=["한겨레", "JTBC", "중앙일보", "경향신문"],
            )
            # csv, json, xlsx, digest txt = 4개 파일
            self.assertEqual(len(saved), 4)

            csv_path = Path(tmpdir) / "news_2026-11-29.csv"
            with csv_path.open("r", encoding="utf-8-sig", newline="") as fp:
                rows = list(csv.DictReader(fp))
            self.assertEqual(rows[0]["press"], "한겨레")
            self.assertEqual(rows[1]["region"], "북미")

            xlsx_path = Path(tmpdir) / "news_2026-11-29.xlsx"
            wb = load_workbook(xlsx_path)
            self.assertEqual(wb.active.max_row, 3)

            digest_path = Path(tmpdir) / "digest_2026-11-29.txt"
            digest_text = digest_path.read_text(encoding="utf-8")
            self.assertIn("▶ 북미 (1건)", digest_text)
            self.assertIn("[한겨레|", digest_text)

            # 카카오톡 메시지 길이(<=200자) 및 구성 검증
            messages = build_kakao_messages(
                new_items,
                topic_label="중2_사회 1주차: 인권과 기본권",
                press_names=["한겨레", "JTBC", "중앙일보", "경향신문"],
                date_str="2026-11-29",
            )
            self.assertEqual(len(messages), 4)  # 헤더 1 + 국내 1 + 해외(북미) 1 + 마지막 요약표 1
            for msg in messages:
                self.assertLessEqual(len(msg.text), MAX_TEXT_LENGTH)
            self.assertIn("https://n.news.naver.com/article/028/000010", messages[1].text)
            self.assertNotIn("…", messages[1].text)
            self.assertEqual(messages[-1].label, "요약표")
            self.assertIn("[📊 기사 요약표 (총 2건)]", messages[-1].text)
            self.assertIn("지역 | 분야 | 건수", messages[-1].text)
            self.assertIn("국내 | 사회 | 1건", messages[-1].text)
            self.assertIn("북미 | 사회 | 1건", messages[-1].text)
            self.assertEqual(messages[-1].url, "")
            self.assertEqual(messages[-1].button_title, "")

    def test_kakao_token_auto_refresh_on_401(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            token_path = Path(tmpdir) / ".kakao_tokens.json"
            token_path.write_text(
                json.dumps({"access_token": "expired", "refresh_token": "refresh-1"}),
                encoding="utf-8",
            )

            resp_401 = MagicMock(status_code=401, text="expired token")
            resp_refresh = MagicMock(status_code=200)
            resp_refresh.json.return_value = {
                "access_token": "fresh-access",
                "refresh_token": "refresh-2",
            }
            resp_200 = MagicMock(status_code=200, text='{"result_code":0}')

            mock_session = MagicMock()
            mock_session.post.side_effect = [resp_401, resp_refresh, resp_200]

            notifier = KakaoNotifier(
                rest_api_key="kakao-key",
                token_path=token_path,
                session=mock_session,
            )
            card = format_article_card(
                NewsArticle(
                    collected_at="2026-11-29 22:00:00",
                    keyword="인권",
                    title="테스트 기사 제목",
                    description="테스트 기사 요약",
                    pub_date="2026-11-29 21:00:00",
                    originallink="https://www.hani.co.kr/1",
                    link="https://n.news.naver.com/mnews/article/028/1",
                    press="한겨레",
                ),
                tag="국내",
            )
            notifier.send_single(card)

            saved_tokens = json.loads(token_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_tokens["access_token"], "fresh-access")
            self.assertEqual(saved_tokens["refresh_token"], "refresh-2")

    def test_kakao_get_friends_and_send_to_friends(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            token_path = Path(tmpdir) / ".kakao_tokens.json"
            token_path.write_text(
                json.dumps({"access_token": "valid-access", "refresh_token": "r1"}),
                encoding="utf-8",
            )

            friends_resp = MagicMock(status_code=200)
            friends_resp.json.return_value = {
                "elements": [
                    {"uuid": "uuid-1", "profile_nickname": "아들", "allowed_msg": True},
                    {"uuid": "uuid-2", "profile_nickname": "가족", "allowed_msg": True},
                ]
            }
            send_resp = MagicMock(status_code=200, text='{"successful_receiver_uuids":["uuid-1"]}')

            mock_session = MagicMock()
            mock_session.get.return_value = friends_resp
            mock_session.post.return_value = send_resp

            notifier = KakaoNotifier(
                rest_api_key="kakao-key",
                token_path=token_path,
                session=mock_session,
            )
            friends = notifier.get_friends()
            self.assertEqual(len(friends), 2)
            self.assertEqual(friends[0].nickname, "아들")
            self.assertEqual(mock_session.get.call_args.args[0], KAKAO_FRIENDS_URL)

            notifier.save_selected_friends([KakaoFriend(uuid="uuid-1", nickname="아들")])
            card = format_article_card(
                NewsArticle(
                    collected_at="2026-11-29 22:00:00",
                    keyword="인권",
                    title="친구에게 보내기 테스트",
                    description="테스트 요약 내용입니다.",
                    pub_date="2026-11-29 21:00:00",
                    originallink="https://www.hani.co.kr/1",
                    link="https://n.news.naver.com/mnews/article/028/1",
                    press="한겨레",
                ),
                tag="국내",
            )
            sent = notifier.send_digest([card], mode="friends", delay_seconds=0)
            self.assertEqual(sent, 1)
            self.assertEqual(mock_session.post.call_args.args[0], KAKAO_FRIENDS_SEND_URL)
            posted_data = mock_session.post.call_args.kwargs["data"]
            self.assertEqual(json.loads(posted_data["receiver_uuids"]), ["uuid-1"])


class TestWebHelpers(unittest.TestCase):
    def test_filter_articles_by_date(self) -> None:
        articles = [
            NewsArticle("2026-11-29 22:00:00", "인권", "기사1", "", "2026-11-29 10:00:00", "https://a/1", "https://b/1"),
            NewsArticle("2026-11-29 22:00:00", "인권", "기사2", "", "2026-11-26 10:00:00", "https://a/2", "https://b/2"),
            NewsArticle("2026-11-29 22:00:00", "인권", "기사3", "", "2026-11-20 10:00:00", "https://a/3", "https://b/3"),
        ]
        filtered = filter_articles_by_date(articles, "2026-11-25", "2026-11-29")
        self.assertEqual([a.title for a in filtered], ["기사1", "기사2"])

    def test_extractive_full_article_summary(self) -> None:
        title = "국회, 청소년 인권 보호법 개정안 본회의 통과"
        body = (
            "오늘 오전 여의도 국회의사당 주변에는 비가 내렸다.\n"
            "국회는 본회의를 열어 학교 내 차별 금지와 학생 기본권 보장을 강화하는 청소년 인권 보호법 개정안을 통과시켰다.\n"
            "이번 법안은 내년부터 전국 중·고등학교에 순차적으로 적용될 예정이다."
        )
        summary = extractive_one_sentence_summary(title=title, body=body, max_chars=62)
        self.assertTrue(len(summary) <= 62)
        self.assertNotIn("비가 내렸다", summary)
        self.assertNotIn("...", summary)

    def test_kakao_env_fallback_receivers(self) -> None:
        import os
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmpdir:
            missing_token_path = Path(tmpdir) / "nonexistent_tokens.json"
            with patch.dict(
                os.environ,
                {
                    "KAKAO_RECEIVER_UUIDS": "env-uuid-1,env-uuid-2",
                    "KAKAO_RECEIVER_NAMES": "김현비,팀원2",
                },
            ):
                notifier = KakaoNotifier(
                    rest_api_key="key",
                    refresh_token="ref",
                    token_path=missing_token_path,
                )
                self.assertTrue(notifier.is_configured)
                self.assertEqual(notifier.receiver_uuids, ["env-uuid-1", "env-uuid-2"])
                self.assertEqual(notifier.receiver_names, ["김현비", "팀원2"])

    def test_hours_filter_ranking_and_sent_history(self) -> None:
        from datetime import datetime

        now = datetime(2026, 11, 30, 6, 30, 0, tzinfo=KST)
        a_recent_major = NewsArticle(
            "2026-11-30 06:30:00",
            "인권, 기본권",
            "[단독] 대법원, 청소년 인권 보호 핵심 판결 선고",
            "대법원이 학생 기본권 보장에 관한 중요한 전원합의체 판결을 내렸다.",
            "2026-11-30 01:00:00",
            "https://www.hani.co.kr/1",
            "https://n.news.naver.com/mnews/article/028/1",
            press="한겨레",
        )
        a_recent_cartoon = NewsArticle(
            "2026-11-30 06:30:00",
            "인권",
            "[만평] 오늘의 만평",
            "짧은 만평",
            "2026-11-30 05:00:00",
            "https://www.khan.co.kr/2",
            "https://n.news.naver.com/mnews/article/032/2",
            press="경향신문",
        )
        a_old = NewsArticle(
            "2026-11-30 06:30:00",
            "인권",
            "일주일 전 오래된 기사",
            "오래된 내용입니다.",
            "2026-11-20 09:00:00",
            "https://www.joongang.co.kr/3",
            "https://n.news.naver.com/mnews/article/025/3",
            press="중앙일보",
        )
        a_dup_title = NewsArticle(
            "2026-11-30 06:30:00",
            "인권",
            "대법원, 청소년 인권 보호 핵심 판결 선고",
            "동일 사건 보도",
            "2026-11-30 02:00:00",
            "https://news.jtbc.co.kr/4",
            "https://n.news.naver.com/mnews/article/437/4",
            press="JTBC",
        )

        within_24h = filter_articles_by_hours([a_recent_major, a_recent_cartoon, a_old], hours=24, now=now)
        self.assertEqual(len(within_24h), 2)

        ranked = rank_articles(
            [a_recent_cartoon, a_old, a_recent_major, a_dup_title],
            sim_rank_keys={a_recent_major.unique_key},
            now=now,
        )
        self.assertEqual(ranked[0].unique_key, a_recent_major.unique_key)

        diverse = select_top_diverse_articles(ranked, max_domestic=3, max_per_overseas=2)
        diverse_keys = [a.unique_key for a in diverse]
        self.assertIn(a_recent_major.unique_key, diverse_keys)
        self.assertNotIn(a_dup_title.unique_key, diverse_keys)

        with tempfile.TemporaryDirectory() as tmpdir:
            store = SentHistoryStore(path=Path(tmpdir) / "sent_history.json")
            self.assertEqual(store.record_sent([a_recent_major]), 1)

            reloaded = SentHistoryStore(path=Path(tmpdir) / "sent_history.json")
            unsent, skipped = reloaded.filter_unsent([a_recent_major, a_dup_title, a_recent_cartoon])
            self.assertEqual(skipped, 2)  # 원문 URL 일치 1건 + 제목 유사 1건 모두 차단
            self.assertEqual([a.unique_key for a in unsent], [a_recent_cartoon.unique_key])

    def test_monday_weekend_window_same_story_and_archive(self) -> None:
        from datetime import datetime

        # 1) 월요일 오전 06:30 -> 직전 금요일 00:00 ~ 월요일 06:30 (79시간)
        mon = datetime(2026, 11, 30, 6, 30, 0, tzinfo=KST)
        mon_hours, mon_desc = resolve_auto_collection_hours(mon)
        self.assertEqual(mon_hours, 79)
        self.assertIn("금·토·일·월", mon_desc)

        # 화요일 오전 06:30 -> 최근 24시간
        tue = datetime(2026, 12, 1, 6, 30, 0, tzinfo=KST)
        tue_hours, _ = resolve_auto_collection_hours(tue)
        self.assertEqual(tue_hours, 24)

        # 2) 제목 표현이 달라도 같은 사건(이용철 법무장관 임명)이면 동일 기사로 판별
        art1 = NewsArticle(
            "2026-11-30 06:30:00",
            "인권",
            "이용철 청문보고서 채택 직후 임명…수사·기소 분리 후 첫 법무장관",
            "이 장관은 78년 만의 형사사법 체제 대전환의 시기에 법무부 장관에 임명돼 막중한 책임감을 느낀다고 밝혔다.",
            "2026-11-29 21:00:00",
            "https://www.khan.co.kr/100",
            "https://n.news.naver.com/mnews/article/032/100",
            press="경향신문",
            category="정치",
            summary="수사·기소 분리 이후 첫 법무장관으로 이용철 장관이 임명됐다.",
            content="이용철 신임 법무부 장관이 청문보고서 채택 직후 임명됐다. 형사사법 체제 대전환을 강조했다.",
        )
        art2 = NewsArticle(
            "2026-11-30 06:30:00",
            "인권",
            "이 대통령, 이용철 임명 재가…석달 만에 법무장관 공백 해소",
            "이용철 신임 법무부 장관은 78년 만의 형사사법체제 대전환 시기에 막중한 책임감을 느낀다고 소감을 밝혔다.",
            "2026-11-29 21:05:00",
            "https://www.hani.co.kr/200",
            "https://n.news.naver.com/mnews/article/028/200",
            press="한겨레",
            category="정치",
            summary="정성호 전 장관 퇴임 석 달 만에 이용철 법무부 장관 임명이 재가됐다.",
            content="대통령이 이용철 법무부 장관 임명을 재가하며 공백을 해소했다.",
        )
        self.assertTrue(articles_are_same_story(art1, art2))
        picked = select_top_diverse_articles([art1, art2], max_domestic=3, max_per_overseas=2)
        self.assertEqual(len(picked), 1)

        # 3) 영구 분석용 아카이브 저장 및 sent_to_kakao 갱신 검증
        with tempfile.TemporaryDirectory() as tmpdir:
            archive = NewsArchiveStore(archive_dir=tmpdir)
            added1, total1 = archive.upsert_articles([art1, art2])
            self.assertEqual((added1, total1), (2, 2))

            art1.sent_to_kakao = True
            added2, total2 = archive.upsert_articles([art1])
            self.assertEqual((added2, total2), (0, 2))

            with archive.csv_path.open("r", encoding="utf-8-sig", newline="") as fp:
                rows = list(csv.DictReader(fp))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["sent_to_kakao"], "Y")
            self.assertEqual(rows[1]["sent_to_kakao"], "N")
            self.assertIn("형사사법", rows[0]["content"])
            self.assertTrue(archive.jsonl_path.exists())

    def test_refresh_token_expiry_warning_one_day_before(self) -> None:
        mock_resp = MagicMock(status_code=200, text='{"result_code":0}')
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        notifier = KakaoNotifier(
            rest_api_key="k",
            access_token="valid",
            refresh_token="ref",
            session=mock_session,
        )
        # 2026-11-29 발급 -> +60일 = 2027-01-28 만료
        warned_d2, left_d2 = notifier.check_and_warn_refresh_token_expiry(
            issued_at_str="2026-11-29",
            ttl_days=60,
            warn_before_days=1,
            today=date(2027, 1, 26),
        )
        self.assertFalse(warned_d2)
        self.assertEqual(left_d2, 2)
        mock_session.post.assert_not_called()

        # 만료 1일 전 (2027-01-27) -> 나와의 채팅 경고 발송
        warned_d1, left_d1 = notifier.check_and_warn_refresh_token_expiry(
            issued_at_str="2026-11-29",
            ttl_days=60,
            warn_before_days=1,
            today=date(2027, 1, 27),
        )
        self.assertTrue(warned_d1)
        self.assertEqual(left_d1, 1)
        mock_session.post.assert_called_once()

    def test_custom_plain_template_dispatch(self) -> None:
        mock_resp = MagicMock(status_code=200, text='{"result_code":0}')
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        notifier = KakaoNotifier(
            rest_api_key="k",
            access_token="valid",
            receiver_uuids=["u1"],
            plain_template_id=139424,
            session=mock_session,
        )
        plain_card = build_kakao_messages(
            [
                NewsArticle(
                    "2026-11-30 06:30:00",
                    "헌법",
                    "테스트 기사",
                    "요약",
                    "2026-11-30 05:00:00",
                    "https://www.hani.co.kr/1",
                    "https://n.news.naver.com/mnews/article/028/1",
                    press="한겨레",
                    category="정치",
                )
            ],
            topic_label="중2_사회 2주차",
            press_names=["한겨레"],
        )[-1]  # 마지막 요약표 카드

        notifier.send_single(plain_card)
        self.assertEqual(mock_session.post.call_args.args[0], KAKAO_MEMO_CUSTOM_SEND_URL)
        self.assertEqual(mock_session.post.call_args.kwargs["data"]["template_id"], "139424")

        notifier.send_to_friends(plain_card)
        self.assertEqual(mock_session.post.call_args.args[0], KAKAO_FRIENDS_CUSTOM_SEND_URL)
        self.assertEqual(mock_session.post.call_args.kwargs["data"]["template_id"], "139424")


if __name__ == "__main__":
    unittest.main()

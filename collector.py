"""네이버 뉴스 일일 자동 수집기 (언론사 지정 · 중2 사회 주간 커리큘럼 · 국내/해외 5권역 · 카카오톡 전송)."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

from dotenv import load_dotenv
import schedule

from classifier import OVERSEAS_REGIONS, OVERSEAS_SCOPE, REGION_SEARCH_ANCHORS
from curriculum import (
    DEFAULT_CONFIG_PATH,
    ActiveWeekPlan,
    get_active_week_plan,
    load_config,
    save_config,
)
from kakao_notifier import (
    DEFAULT_TOKEN_PATH,
    KakaoMessagePayload,
    KakaoNotifier,
    KakaoNotifierError,
    build_kakao_messages,
)
from naver_news_client import NaverNewsAPIError, NaverNewsClient, NewsArticle
from press_filter import DEFAULT_PRESS_NAMES, PRESS_CATALOG, PressInfo, resolve_press_names
from ranker import (
    filter_articles_by_hours,
    rank_articles,
    resolve_auto_collection_hours,
    select_top_diverse_articles,
)
from sent_history import SentHistoryStore
from storage import NewsArchiveStore, NewsStorage, group_articles_by_region, parse_output_formats
from summarizer import enrich_articles_with_summaries

KST = timezone(timedelta(hours=9))
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def setup_logging() -> logging.Logger:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    return logging.getLogger("news_collector")


def parse_csv_tokens(raw: str) -> list[str]:
    return [token.strip() for token in raw.split(",") if token.strip()]


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="네이버 뉴스 일일 자동 수집기 (언론사 필터 · 주간 커리큘럼 · 국내/해외 분류 · 카카오톡 전송)"
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="스케줄러 대기 없이 1회만 즉시 수집하고 종료합니다.",
    )
    parser.add_argument(
        "--wait-schedule",
        action="store_true",
        help="시작 시 즉시 실행하지 않고 설정된 시각까지 기다렸다가 매일 실행합니다.",
    )
    parser.add_argument(
        "--input",
        dest="interactive_input",
        action="store_true",
        help="실행 전에 터미널에서 키워드를 직접 입력합니다.",
    )
    parser.add_argument(
        "--setup",
        action="store_true",
        help="대화형 설정 메뉴(키워드·학년/주제·주차·언론사·실행시각 변경)를 엽니다.",
    )
    parser.add_argument(
        "--config",
        type=str,
        default=str(DEFAULT_CONFIG_PATH),
        help="커리큘럼/수집 설정 JSON 파일 경로",
    )
    parser.add_argument(
        "--profile",
        type=str,
        default=None,
        help="사용할 주제 프로필명 (예: 중2_사회, 중3_사회, 사용자_맞춤)",
    )
    parser.add_argument(
        "--week",
        type=int,
        default=None,
        help="특정 주차 번호를 임시로 지정 (예: --week 3)",
    )
    parser.add_argument(
        "--keywords",
        type=str,
        default=None,
        help="직접 지정할 키워드 (쉼표로 구분, 예: --keywords '인권,환경')",
    )
    parser.add_argument(
        "--keyword-mode",
        choices=["append", "replace"],
        default=None,
        help="사용자 키워드 적용 방식: append(주간 커리큘럼에 추가) 또는 replace(직접 입력 키워드만 사용)",
    )
    parser.add_argument(
        "--press",
        type=str,
        default=None,
        help="수집할 언론사 목록 (쉼표로 구분, 기본: 한겨레,JTBC,중앙일보,경향신문)",
    )
    parser.add_argument(
        "--all-press",
        action="store_true",
        help="언론사 필터를 끄고 전체 언론사를 대상으로 수집합니다.",
    )
    parser.add_argument(
        "--sort",
        choices=["date", "sim"],
        default=None,
        help="정렬 기준: date(최신순) 또는 sim(정확도순)",
    )
    parser.add_argument(
        "--time",
        dest="schedule_time",
        type=str,
        default=None,
        help="매일 자동 수집할 시각 (24시간 형식 HH:MM, 기본값: 06:30)",
    )
    parser.add_argument(
        "--hours",
        type=str,
        default="auto",
        help="수집 기간: auto(월요일=금·토·일·월 오전, 화~일=24시간), 숫자(시간), 0(제한 없음)",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        type=str,
        default=None,
        help="저장 형식: csv, json, xlsx, all (쉼표로 조합 가능)",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default=None,
        help="저장 폴더 경로 (미지정 시 .env의 OUTPUT_DIR 또는 data 사용)",
    )
    parser.add_argument(
        "--no-dedup",
        action="store_true",
        help="이전 실행 기록과 비교한 중복 제거를 건너뜁니다.",
    )
    parser.add_argument(
        "--no-kakao",
        action="store_true",
        help="카카오톡 전송을 건너뜁니다.",
    )
    parser.add_argument(
        "--kakao-mode",
        choices=["friends", "me", "both"],
        default=None,
        help="카카오톡 전송 대상: friends(친구에게), me(나에게), both(둘 다)",
    )
    parser.add_argument(
        "--dry-run-kakao",
        action="store_true",
        help="실제로 카카오톡을 보내지 않고 전송될 메시지 미리보기만 출력합니다.",
    )
    parser.add_argument(
        "--no-record-sent",
        action="store_true",
        help="테스트 발송 시 sent_history.json에 발송 이력을 기록하지 않습니다.",
    )
    return parser


def prompt_keywords_interactive(
    config: dict[str, Any],
    config_path: Path,
) -> tuple[list[str], str]:
    """터미널에서 사용자가 직접 키워드를 입력하고 적용 방식을 선택하도록 안내한다."""
    plan = get_active_week_plan(config)
    print("\n=== 키워드 직접 입력 ===")
    print(f"현재 주간 주제: {plan.topic_label}")
    print(f"이번 주 기본 키워드: {', '.join(plan.curriculum_keywords)}")
    if config.get("custom_keywords"):
        print(f"기존 사용자 키워드: {', '.join(config['custom_keywords'])}")

    raw = input("\n추가/검색할 키워드를 쉼표(,)로 구분해 입력하세요 (비우면 기존 유지): ").strip()
    if not raw:
        return list(config.get("custom_keywords", [])), config.get("custom_keyword_mode", "append")

    keywords = parse_csv_tokens(raw)
    print("\n적용 방식을 선택하세요:")
    print("  1) 이번 주 커리큘럼 키워드에 추가해서 함께 수집 (append)")
    print("  2) 방금 입력한 키워드만으로 수집 (replace)")
    mode_choice = input("선택 [1/2, 기본 1]: ").strip()
    mode = "replace" if mode_choice == "2" else "append"

    save_choice = input("이 설정을 다음 실행에도 유지하도록 저장할까요? (Y/n): ").strip().lower()
    if save_choice in {"", "y", "yes"}:
        config["custom_keywords"] = keywords
        config["custom_keyword_mode"] = mode
        save_config(config, config_path)
        print(f"[저장 완료] {config_path}")

    return keywords, mode


def run_setup_menu(config_path: Path) -> None:
    """커리큘럼·키워드·언론사·실행시각을 쉽게 관리하는 대화형 메뉴."""
    config = load_config(config_path)

    while True:
        plan = get_active_week_plan(config)
        print("\n" + "=" * 56)
        print("  네이버 뉴스 자동 수집기 설정 메뉴")
        print("=" * 56)
        print(f"  프로필     : {plan.profile_name} ({plan.profile_description})")
        print(f"  이번 주    : {plan.week_number}/{plan.total_weeks}주차 - {plan.topic_title}")
        print(f"  주간 키워드: {', '.join(plan.curriculum_keywords)}")
        print(
            f"  내 키워드  : {', '.join(plan.custom_keywords) if plan.custom_keywords else '(없음)'} "
            f"[모드: {config.get('custom_keyword_mode', 'append')}]"
        )
        print(f"  언론사     : {', '.join(config.get('press_filter', DEFAULT_PRESS_NAMES))}")
        print(f"  매일 실행  : {config.get('schedule_time', '08:00')} (24시간 주기)")
        print("-" * 56)
        print("  1. 내 키워드 직접 입력/수정")
        print("  2. 내 키워드 비우기 (주간 커리큘럼만 사용)")
        print("  3. 학년·주제 프로필 변경 / 새 프로필 추가")
        print("  4. 주차 변경 (자동 계산 / 특정 주차 고정) 및 시작일 변경")
        print("  5. 언론사 목록 변경")
        print("  6. 매일 실행 시각 변경 (HH:MM)")
        print("  0. 저장 후 종료")
        print("=" * 56)

        choice = input("메뉴 선택: ").strip()

        if choice == "1":
            prompt_keywords_interactive(config, config_path)
        elif choice == "2":
            config["custom_keywords"] = []
            config["custom_keyword_mode"] = "append"
            save_config(config, config_path)
            print("[완료] 사용자 키워드를 비웠습니다.")
        elif choice == "3":
            profiles = config.get("profiles", {})
            names = list(profiles.keys())
            print("\n등록된 프로필:")
            for idx, name in enumerate(names, start=1):
                desc = profiles[name].get("description", "")
                print(f"  {idx}. {name} - {desc}")
            print("  N. 새 프로필 만들기")
            sel = input("번호 또는 N 입력: ").strip()
            if sel.lower() == "n":
                new_name = input("새 프로필 이름 (예: 고1_통합사회): ").strip()
                new_desc = input("설명: ").strip()
                first_title = input("1주차 주제명: ").strip() or "1주차"
                first_kws = parse_csv_tokens(input("1주차 키워드(쉼표 구분): ").strip())
                if new_name and first_kws:
                    profiles[new_name] = {
                        "description": new_desc,
                        "weeks": [
                            {
                                "week": 1,
                                "title": first_title,
                                "keywords": first_kws,
                                "global_theme": first_kws[0],
                            }
                        ],
                    }
                    config["active_profile"] = new_name
                    config["week_override"] = None
                    save_config(config, config_path)
                    print(f"[완료] 새 프로필 '{new_name}'이 활성화되었습니다.")
            elif sel.isdigit() and 1 <= int(sel) <= len(names):
                config["active_profile"] = names[int(sel) - 1]
                config["week_override"] = None
                save_config(config, config_path)
                print(f"[완료] 프로필이 '{config['active_profile']}'(으)로 변경되었습니다.")
        elif choice == "4":
            print(f"\n현재 시작일: {config.get('week_start_date')} | 고정 주차: {config.get('week_override')}")
            print("  1) 자동 주차 계산 (매주 월요일마다 다음 주차로 자동 이동)")
            print("  2) 특정 주차로 고정")
            print("  3) 1주차 시작 날짜 변경 (예: 2027-03-01)")
            sub = input("선택: ").strip()
            if sub == "1":
                config["week_override"] = None
                save_config(config, config_path)
                print("[완료] 매주 자동 변경 모드로 설정되었습니다.")
            elif sub == "2":
                wk = input("고정할 주차 번호 입력: ").strip()
                if wk.isdigit() and int(wk) >= 1:
                    config["week_override"] = int(wk)
                    save_config(config, config_path)
                    print(f"[완료] {wk}주차로 고정되었습니다.")
            elif sub == "3":
                new_date = input("1주차 시작일 (YYYY-MM-DD): ").strip()
                try:
                    datetime.strptime(new_date, "%Y-%m-%d")
                    config["week_start_date"] = new_date
                    config["week_override"] = None
                    save_config(config, config_path)
                    print(f"[완료] 시작일이 {new_date}로 변경되었습니다.")
                except ValueError:
                    print("[오류] YYYY-MM-DD 형식으로 입력해 주세요.")
        elif choice == "5":
            available = ", ".join(p.name for p in PRESS_CATALOG)
            print(f"\n선택 가능한 언론사: {available}")
            raw_press = input("원하는 언론사를 쉼표(,)로 입력 (예: 한겨레,JTBC,중앙일보,경향신문): ").strip()
            if raw_press:
                try:
                    resolved = resolve_press_names(parse_csv_tokens(raw_press))
                    config["press_filter"] = [p.name for p in resolved]
                    save_config(config, config_path)
                    print(f"[완료] 언론사 설정: {', '.join(config['press_filter'])}")
                except ValueError as exc:
                    print(f"[오류] {exc}")
        elif choice == "6":
            new_time = input("매일 실행할 시각 (24시간 형식 HH:MM, 예 08:00): ").strip()
            if HHMM_RE.match(new_time):
                config["schedule_time"] = new_time
                save_config(config, config_path)
                print(f"[완료] 매일 {new_time} 실행으로 변경되었습니다.")
            else:
                print("[오류] HH:MM 형식(00:00 ~ 23:59)으로 입력해 주세요.")
        elif choice == "0":
            save_config(config, config_path)
            print("설정을 저장하고 메뉴를 종료합니다.")
            break


def supplement_overseas_regions(
    client: NaverNewsClient,
    existing_articles: list[NewsArticle],
    allowed_press: list[PressInfo],
    plan: ActiveWeekPlan,
    min_per_region: int,
    sort: str,
    logger: logging.Logger,
) -> list[NewsArticle]:
    """해외 5개 권역(북미, 동북아, 중동, 유럽, 동남아) 중 부족한 권역의 기사를 보충 수집한다."""
    if min_per_region <= 0:
        return []

    _, overseas_map = group_articles_by_region(existing_articles)
    existing_keys = {a.unique_key for a in existing_articles if a.unique_key}
    supplemented: list[NewsArticle] = []

    for region in OVERSEAS_REGIONS:
        current_count = len(overseas_map[region])
        if current_count >= min_per_region:
            continue

        needed = min_per_region - current_count
        anchors = REGION_SEARCH_ANCHORS[region]
        queries: list[str] = []

        # 1순위: 이번 주 주제(global_theme) + 권역 대표국 조합
        if plan.global_theme:
            for anchor in anchors[:2]:
                queries.append(f"{anchor} {plan.global_theme}")
        # 2순위: 권역 대표국 단독 검색 (주제 결합 기사가 적을 때 보완)
        for anchor in anchors:
            queries.append(anchor)

        collected_for_region: list[NewsArticle] = []
        for query in queries:
            if len(collected_for_region) >= needed:
                break
            try:
                candidates = client.search_news_by_press(
                    keyword=query,
                    allowed_press=allowed_press,
                    target_count=max(needed * 3, 6),
                    sort=sort,
                    topic=plan.topic_label,
                    max_pages=1,
                    record_keyword=f"해외:{region}({query})",
                )
            except NaverNewsAPIError as exc:
                logger.warning("해외 권역 '%s' 보충 검색(%s) 실패: %s", region, query, exc)
                continue

            # 네이버 세계 섹션(sid=104) 기사를 우선 선택해 해외 뉴스 정확도를 높인다.
            candidates.sort(key=lambda a: 0 if "sid=104" in a.link else 1)

            for art in candidates:
                if art.scope != OVERSEAS_SCOPE or art.region != region:
                    continue
                if art.unique_key in existing_keys:
                    continue
                existing_keys.add(art.unique_key)
                collected_for_region.append(art)
                if len(collected_for_region) >= needed:
                    break

        if collected_for_region:
            logger.info("해외 보충 수집 [%s]: %d건 추가", region, len(collected_for_region))
            supplemented.extend(collected_for_region)

    return supplemented


def collect_once(
    client: NaverNewsClient,
    storage: NewsStorage,
    config_path: Path,
    args: argparse.Namespace,
    formats: list[str],
    logger: logging.Logger,
    interactive_keywords: list[str] | None = None,
    interactive_mode: str | None = None,
) -> list[NewsArticle]:
    """설정을 다시 읽어(주간 자동 전환 반영) 1회 뉴스 수집·분류·저장·카톡 전송을 수행한다."""
    config = load_config(config_path)

    cli_keywords = (
        parse_csv_tokens(args.keywords)
        if args.keywords is not None
        else interactive_keywords
    )
    cli_mode = args.keyword_mode or interactive_mode

    plan = get_active_week_plan(
        config=config,
        profile_override=args.profile,
        week_override=args.week,
        cli_keywords=cli_keywords,
        cli_keyword_mode=cli_mode,
    )

    if args.all_press:
        allowed_press: list[PressInfo] = []
    else:
        raw_press_list = (
            parse_csv_tokens(args.press)
            if args.press is not None
            else list(config.get("press_filter", DEFAULT_PRESS_NAMES))
        )
        allowed_press = resolve_press_names(raw_press_list)

    press_names = [p.name for p in allowed_press]
    sort = args.sort or os.getenv("NEWS_SORT", "date").strip()
    target_per_keyword = int(config.get("target_per_keyword", 8))
    min_per_overseas = int(config.get("min_per_overseas_region", 2))

    # 수집 기간 결정 (auto: 월요일이면 금·토·일·월 오전 통합, 화~일은 최근 24시간)
    raw_hours = str(getattr(args, "hours", "auto")).strip().lower()
    if raw_hours == "auto":
        hours_window, period_desc = resolve_auto_collection_hours()
    else:
        hours_window = int(raw_hours)
        period_desc = f"최근 {hours_window}시간" if hours_window > 0 else "전체 기간"

    logger.info(
        "수집 시작 | 기간=[%s] | 주제=[%s] | 키워드=%s | 언론사=%s",
        period_desc,
        plan.topic_label,
        plan.effective_keywords,
        press_names if press_names else "전체",
    )

    all_fetched: list[NewsArticle] = []
    sim_rank_keys: set[str] = set()
    kw_target = max(target_per_keyword, 15 if hours_window >= 72 else 10)
    for keyword in plan.effective_keywords:
        try:
            # 1) 최신순(date)으로 최근 기사 확보
            recent_articles = client.search_news_by_press(
                keyword=keyword,
                allowed_press=allowed_press,
                target_count=kw_target,
                sort="date",
                topic=plan.topic_label,
                max_pages=2,
            )
            # 2) 정확도·관심도순(sim)으로 주요 기사 보강 및 관심도 시그널 수집
            sim_articles = client.search_news_by_press(
                keyword=keyword,
                allowed_press=allowed_press,
                target_count=max(6, kw_target // 2),
                sort="sim",
                topic=plan.topic_label,
                max_pages=1,
            )
            sim_rank_keys.update(a.unique_key for a in sim_articles if a.unique_key)
            combined = recent_articles + sim_articles
            logger.info("키워드 '%s': 지정 언론사 기사 %d건 조회(최신+주요)", keyword, len(combined))
            all_fetched.extend(combined)
        except NaverNewsAPIError as exc:
            logger.error("키워드 '%s' 수집 실패: %s", keyword, exc)

    # 최근 N시간 필터 적용 (부족하면 72시간까지 완화하되 최신성 점수로 최근 기사를 최우선 선별)
    if hours_window and hours_window > 0:
        within_window = filter_articles_by_hours(all_fetched, hours=hours_window)
        if len(within_window) >= 6:
            all_fetched = within_window
        else:
            wider = filter_articles_by_hours(all_fetched, hours=max(hours_window, 72))
            all_fetched = wider or all_fetched

    # 해외 5개 권역(북미, 동북아, 중동, 유럽, 동남아) 보충 수집
    overseas_extra = supplement_overseas_regions(
        client=client,
        existing_articles=all_fetched,
        allowed_press=allowed_press,
        plan=plan,
        min_per_region=min_per_overseas,
        sort=sort,
        logger=logger,
    )
    if hours_window and hours_window > 0:
        overseas_recent = filter_articles_by_hours(overseas_extra, hours=max(hours_window, 72))
        overseas_extra = overseas_recent or overseas_extra
    all_fetched.extend(overseas_extra)

    if not all_fetched:
        logger.warning("조건에 맞는 기사를 찾지 못했습니다.")
        return []

    use_history = not args.no_dedup
    new_articles, duplicate_count = storage.deduplicate(all_fetched, use_history=use_history)

    if not new_articles:
        logger.info("신규 기사 없음 (중복 %d건 제외)", duplicate_count)
        return []

    # 중요도·관심도 + 최신성 종합 랭킹 정렬
    new_articles = rank_articles(new_articles, sim_rank_keys=sim_rank_keys)

    # 보낼 기사뿐 아니라 수집된 모든 기사의 원문 본문 + 핵심 한 문장 요약 생성
    summary_method = enrich_articles_with_summaries(new_articles)
    logger.info("전체 기사 원문 본문 및 핵심 한 문장 요약 완료 (%s, %d건)", summary_method, len(new_articles))

    domestic, overseas = group_articles_by_region(new_articles)
    overseas_summary = ", ".join(f"{r} {len(overseas[r])}건" for r in OVERSEAS_REGIONS)
    logger.info(
        "분류 결과 | 국내 %d건 | 해외 %d건 (%s)",
        len(domestic),
        sum(len(v) for v in overseas.values()),
        overseas_summary,
    )

    # 카카오톡 전송 (이미 보낸 기사 + 동일 사건/내용 겹침 엄격 제외)
    kakao_failed = False
    kakao_cfg = config.get("kakao", {})
    kakao_enabled = bool(kakao_cfg.get("enabled", True)) and not args.no_kakao
    kakao_mode = (args.kakao_mode or str(kakao_cfg.get("mode", "friends"))).strip().lower()
    if kakao_enabled or args.dry_run_kakao:
        sent_store = SentHistoryStore()
        unsent_candidates, already_sent_skipped = sent_store.filter_unsent(new_articles)
        if already_sent_skipped:
            logger.info("이미 카카오톡으로 보낸 중복/동일사건 기사 %d건 제외", already_sent_skipped)

        max_dom = int(kakao_cfg.get("max_domestic", 3))
        max_ov = int(kakao_cfg.get("max_per_overseas_region", 2))
        targets_for_kakao = select_top_diverse_articles(
            unsent_candidates,
            max_domestic=max_dom,
            max_per_overseas=max_ov,
        )

        if not targets_for_kakao:
            logger.info("새로 보낼 미발송 기사가 없어 카카오톡 전송을 건너뜁니다.")
        else:
            messages = build_kakao_messages(
                articles=targets_for_kakao,
                topic_label=plan.topic_label,
                press_names=press_names,
                max_domestic=max_dom,
                max_per_overseas_region=max_ov,
            )
            notifier = KakaoNotifier(
                rest_api_key=os.getenv("KAKAO_REST_API_KEY", ""),
                client_secret=os.getenv("KAKAO_CLIENT_SECRET", ""),
                access_token=os.getenv("KAKAO_ACCESS_TOKEN", ""),
                refresh_token=os.getenv("KAKAO_REFRESH_TOKEN", ""),
                token_path=DEFAULT_TOKEN_PATH,
            )
            if args.dry_run_kakao:
                notifier.send_digest(messages, mode=kakao_mode, dry_run=True)
            elif not notifier.is_configured:
                logger.warning(
                    "카카오톡 토큰이 아직 설정되지 않아 전송을 건너뜁니다. "
                    "(.env에 KAKAO_REST_API_KEY 입력 후 `python kakao_auth.py` 실행)"
                )
            else:
                try:
                    sent_count = notifier.send_digest(messages, mode=kakao_mode, dry_run=False)
                    if not getattr(args, "no_record_sent", False):
                        for art in targets_for_kakao:
                            art.sent_to_kakao = True
                        recorded = sent_store.record_sent(targets_for_kakao)
                    else:
                        recorded = 0
                    target_label = (
                        f"친구({', '.join(notifier.receiver_names)})"
                        if kakao_mode == "friends"
                        else ("나와의 채팅" if kakao_mode == "me" else f"나+친구({', '.join(notifier.receiver_names)})")
                    )
                    logger.info(
                        "카카오톡 전송 완료 [%s] (%d건 발송, 발송 이력 %d건 기록)",
                        target_label,
                        sent_count,
                        recorded,
                    )
                except KakaoNotifierError as exc:
                    kakao_failed = True
                    logger.error("카카오톡 전송 실패: %s", exc)
                    if kakao_mode != "me":
                        try:
                            notifier.send_single(
                                KakaoMessagePayload(
                                    label="전송 실패 알림",
                                    text=f"⚠️ [뉴스 자동 발송 실패]\n{str(exc)[:140]}",
                                    url="https://github.com/JISUN-YOO91/news_scrab/actions",
                                    button_title="로그 확인",
                                )
                            )
                        except KakaoNotifierError:
                            pass

                # 카카오 리프레시 토큰 만료 D-1 경고 체크 (본인 '나와의 채팅'으로만 발송)
                issued_at = (
                    os.getenv("KAKAO_REFRESH_TOKEN_ISSUED_AT", "").strip()
                    or str(kakao_cfg.get("refresh_token_issued_at", "")).strip()
                )
                if issued_at:
                    try:
                        warned, days_left = notifier.check_and_warn_refresh_token_expiry(
                            issued_at_str=issued_at,
                            ttl_days=int(kakao_cfg.get("refresh_token_ttl_days", 60)),
                            warn_before_days=int(kakao_cfg.get("warn_before_expiry_days", 1)),
                            dry_run=False,
                        )
                        if warned:
                            logger.warning(
                                "카카오 리프레시 토큰 만료 임박 경고 전송 완료 (남은 일수: %s일)",
                                days_left,
                            )
                        elif days_left is not None:
                            logger.info("카카오 리프레시 토큰 잔여 유효기간: 약 %d일", days_left)
                    except KakaoNotifierError as exc:
                        logger.error("토큰 만료 경고 전송 실패: %s", exc)

    # 일일 파일(data/) 및 영구 분석용 아카이브(archive/news_archive.csv & .jsonl) 저장
    saved_paths = storage.save(
        new_articles,
        formats=formats,
        topic_label=plan.topic_label,
        press_names=press_names,
    )
    archive_store = NewsArchiveStore()
    archived_added, archived_total = archive_store.upsert_articles(new_articles)
    logger.info(
        "신규 %d건 일일 저장 완료 (중복 %d건 제외) -> %s | 영구 아카이브(archive/news_archive.csv): +%d건 (누적 %d건)",
        len(new_articles),
        duplicate_count,
        ", ".join(str(p) for p in saved_paths),
        archived_added,
        archived_total,
    )

    if kakao_failed:
        raise KakaoNotifierError("카카오톡 전송에 실패했습니다. 위 오류 로그를 확인해 주세요.")

    return new_articles


def main() -> int:
    load_dotenv(Path(__file__).resolve().parent / ".env")
    logger = setup_logging()
    args = build_arg_parser().parse_args()
    config_path = Path(args.config)

    if args.setup:
        run_setup_menu(config_path)
        return 0

    try:
        config = load_config(config_path)
    except (OSError, ValueError) as exc:
        logger.error("설정 파일 로드 실패: %s", exc)
        return 1

    interactive_keywords: list[str] | None = None
    interactive_mode: str | None = None
    if args.interactive_input:
        interactive_keywords, interactive_mode = prompt_keywords_interactive(config, config_path)

    client_id = os.getenv("NAVER_CLIENT_ID", "").strip()
    client_secret = os.getenv("NAVER_CLIENT_SECRET", "").strip()
    raw_format = args.output_format or os.getenv("OUTPUT_FORMAT", "csv,json")
    output_dir = args.output_dir or os.getenv("OUTPUT_DIR", "data")
    schedule_time = (
        args.schedule_time
        or os.getenv("SCHEDULE_TIME", "").strip()
        or str(config.get("schedule_time", "06:30")).strip()
    )

    if not HHMM_RE.match(schedule_time):
        logger.error("매일 실행 시각은 HH:MM(00:00~23:59) 형식이어야 합니다: %s", schedule_time)
        return 1

    try:
        formats = parse_output_formats(raw_format)
        client = NaverNewsClient(client_id=client_id, client_secret=client_secret)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1

    storage = NewsStorage(output_dir=output_dir)

    def job() -> None:
        try:
            collect_once(
                client=client,
                storage=storage,
                config_path=config_path,
                args=args,
                formats=formats,
                logger=logger,
                interactive_keywords=interactive_keywords,
                interactive_mode=interactive_mode,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("수집 작업 중 예기치 못한 오류: %s", exc)

    if args.once:
        try:
            collect_once(
                client=client,
                storage=storage,
                config_path=config_path,
                args=args,
                formats=formats,
                logger=logger,
                interactive_keywords=interactive_keywords,
                interactive_mode=interactive_mode,
            )
            return 0
        except Exception as exc:  # noqa: BLE001
            logger.error("수집/전송 작업 실패: %s", exc)
            return 1

    if not args.wait_schedule:
        job()

    schedule.every().day.at(schedule_time).do(job)
    logger.info(
        "일일 자동 수집 스케줄러 시작 (매일 %s, 24시간 주기) - 종료하려면 Ctrl+C",
        schedule_time,
    )

    try:
        while True:
            schedule.run_pending()
            time.sleep(1)
    except KeyboardInterrupt:
        logger.info("사용자 요청으로 수집기를 종료합니다.")
        return 0


if __name__ == "__main__":
    sys.exit(main())

"""주간 커리큘럼(중2 사회 등) 및 사용자 설정 관리 모듈."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any

KST = timezone(timedelta(hours=9))
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "curriculum_config.json"
DIRECT_INPUT_PROFILE = "직접 입력"


@dataclass
class ActiveWeekPlan:
    """현재 실행에 적용되는 주간 주제 및 키워드 계획."""

    profile_name: str
    profile_description: str
    week_number: int
    total_weeks: int
    topic_title: str
    curriculum_keywords: list[str]
    custom_keywords: list[str]
    effective_keywords: list[str]
    global_theme: str

    @property
    def topic_label(self) -> str:
        if self.profile_name == DIRECT_INPUT_PROFILE:
            return f"직접 입력: {self.topic_title}"
        return f"{self.profile_name} {self.week_number}주차: {self.topic_title}"


def load_config(config_path: str | Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"설정 파일을 찾을 수 없습니다: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def save_config(config: dict[str, Any], config_path: str | Path = DEFAULT_CONFIG_PATH) -> None:
    path = Path(config_path)
    path.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def get_active_week_plan(
    config: dict[str, Any],
    today: date | None = None,
    profile_override: str | None = None,
    week_override: int | None = None,
    cli_keywords: list[str] | None = None,
    cli_keyword_mode: str | None = None,
) -> ActiveWeekPlan:
    """오늘 날짜(또는 지정 주차)를 기준으로 이번 주 주제와 키워드를 계산한다."""
    profiles = config.get("profiles", {})
    profile_name = profile_override or config.get("active_profile", "중2_사회")

    if profile_name == DIRECT_INPUT_PROFILE:
        entered = [k.strip() for k in (cli_keywords or []) if k.strip()]
        deduped: list[str] = []
        for kw in entered:
            if kw not in deduped:
                deduped.append(kw)
        if not deduped:
            raise ValueError("직접 입력 모드에서는 검색할 키워드를 1개 이상 입력해 주세요.")
        return ActiveWeekPlan(
            profile_name=DIRECT_INPUT_PROFILE,
            profile_description="사용자가 직접 입력한 키워드로 검색",
            week_number=0,
            total_weeks=0,
            topic_title=", ".join(deduped),
            curriculum_keywords=[],
            custom_keywords=deduped,
            effective_keywords=deduped,
            global_theme=deduped[0],
        )

    if profile_name not in profiles:
        available = ", ".join(profiles.keys())
        raise ValueError(f"존재하지 않는 프로필입니다: '{profile_name}' (사용 가능: {available})")

    profile = profiles[profile_name]
    weeks = profile.get("weeks", [])
    if not weeks:
        raise ValueError(f"프로필 '{profile_name}'에 주차 정보가 없습니다.")

    total_weeks = len(weeks)
    effective_override = week_override if week_override is not None else config.get("week_override")

    if effective_override is not None:
        idx = (int(effective_override) - 1) % total_weeks
    else:
        current_day = today or datetime.now(KST).date()
        start_raw = config.get("week_start_date", current_day.isoformat())
        try:
            start_day = date.fromisoformat(start_raw)
        except ValueError:
            start_day = current_day
        elapsed_weeks = max(0, (current_day - start_day).days // 7)
        idx = elapsed_weeks % total_weeks

    week_entry = weeks[idx]
    curriculum_keywords = [str(k).strip() for k in week_entry.get("keywords", []) if str(k).strip()]

    custom_keywords = (
        [k.strip() for k in cli_keywords if k.strip()]
        if cli_keywords is not None
        else [str(k).strip() for k in config.get("custom_keywords", []) if str(k).strip()]
    )
    mode = (cli_keyword_mode or config.get("custom_keyword_mode", "append")).strip().lower()

    effective_keywords: list[str] = []
    if mode == "replace" and custom_keywords:
        source_list = custom_keywords
    else:
        source_list = curriculum_keywords + custom_keywords

    for kw in source_list:
        if kw not in effective_keywords:
            effective_keywords.append(kw)

    return ActiveWeekPlan(
        profile_name=profile_name,
        profile_description=profile.get("description", ""),
        week_number=int(week_entry.get("week", idx + 1)),
        total_weeks=total_weeks,
        topic_title=str(week_entry.get("title", f"{idx + 1}주차")),
        curriculum_keywords=curriculum_keywords,
        custom_keywords=custom_keywords,
        effective_keywords=effective_keywords,
        global_theme=str(week_entry.get("global_theme", "")).strip(),
    )

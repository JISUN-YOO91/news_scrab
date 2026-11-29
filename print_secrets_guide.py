"""Streamlit Cloud Secrets 및 GitHub Actions Secrets에 붙여넣을 값을 로컬 터미널에 출력하는 도우미.

주의: 출력되는 내용에는 비밀 API 키와 토큰이 포함되므로 외부에 공유하지 마세요!
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent


def main() -> None:
    load_dotenv(BASE_DIR / ".env")
    token_path = BASE_DIR / ".kakao_tokens.json"
    tokens = json.loads(token_path.read_text(encoding="utf-8")) if token_path.exists() else {}

    values = {
        "APP_PASSWORD": os.getenv("APP_PASSWORD", "team1234"),
        "NAVER_CLIENT_ID": os.getenv("NAVER_CLIENT_ID", "").strip(),
        "NAVER_CLIENT_SECRET": os.getenv("NAVER_CLIENT_SECRET", "").strip(),
        "KAKAO_REST_API_KEY": os.getenv("KAKAO_REST_API_KEY", "").strip(),
        "KAKAO_CLIENT_SECRET": os.getenv("KAKAO_CLIENT_SECRET", "").strip(),
        "KAKAO_REFRESH_TOKEN": str(tokens.get("refresh_token", "")).strip(),
        "KAKAO_RECEIVER_UUIDS": ",".join(tokens.get("receiver_uuids", [])),
        "KAKAO_RECEIVER_NAMES": ",".join(tokens.get("receiver_names", [])),
    }

    print("\n" + "=" * 64)
    print("[1] Streamlit Cloud > App settings > Secrets 에 그대로 붙여넣기:")
    print("=" * 64)
    for k, v in values.items():
        print(f'{k} = "{v}"')
    print('# (선택) AI 한 문장 요약 업그레이드 시 아래 중 하나 추가:')
    print('# GEMINI_API_KEY = ""')
    print('# OPENAI_API_KEY = ""')

    print("\n" + "=" * 64)
    print("[2] GitHub > Settings > Secrets and variables > Actions 에 각각 등록:")
    print("=" * 64)
    for k, v in values.items():
        if k == "APP_PASSWORD":
            continue
        status = "준비됨" if v else "비어있음"
        print(f"- {k}  ({status})")
    print("\n※ APP_PASSWORD는 원하는 팀원 전용 비밀번호로 바꿔서 넣으세요!\n")


if __name__ == "__main__":
    main()

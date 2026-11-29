"""카카오톡 '친구에게 보내기' / '나에게 보내기' OAuth 인증 및 수신 친구 선택 도우미."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
from urllib.parse import parse_qs, urlencode, urlparse
import webbrowser

from dotenv import load_dotenv
import requests

from curriculum import DEFAULT_CONFIG_PATH, load_config, save_config
from kakao_notifier import (
    DEFAULT_TOKEN_PATH,
    KAKAO_TOKEN_URL,
    KakaoFriend,
    KakaoMessagePayload,
    KakaoNotifier,
    KakaoNotifierError,
)

KST = timezone(timedelta(hours=9))
KAKAO_AUTH_URL = "https://kauth.kakao.com/oauth/authorize"


def extract_auth_code(raw_input: str) -> str:
    """사용자가 붙여넣은 리다이렉트 URL 또는 code 문자열에서 인가 코드를 추출한다."""
    text = raw_input.strip()
    if "code=" in text:
        parsed = urlparse(text)
        code_values = parse_qs(parsed.query).get("code", [])
        if code_values:
            return code_values[0].strip()
    return text


def build_auth_url(rest_api_key: str, redirect_uri: str) -> str:
    params = urlencode(
        {
            "client_id": rest_api_key,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "talk_message,friends",
        }
    )
    return f"{KAKAO_AUTH_URL}?{params}"


def select_friends_interactive(notifier: KakaoNotifier, auth_url: str) -> list[KakaoFriend]:
    """카카오 친구 목록을 조회하고 메시지를 보낼 친구를 선택해 저장한다."""
    print("\n=== 카카오톡 친구 목록 조회 ===")
    try:
        friends = notifier.get_friends()
    except KakaoNotifierError as exc:
        print(f"[오류] 친구 목록 조회 실패: {exc}")
        print("\n[확인 사항]")
        print("1. 카카오 디벨로퍼스 > 동의항목에서 '카카오 서비스 내 친구목록(friends)'이 활성화되어 있어야 합니다.")
        print("2. 이 스크립트를 다시 실행해 friends 권한까지 포함해 동의해 주세요.")
        return []

    if not friends:
        print("\n조회된 친구가 없습니다.")
        print("카카오 정책상 '친구에게 보내기' 목록에 친구가 나타나려면 아래 2가지가 필요합니다:")
        print("  1) 카카오 디벨로퍼스 > [앱 설정 > 팀 관리]에 받을 친구의 카카오 계정을 팀원(테스터)으로 초대·수락")
        print("  2) 받을 친구가 본인 폰/PC 브라우저에서 아래 주소로 1회 로그인하여 '친구목록 + 메시지 전송'에 동의:")
        print(f"\n     {auth_url}\n")
        print("친구 동의를 마친 뒤 `python kakao_auth.py --select-friends`를 다시 실행하면 목록에 나타납니다!")
        return []

    print("\n메시지를 보낼 수 있는 친구 목록:")
    for idx, friend in enumerate(friends, start=1):
        status = "수신 허용" if friend.allowed_msg else "수신 미동의"
        print(f"  {idx}. {friend.nickname} ({status})")

    raw_choice = input("\n뉴스를 보낼 친구 번호를 입력하세요 (여러 명은 쉼표 구분, 예: 1 또는 1,2): ").strip()
    if not raw_choice:
        print("친구를 선택하지 않았습니다.")
        return []

    selected: list[KakaoFriend] = []
    for token in raw_choice.split(","):
        token = token.strip()
        if not token.isdigit():
            continue
        pos = int(token)
        if 1 <= pos <= len(friends):
            friend = friends[pos - 1]
            if not friend.allowed_msg:
                print(f"[주의] '{friend.nickname}'님은 메시지 수신 동의가 꺼져 있어 전송이 실패할 수 있습니다.")
            if friend.uuid not in {f.uuid for f in selected}:
                selected.append(friend)

    if not selected:
        print("올바른 번호가 선택되지 않았습니다.")
        return []

    notifier.save_selected_friends(selected)
    print(f"[저장 완료] 선택된 수신 친구: {', '.join(f.nickname for f in selected)}")
    return selected


def main() -> int:
    load_dotenv(Path(__file__).resolve().parent / ".env")
    parser = argparse.ArgumentParser(description="카카오톡 친구에게 보내기 OAuth 인증 및 친구 선택 도우미")
    parser.add_argument(
        "--select-friends",
        action="store_true",
        help="이미 발급된 토큰으로 친구 목록만 다시 조회하여 수신 친구를 선택합니다.",
    )
    parser.add_argument(
        "--consent-url",
        action="store_true",
        help="받는 친구에게 전달할 1회 동의 링크만 출력합니다.",
    )
    args = parser.parse_args()

    rest_api_key = os.getenv("KAKAO_REST_API_KEY", "").strip()
    client_secret = os.getenv("KAKAO_CLIENT_SECRET", "").strip()
    redirect_uri = os.getenv("KAKAO_REDIRECT_URI", "https://localhost:5000/oauth").strip()

    if not rest_api_key:
        print("[오류] .env 파일에 KAKAO_REST_API_KEY가 설정되어 있지 않습니다.")
        print("1. https://developers.kakao.com 에서 애플리케이션 생성")
        print("2. [앱 키]의 REST API 키를 .env의 KAKAO_REST_API_KEY에 입력")
        print("3. [카카오 로그인] 활성화 및 Redirect URI 등록 (기본값: https://localhost:5000/oauth)")
        print("4. [동의항목]에서 '카카오톡 메시지 전송(talk_message)'과 '카카오 서비스 내 친구목록(friends)' 활성화")
        return 1

    auth_url = build_auth_url(rest_api_key, redirect_uri)

    if args.consent_url:
        print("\n=== 받는 친구(팀원)에게 전달할 1회 동의 링크 ===")
        print("1) 먼저 카카오 디벨로퍼스 > [팀 관리]에서 친구를 팀원으로 초대·수락하세요.")
        print("2) 친구가 아래 링크를 열어 본인 카카오 계정으로 로그인 후 전체 동의하면 완료됩니다.")
        print("   (로그인 후 '연결할 수 없음' 페이지가 떠도 동의는 정상 완료된 것입니다!)\n")
        print(auth_url)
        return 0

    notifier = KakaoNotifier(
        rest_api_key=rest_api_key,
        client_secret=client_secret,
        token_path=DEFAULT_TOKEN_PATH,
    )

    if not args.select_friends:
        print("\n=== 카카오톡 '친구에게 보내기' OAuth 인증 ===")
        print("1. 아래 주소를 브라우저에서 열어 **보내는 본인 계정**으로 로그인하고")
        print("   '카카오 서비스 내 친구목록' + '카카오톡 메시지 전송' 권한에 모두 동의하세요.")
        print(f"\n{auth_url}\n")
        print("2. 로그인 후 이동된 주소창의 전체 URL(또는 code= 뒤의 값)을 복사해 아래에 붙여넣으세요.")
        print("   (페이지에 연결할 수 없다고 나와도 정상입니다. 주소창의 URL만 복사하면 됩니다!)")

        open_now = input("\n브라우저로 바로 열까요? (Y/n): ").strip().lower()
        if open_now in {"", "y", "yes"}:
            webbrowser.open(auth_url)

        raw_code = input("\n리다이렉트 URL 또는 code 입력: ").strip()
        code = extract_auth_code(raw_code)
        if not code:
            print("[오류] 인가 코드가 비어 있습니다.")
            return 1

        payload = {
            "grant_type": "authorization_code",
            "client_id": rest_api_key,
            "redirect_uri": redirect_uri,
            "code": code,
        }
        if client_secret:
            payload["client_secret"] = client_secret

        response = requests.post(KAKAO_TOKEN_URL, data=payload, timeout=10)
        if response.status_code != 200:
            print(f"[오류] 토큰 발급 실패 (HTTP {response.status_code}): {response.text}")
            return 1

        token_data = response.json()
        existing = notifier._load_tokens()
        existing.update(token_data)
        now_kst = datetime.now(KST)
        existing["updated_at"] = now_kst.strftime("%Y-%m-%d %H:%M:%S")
        existing["refresh_token_issued_at"] = now_kst.date().isoformat()
        DEFAULT_TOKEN_PATH.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        try:
            cfg = load_config(DEFAULT_CONFIG_PATH)
            cfg.setdefault("kakao", {})["refresh_token_issued_at"] = now_kst.date().isoformat()
            save_config(cfg, DEFAULT_CONFIG_PATH)
        except OSError:
            pass
        print(f"\n[성공] 토큰이 저장되었습니다 -> {DEFAULT_TOKEN_PATH}")

        notifier = KakaoNotifier(
            rest_api_key=rest_api_key,
            client_secret=client_secret,
            token_path=DEFAULT_TOKEN_PATH,
        )

    selected = select_friends_interactive(notifier, auth_url)
    if selected:
        send_test = input("\n선택한 친구에게 지금 테스트 메시지를 보내볼까요? (Y/n): ").strip().lower()
        if send_test in {"", "y", "yes"}:
            notifier.send_to_friends(
                KakaoMessagePayload(
                    label="테스트",
                    text="[뉴스 자동 수집기] 친구에게 보내기 연동 테스트 성공! 이제 매일 자동으로 뉴스가 전송됩니다.",
                    url="https://news.naver.com",
                    button_title="네이버 뉴스",
                )
            )
            print(f"[성공] {', '.join(f.nickname for f in selected)}님에게 테스트 메시지를 보냈습니다!")

    return 0


if __name__ == "__main__":
    sys.exit(main())

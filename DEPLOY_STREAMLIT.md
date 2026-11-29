# GitHub + Streamlit Cloud + GitHub Actions 무료 온라인 배포 가이드

이 가이드를 따라 하면 **비용 0원**으로 팀원 전용 온라인 웹 UI(`https://...streamlit.app`)와 **매일 오전 8시(KST) 자동 카카오톡 발송**을 운영할 수 있습니다.

---

## 1단계: GitHub 비공개(Private) 저장소에 코드 올리기

1. [GitHub](https://github.com/new)에서 새 저장소 생성 (예: `naver-news-briefing`, 반드시 **Private** 선택)
2. 프로젝트 폴더(`d:\Agent AI\News Scrab`)에서 PowerShell 실행:
   ```powershell
   git init
   git add .
   git commit -m "Initial commit: Naver news briefing & KakaoTalk notifier"
   git branch -M main
   git remote add origin https://github.com/<본인아이디>/naver-news-briefing.git
   git push -u origin main
   ```
   *(안심하세요! `.gitignore`에 `.env`, `.kakao_tokens.json`, `.venv/`, `data/`가 모두 제외되어 있어 API 키와 토큰은 GitHub에 절대 올라가지 않습니다.)*

---

## 2단계: 붙여넣을 Secrets 값 한 번에 확인하기

로컬 PowerShell에서 아래 명령을 실행하면 Streamlit Cloud와 GitHub Actions에 붙여넣을 값이 깔끔하게 출력됩니다:
```powershell
.\.venv\Scripts\python.exe print_secrets_guide.py
```

---

## 3단계: Streamlit Community Cloud 배포 (팀원 전용 웹 UI)

1. [https://share.streamlit.io](https://share.streamlit.io) 접속 → GitHub 계정으로 로그인
2. **Create app** → **Deploy a public app from GitHub** (또는 Private 저장소 선택)
   - **Repository**: `<본인아이디>/naver-news-briefing`
   - **Branch**: `main`
   - **Main file path**: `streamlit_app.py`
3. **Advanced settings → Secrets** 창에 2단계에서 출력된 `[1]` 내용을 그대로 붙여넣고 **Deploy** 클릭!
   - `APP_PASSWORD`를 원하는 팀원 비밀번호로 설정하면 비밀번호를 아는 팀원만 접속할 수 있습니다.
4. 배포 완료 후 우측 상단 **Share → Sharing settings**에서 **Only specific people can view this app**을 켜고 팀원 이메일을 추가하면 이중으로 안전합니다!

---

## 4단계: GitHub Actions 매일 오전 6시 30분 자동 발송 & 데이터 축적 설정

1. GitHub 저장소 → **Settings → Secrets and variables → Actions → New repository secret**
2. 2단계에서 확인한 아래 7개 Secret을 등록:
   - `NAVER_CLIENT_ID`
   - `NAVER_CLIENT_SECRET`
   - `KAKAO_REST_API_KEY`
   - `KAKAO_CLIENT_SECRET` *(사용 중인 경우)*
   - `KAKAO_REFRESH_TOKEN`
   - `KAKAO_RECEIVER_UUIDS`
   - `KAKAO_RECEIVER_NAMES`
3. **Settings → Actions → General → Workflow permissions**를 **Read and write permissions**로 설정 *(발송 이력 `sent_history.json`과 분석 데이터 `archive/news_archive.csv` 자동 커밋용)*
4. GitHub 저장소 상단 **Actions** 탭 → **Daily Naver News Briefing to KakaoTalk** → **Run workflow** 버튼으로 수동 1회 테스트!
5. 이후부터는 PC가 꺼져 있어도 **매일 오전 06:30 (한국시간)**에 자동 실행됩니다:
   - **화~일요일**: 최근 24시간 기사 수집
   - **월요일**: **금·토·일·월 오전** 주말 통합 기사 수집
   - 수집된 모든 기사(제목·원문 본문·URL·핵심 한 문장 요약·분야·카톡 발송 여부)는 저장소의 **`archive/news_archive.csv`**와 **`archive/news_archive.jsonl`**에 매일 자동 누적됩니다.

---

## 참고: 카카오 리프레시 토큰 갱신 주기 (약 2개월마다 1회)
- 카카오 리프레시 토큰은 유효기간이 **60일**입니다.
- 약 두 달에 한 번 로컬에서 `.\.venv\Scripts\python.exe kakao_auth.py`를 실행해 새 토큰을 발급받은 뒤, `print_secrets_guide.py`로 나온 새 `KAKAO_REFRESH_TOKEN`만 Streamlit Secrets와 GitHub Secrets에 교체해 주시면 계속 유지됩니다.

# 네이버 뉴스 일일 자동 수집기 (중2 사회 커리큘럼 · 언론사 필터 · 국내/해외 5권역 · 카카오톡)

NAVER API HUB 뉴스 검색 API를 활용해 **지정 언론사(한겨레·JTBC·중앙일보·경향신문)** 기사만 선별 수집하고, **국내 / 해외(북미·동북아·중동·유럽·동남아)**로 분류해 **파일 저장(CSV/JSON/Excel/브리핑 TXT)** 및 **카카오톡 전송**까지 매일 1회(24시간 주기) 자동으로 실행합니다.

---

## 주요 기능
1. **언론사 지정 수집**: 기본값 `한겨레, JTBC, 중앙일보, 경향신문` (원하는 언론사로 자유롭게 변경 가능)
2. **매주 자동 변경되는 커리큘럼 주제**: `curriculum_config.json`에 **중학교 2학년 사회 16주 커리큘럼**이 기본 탑재되어 매주 주제가 바뀝니다. 학년이 바뀌면 `중3_사회`나 새 프로필로 손쉽게 전환할 수 있습니다.
3. **사용자 키워드 직접 입력**: `--input` 또는 `--setup` 메뉴로 원하는 키워드를 직접 입력(주간 커리큘럼에 추가 또는 대체)할 수 있습니다.
4. **국내 / 해외 5권역 자동 분류**: 국내 뉴스 + 해외(북미, 동북아, 중동, 유럽, 동남아) 권역별 분류 및 보충 수집.
5. **하루 1회(24시간 주기) 자동 실행**: 기본 매일 `08:00` 실행 (`--time HH:MM`으로 변경 가능).
6. **카카오톡 메신저 전송**: 기사 제목, 요약, URL을 정리해 카카오톡 '나와의 채팅'으로 전송 (리프레시 토큰 자동 갱신).

---

## 빠른 실행 가이드

### 1. 설정 메뉴 열기 (키워드 입력 · 학년/주제 변경 · 언론사 변경 · 실행 시각 변경)
```powershell
.\.venv\Scripts\python.exe collector.py --setup
```

### 2. 키워드를 직접 입력해서 바로 1회 수집 + 카톡 미리보기
```powershell
.\.venv\Scripts\python.exe collector.py --input --once --dry-run-kakao
```

### 3. 매일 1회(24시간 주기) 자동 수집 시작
```powershell
# 시작 시 1회 실행 후 매일 오전 8시 반복 (시각 변경: --time 07:30)
.\.venv\Scripts\python.exe collector.py
```

---

## 카카오톡 '친구에게 보내기' 연동 방법 (최초 1회)
1. [카카오 디벨로퍼스](https://developers.kakao.com)에서 애플리케이션 생성
2. **[앱 키]**에서 **REST API 키**를 복사해 `.env`에 추가:
   ```env
   KAKAO_REST_API_KEY=여기에_REST_API_키_입력
   KAKAO_REDIRECT_URI=https://localhost:5000/oauth
   ```
3. 카카오 디벨로퍼스 콘솔에서 아래 4가지를 설정:
   - **카카오 로그인** → 활성화 ON, Redirect URI에 `https://localhost:5000/oauth` 등록
   - **카카오 로그인 → 동의항목** → `카카오톡 메시지 전송(talk_message)` + `카카오 서비스 내 친구목록(friends)` 활성화
   - **플랫폼 → Web 사이트 도메인** → `https://news.naver.com`, `https://n.news.naver.com` 등록 (기사 보기 버튼 클릭용)
   - **앱 설정 → 팀 관리** → 뉴스를 받을 친구의 카카오 계정을 **팀원(테스터)**으로 초대 및 수락
4. **받을 친구의 1회 동의 진행**:
   ```powershell
   # 친구에게 전달할 동의 링크 출력
   .\.venv\Scripts\python.exe kakao_auth.py --consent-url
   ```
   받을 친구가 위 링크를 열어 본인 카카오 계정으로 로그인 후 동의하면 끝입니다.
5. **보내는 본인 인증 + 수신 친구 선택 + 테스트 전송**:
   ```powershell
   .\.venv\Scripts\python.exe kakao_auth.py
   ```
   이후 수신 친구만 바꾸고 싶을 때는 아래 명령만 실행하면 됩니다:
   ```powershell
   .\.venv\Scripts\python.exe kakao_auth.py --select-friends
   ```
   *(필요 시 `--kakao-mode me` 또는 `--kakao-mode both`로 나에게 보내기/동시 전송도 가능합니다.)*

---

## 저장 파일 (`data/` 폴더)
- `data/news_YYYY-MM-DD.csv` (Excel 한글 호환 `UTF-8 BOM`)
- `data/news_YYYY-MM-DD.json`
- `data/news_YYYY-MM-DD.xlsx` (`OUTPUT_FORMAT=all` 또는 `--format csv,xlsx`)
- `data/digest_YYYY-MM-DD.txt` (국내/해외 5권역별 읽기 편한 일일 브리핑 텍스트)

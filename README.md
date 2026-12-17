# claude-bybit-bot

Bybit USDT 무기한 선물 **모멘텀 스캘핑 봇** + 웹 대시보드.

| 파일 | 역할 |
|---|---|
| `momentum.py` | 매매 봇. 5분 내 ±2% 급등/급락 종목에 시장가 진입, 익절 0.3%(수수료 차감 후) / 손절 1% |
| `dashboard.py` | 거래 현황 웹 대시보드 (포트 8080, Basic 인증) |
| `deploy/` | systemd 서비스 파일과 GitHub 자동 업데이트 스크립트 |
| `.env.example` | 설정 항목 설명. 실제 값은 서버의 `.env` 에만 둔다 |

## 서버 구조 (Ubuntu)
- `/opt/bybit-bot` : 실행 폴더 (`.env`, `.venv`, 로그, 상태 파일)
- `/opt/bybit-bot-src` : 이 저장소의 클론
- `bybit-update.timer` 가 1분마다 `deploy/update.sh` 를 실행해 main 브랜치 변경을 반영하고
  바뀐 서비스(`bybit-bot`, `bybit-dash`)만 재시작한다. 기록: `/opt/bybit-bot/update.log`

## 보안
- API 키는 **거래 권한만**, 출금/이체 권한 없이, 서버 IP 제한으로 발급
- `.env`, 로그, 상태 파일은 `.gitignore` 로 제외되어 저장소에 올라가지 않는다

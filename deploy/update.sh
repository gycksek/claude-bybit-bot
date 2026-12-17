#!/usr/bin/env bash
# 1분마다 systemd 타이머가 실행. GitHub main 브랜치에 새 커밋이 있으면
# 받아서 /opt/bybit-bot 에 반영하고 바뀐 서비스만 재시작한다.
set -euo pipefail
SRC=/opt/bybit-bot-src
APP=/opt/bybit-bot
LOG=$APP/update.log
PY=$APP/.venv/bin/python

cd "$SRC"
git fetch -q origin main
LOCAL=$(git rev-parse HEAD)
REMOTE=$(git rev-parse origin/main)
[ "$LOCAL" = "$REMOTE" ] && exit 0

CHANGED=$(git diff --name-only "$LOCAL" "$REMOTE" | tr '\n' ' ')
git reset -q --hard origin/main
echo "$(date -u +%FT%TZ) ${LOCAL:0:7} -> ${REMOTE:0:7}: $CHANGED" >> "$LOG"

# 문법 오류가 있는 파일은 절대 배포하지 않는다 (봇이 죽는 것을 방지)
if ! "$PY" -m py_compile momentum.py dashboard.py 2>>"$LOG"; then
  echo "$(date -u +%FT%TZ) SYNTAX ERROR - deploy skipped" >> "$LOG"; exit 1
fi

bot=0; dash=0
case " $CHANGED " in *" requirements.txt "*)
  cp requirements.txt "$APP/"; "$APP/.venv/bin/pip" install -q -r requirements.txt; bot=1; dash=1;; esac
case " $CHANGED " in *" momentum.py "*)  cp momentum.py  "$APP/"; bot=1;;  esac
case " $CHANGED " in *" params.env "*)   cp params.env   "$APP/"; bot=1; dash=1;; esac
case " $CHANGED " in *" dashboard.py "*) cp dashboard.py "$APP/"; dash=1;; esac
case " $CHANGED " in *" deploy/update.sh "*) install -m 755 deploy/update.sh /usr/local/bin/bybit-update;; esac

if [ $bot = 1 ];  then systemctl restart bybit-bot;  echo "$(date -u +%FT%TZ) restarted bybit-bot"  >> "$LOG"; fi
if [ $dash = 1 ]; then systemctl restart bybit-dash; echo "$(date -u +%FT%TZ) restarted bybit-dash" >> "$LOG"; fi
exit 0

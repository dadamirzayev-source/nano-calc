#!/bin/bash
# Установка / обновление сервера Nano-calc (Ubuntu/Debian).
# Запуск: bash get.sh КЛЮЧ   (ключ можно не указывать при обновлении)
set -e
KEY_ARG="$1"; BOT_ARG="$2"; ADMIN_ARG="$3"; DEPLOY_ARG="$4"
DIR=/opt/nano-calc
REPO=https://github.com/dadamirzayev-source/nano-calc.git
ENVF=/etc/nano-calc.env
PORT=8091

echo "=== Nano-calc: установка программ ==="
export DEBIAN_FRONTEND=noninteractive
command -v git >/dev/null && command -v python3 >/dev/null || { apt-get update -qq; apt-get install -y -qq git python3 curl >/dev/null; }

echo "=== Загрузка кода ==="
if [ -d "$DIR/.git" ]; then
  if git -C "$DIR" fetch -q --depth 1 origin main 2>/dev/null; then git -C "$DIR" reset -q --hard origin/main
  else echo "Репозиторий недоступен (частный) — оставляю текущий код. Обновление кода: bash $DIR/server/update.sh"; fi
elif [ -f "$DIR/server/server.py" ]; then
  echo "Код уже установлен."
else
  rm -rf "$DIR"; git clone -q --depth 1 "$REPO" "$DIR"
fi
mkdir -p /var/lib/nano-calc

echo "=== Настройки ==="
OLDKEY=$(grep -s '^NANO_KEY=' "$ENVF" | cut -d= -f2-)
KEY="${KEY_ARG:-$OLDKEY}"
[ -n "$KEY" ] || KEY=$(python3 -c "import secrets;print(secrets.token_urlsafe(24))")
PUBIP=$(curl -4 -s --max-time 6 https://api.ipify.org || true)
[ -n "$PUBIP" ] || PUBIP=$(hostname -I | awk '{print $1}')
DOMAIN=$(grep -s '^NANO_DOMAIN=' "$ENVF" | cut -d= -f2-)
[ -n "$DOMAIN" ] || DOMAIN="nanocalc.${PUBIP//./-}.sslip.io"
OLDBOT=$(grep -s '^BOT_TOKEN=' "$ENVF" | cut -d= -f2-)
OLDADM=$(grep -s '^ADMIN_ID=' "$ENVF" | cut -d= -f2-)
BOT="${BOT_ARG:-$OLDBOT}"; ADM="${ADMIN_ARG:-$OLDADM}"
SUMAT=$(grep -s '^SUMMARY_AT=' "$ENVF" | cut -d= -f2-); SUMAT="${SUMAT:-09:00}"
OLDDEP=$(grep -s '^DEPLOY_KEY=' "$ENVF" | cut -d= -f2-); DEP="${DEPLOY_ARG:-$OLDDEP}"
HBP=$(grep -s '^HISSOBOT_PASSWORD=' "$ENVF" | cut -d= -f2-)
HBC=$(grep -s '^HISSOBOT_CLIENT=' "$ENVF" | cut -d= -f2-); HBC="${HBC:-Aziz Nano}"
HBL=$(grep -s '^HISSOBOT_LABEL=' "$ENVF" | cut -d= -f2-); HBL="${HBL:-Olim ako}"
if [ -z "$HBP" ] && [ -r /dev/tty ]; then
  echo
  echo "Связь с My-Hissobot (долг клиента «$HBC» в балансе как «$HBL»)."
  read -r -s -p "Пароль владельца My-Hissobot (Enter — пропустить): " HBP </dev/tty || true; echo
fi
if [ -z "$BOT" ] && [ -r /dev/tty ]; then
  echo
  echo "Telegram-бот Nano-calc (для установщиков и ежедневной сводки)."
  echo "Создайте НОВОГО бота у @BotFather (не используйте токен бота переводов) и вставьте токен."
  read -r -p "Токен бота (Enter — пропустить): " BOT </dev/tty || true
fi
if [ -n "$BOT" ] && [ -z "$ADM" ] && [ -r /dev/tty ]; then
  read -r -p "Ваш Telegram ID (узнать у @userinfobot): " ADM </dev/tty || true
fi
umask 077
cat > "$ENVF" <<CFG
NANO_KEY=$KEY
NANO_DB=/var/lib/nano-calc/nano.db
NANO_HOST=127.0.0.1
NANO_PORT=$PORT
NANO_DOMAIN=$DOMAIN
BOT_TOKEN=$BOT
ADMIN_ID=$ADM
SUMMARY_AT=$SUMAT
TZ_OFFSET=5
DEPLOY_KEY=$DEP
HISSOBOT_URL=http://127.0.0.1:8010
HISSOBOT_PASSWORD=$HBP
HISSOBOT_CLIENT=$HBC
HISSOBOT_LABEL=$HBL
NANO_FILES=/var/lib/nano-calc/files
CFG
umask 022

echo "=== Автозапуск ==="
cp "$DIR/server/nano-calc.service" /etc/systemd/system/nano-calc.service
chmod +x "$DIR/server/backup.sh" "$DIR/server/update.sh" 2>/dev/null || true
( crontab -l 2>/dev/null | grep -v nano-calc/server/backup.sh; echo "30 3 * * * $DIR/server/backup.sh" ) | crontab -
systemctl daemon-reload
systemctl enable nano-calc >/dev/null 2>&1
systemctl restart nano-calc
sleep 2

echo "=== HTTPS: $DOMAIN ==="
BUSY=$(ss -ltnp 2>/dev/null | grep -E ':(80|443)\s' | grep -v caddy || true)
if [ -n "$BUSY" ]; then
  echo "!!! Порты 80/443 заняты другой программой — HTTPS не настроен:"; echo "$BUSY"
else
  if ! command -v caddy >/dev/null; then
    apt-get install -y -qq caddy >/dev/null 2>&1 || {
      apt-get install -y -qq debian-keyring debian-archive-keyring apt-transport-https curl gpg >/dev/null
      curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
      curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt > /etc/apt/sources.list.d/caddy-stable.list
      apt-get update -qq && apt-get install -y -qq caddy >/dev/null
    }
  fi
  mkdir -p /etc/caddy
  printf '%s {\n    encode gzip\n    reverse_proxy 127.0.0.1:%s\n}\n' "$DOMAIN" "$PORT" > /etc/caddy/nanocalc.caddy
  if [ ! -f /etc/caddy/Caddyfile ] || grep -q '/usr/share/caddy' /etc/caddy/Caddyfile; then
    echo "import /etc/caddy/nanocalc.caddy" > /etc/caddy/Caddyfile
  elif ! grep -q 'nanocalc.caddy' /etc/caddy/Caddyfile; then
    echo "import /etc/caddy/nanocalc.caddy" >> /etc/caddy/Caddyfile
  fi
  command -v ufw >/dev/null && ufw status | grep -q active && { ufw allow 80/tcp >/dev/null; ufw allow 443/tcp >/dev/null; }
  systemctl enable caddy >/dev/null 2>&1 || true
  systemctl reload caddy 2>/dev/null || systemctl restart caddy
fi

OK=""
for i in 1 2 3 4 5 6 7 8 9 10; do
  curl -s --max-time 5 "https://$DOMAIN/api/ping" | grep -q nano-calc && { OK=1; break; }; sleep 3
done
echo
echo "=============================================="
if systemctl is-active --quiet nano-calc; then
  echo " Сервер Nano-calc работает."
  [ -n "$OK" ] && echo " Проверка HTTPS: OK" || echo " HTTPS ещё не отвечает (сертификат может появиться через 1-2 минуты)."
  echo " Адрес сервера: https://$DOMAIN"
  echo " Ключ доступа:  $KEY"
  if [ -n "$BOT" ]; then
    BN=$(curl -s --max-time 8 "https://api.telegram.org/bot$BOT/getMe" | python3 -c "import json,sys;print(json.load(sys.stdin).get('result',{}).get('username',''))" 2>/dev/null)
    [ -n "$BN" ] && echo " Telegram-бот:  @$BN (сводка каждый день в $SUMAT)" || echo " !!! Токен бота не подходит — проверьте его у @BotFather"
    [ -n "$ADM" ] || echo " !!! Не указан ваш Telegram ID — сводка приходить не будет"
    [ -n "$HBP" ] && echo " My-Hissobot: подключение — нажмите «Разрешить» в боте My-Hissobot" || echo " My-Hissobot: не подключён (пароль не указан)"
  else
    echo " Telegram-бот выключен (токен не указан). Повторите команду, чтобы добавить."
  fi
else
  echo " !!! Сервер не запустился. Журнал: journalctl -u nano-calc -n 30"
fi
echo "=============================================="

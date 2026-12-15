#!/usr/bin/env bash
# Camera NVR — установка в одну команду: ./install.sh
set -e
cd "$(dirname "$0")"
command -v docker >/dev/null || { echo "Устанавливаю Docker..."; curl -fsSL https://get.docker.com | sh; }
# если у текущего пользователя нет доступа к docker — используем sudo и добавляем его в группу docker
DOCKER="docker"
if ! docker info >/dev/null 2>&1; then
  DOCKER="sudo docker"
  [ "$(id -u)" -ne 0 ] && sudo usermod -aG docker "$USER" 2>/dev/null && echo "Пользователь $USER добавлен в группу docker (заработает после перелогина)."
fi

if [ ! -f .env ]; then
  cp .env.example .env
  IP=$(curl -fsS --max-time 5 https://api.ipify.org || hostname -I | awk '{print $1}')
  SECRET=$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 40)
  DBPW=$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)
  ADMINPW=$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 12)
  sed -i "s|YOUR_SERVER_IP|$IP|g; s|^SECRET_KEY=.*|SECRET_KEY=$SECRET|; s|^DB_PASSWORD=.*|DB_PASSWORD=$DBPW|; \
s|^DATABASE_URL=.*|DATABASE_URL=postgresql+asyncpg://camnvr:$DBPW@db:5432/camnvr|; s|^SUPERADMIN_PASSWORD=.*|SUPERADMIN_PASSWORD=$ADMINPW|" .env
  read -rp "Email суперадмина [admin@example.com]: " EMAIL || true
  [ -n "$EMAIL" ] && sed -i "s|^SUPERADMIN_EMAIL=.*|SUPERADMIN_EMAIL=$EMAIL|" .env
  read -rp "Токен Telegram-бота для клиентов (Enter — позже): " TOK || true
  [ -n "$TOK" ] && sed -i "s|^CLIENT_BOT_TOKEN=.*|CLIENT_BOT_TOKEN=$TOK|" .env
  read -rp "Токен бота суперадмина (Enter — использовать клиентского): " ATOK || true
  [ -n "$ATOK" ] && sed -i "s|^ADMIN_BOT_TOKEN=.*|ADMIN_BOT_TOKEN=$ATOK|" .env
  read -rp "Включить ИИ-поиск? Нужно ~3 ГБ диска и 2 ГБ RAM [y/N]: " AI || true
  PROFILES=""
  if [[ "$AI" =~ ^[YyДд] ]]; then sed -i "s|^# AI_URL=|AI_URL=|" .env; PROFILES="ai"; fi
  if [ -f cloudflare-tunnel.env ]; then
    grep -v '^COMPOSE_PROFILES=' cloudflare-tunnel.env >> .env
    PROFILES="${PROFILES:+$PROFILES,}tunnel"
    echo "Добавлены настройки Cloudflare Tunnel"
  fi
  # свободные порты (если 8000/8080 заняты другими сервисами)
  for v in "WEB_PORT 8000" "GATEWAY_PORT 8080"; do set -- $v; P=$2
    while (ss -ltn 2>/dev/null | grep -q ":$P ") ; do P=$((P+10000)); done
    echo "$1=$P" >> .env; done
  [ -n "$PROFILES" ] && echo "COMPOSE_PROFILES=$PROFILES" >> .env
  echo "Создан .env"
fi

$DOCKER compose up -d --build
. ./.env
echo
echo "================ Camera NVR запущен ================"
echo "Панель:      $PUBLIC_URL"
echo "Суперадмин:  $SUPERADMIN_EMAIL / $SUPERADMIN_PASSWORD"
echo "Узнать chat id для бота админа: напишите боту /id и впишите в ADMIN_CHAT_IDS в .env, затем: docker compose up -d"

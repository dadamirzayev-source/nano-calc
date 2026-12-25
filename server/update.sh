#!/bin/bash
# Обновление кода сервера Nano-calc из файла, который загрузил GitHub после сборки.
# Запуск (владелец): ssh root@СЕРВЕР "bash /opt/nano-calc/server/update.sh"
set -e
B=/var/lib/nano-calc/files/server-bundle.tar.gz
D=/opt/nano-calc/server
[ -f "$B" ] || { echo "Файл обновления не найден: $B"; exit 1; }
T=$(mktemp -d)
tar -xzf "$B" -C "$T" server.py get.sh update.sh backup.sh nano-calc.service miniapp.html
python3 -m py_compile "$T/server.py"
cp "$D/server.py" "$D/server.py.bak" 2>/dev/null || true
for f in server.py get.sh update.sh backup.sh nano-calc.service miniapp.html; do install -m 0644 "$T/$f" "$D/$f"; done
chmod +x "$D/get.sh" "$D/update.sh" "$D/backup.sh"
cp "$D/nano-calc.service" /etc/systemd/system/nano-calc.service
systemctl daemon-reload
systemctl restart nano-calc
rm -rf "$T"
sleep 2
systemctl is-active --quiet nano-calc && echo "Сервер Nano-calc обновлён и работает." || { echo "!!! Ошибка, возвращаю прошлую версию"; cp "$D/server.py.bak" "$D/server.py"; systemctl restart nano-calc; }

#!/bin/bash
# Ежедневная копия базы Nano-calc (хранится 30 дней)
DIR=/var/lib/nano-calc/backup; mkdir -p "$DIR"
python3 - <<'P'
import sqlite3, time
src = sqlite3.connect("/var/lib/nano-calc/nano.db")
dst = sqlite3.connect(time.strftime("/var/lib/nano-calc/backup/nano-%Y-%m-%d.db"))
src.backup(dst); dst.close(); src.close()
P
find "$DIR" -name 'nano-*.db' -mtime +30 -delete

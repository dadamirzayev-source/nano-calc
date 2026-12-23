#!/usr/bin/env python3
"""Сервер Nano-calc: хранит данные (склад, заказы, касса, баланс), синхронизирует телефоны,
Telegram-бот для установщиков и ежедневная сводка владельцу.
Только стандартная библиотека Python + SQLite. Слушает 127.0.0.1, наружу — через Caddy (HTTPS)."""
import hmac, html, json, os, queue, re, sqlite3, threading, time, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY = os.environ.get("NANO_KEY", "")
DB = os.environ.get("NANO_DB", "/var/lib/nano-calc/nano.db")
HOST = os.environ.get("NANO_HOST", "127.0.0.1")
PORT = int(os.environ.get("NANO_PORT", "8091"))
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMINS = {int(x) for x in re.findall(r"-?\d+", os.environ.get("ADMIN_ID", ""))}
SUMMARY_AT = os.environ.get("SUMMARY_AT", "09:00")
TZ = timezone(timedelta(hours=float(os.environ.get("TZ_OFFSET", "5"))))
TG_API = os.environ.get("TG_API", "https://api.telegram.org")

KINDS = {"cat", "item", "move", "rev", "order", "inst", "entry", "cash", "set"}
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
LOCK = threading.Lock()
NOTIFY = queue.Queue()
_last = [0]
BOT_NAME = [""]


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def conn():
    c = sqlite3.connect(DB, timeout=15)
    c.row_factory = sqlite3.Row
    return c


def tick():
    t = int(time.time() * 1000)
    if t <= _last[0]:
        t = _last[0] + 1
    _last[0] = t
    return t


def init():
    os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
    with conn() as c:
        c.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS docs(kind TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL,
            upd INTEGER NOT NULL, del INTEGER NOT NULL DEFAULT 0, srv INTEGER NOT NULL, PRIMARY KEY(kind,id));
        CREATE INDEX IF NOT EXISTS docs_srv ON docs(srv);
        CREATE TABLE IF NOT EXISTS sent(order_id TEXT PRIMARY KEY, inst TEXT, chat INTEGER, hash TEXT);
        CREATE TABLE IF NOT EXISTS state(chat INTEGER PRIMARY KEY, order_id TEXT);
        CREATE TABLE IF NOT EXISTS snaps(day TEXT PRIMARY KEY, total REAL, data TEXT);
        CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
        """)
        r = c.execute("SELECT max(srv) m FROM docs").fetchone()
        _last[0] = max(_last[0], r["m"] or 0)
        # перенос данных первой версии (таблицы items/settings)
        old = c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='items'").fetchone()
        done = c.execute("SELECT v FROM kv WHERE k='migrated_v1'").fetchone()
        if old and not done:
            now = tick()
            for r in c.execute("SELECT * FROM items"):
                data = {"n": r["n"], "cat": r["cat"], "unit": "шт", "buy": 0, "sell": r["p"]}
                c.execute("INSERT OR IGNORE INTO docs VALUES(?,?,?,?,?,?)",
                          ("item", r["id"], json.dumps(data, ensure_ascii=False), r["upd"], r["del"], now))
            sets = {r["k"]: r for r in c.execute("SELECT * FROM settings")} if c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='settings'").fetchone() else {}
            for k, iid, n in (("c5", "cab5", "Кабель UTP Cat5"), ("c6", "cab6", "Кабель UTP Cat6")):
                if k in sets and sets[k]["v"] > 0:
                    data = {"n": n, "cat": "cable", "unit": "м", "buy": 0, "sell": sets[k]["v"]}
                    c.execute("INSERT OR IGNORE INTO docs VALUES(?,?,?,?,?,?)",
                              ("item", iid, json.dumps(data, ensure_ascii=False), sets[k]["upd"], 0, now))
            if "svc" in sets:
                c.execute("INSERT OR IGNORE INTO docs VALUES(?,?,?,?,?,?)",
                          ("set", "main", json.dumps({"svc": sets["svc"]["v"]}), sets["svc"]["upd"], 0, now))
            c.execute("INSERT OR REPLACE INTO kv VALUES('migrated_v1','1')")


def kv_get(c, k, d=None):
    r = c.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return r["v"] if r else d


def kv_set(c, k, v):
    c.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (k, str(v)))


def load_all(c):
    D = {k: {} for k in KINDS}
    for r in c.execute("SELECT kind,id,data,upd FROM docs WHERE del=0"):
        if r["kind"] in D:
            d = json.loads(r["data"])
            d["id"], d["upd"] = r["id"], r["upd"]
            D[r["kind"]][r["id"]] = d
    return D


def get_doc(c, kind, iid):
    r = c.execute("SELECT data,upd,del FROM docs WHERE kind=? AND id=?", (kind, iid)).fetchone()
    if not r or r["del"]:
        return None
    d = json.loads(r["data"])
    d["id"], d["upd"] = iid, r["upd"]
    return d


def server_put(c, kind, doc):
    """Запись от имени сервера (бот). Время изменения — сейчас, побеждает старые правки."""
    data = {k: v for k, v in doc.items() if k not in ("id", "upd", "del")}
    t = tick()
    upd = max(int(time.time() * 1000), int(doc.get("upd") or 0) + 1)
    c.execute("INSERT OR REPLACE INTO docs VALUES(?,?,?,?,?,?)",
              (kind, doc["id"], json.dumps(data, ensure_ascii=False), upd, 0, t))


def sync(body):
    since = int(body.get("since") or 0)
    changes = body.get("changes") or []
    if not isinstance(changes, list) or len(changes) > 20000:
        raise ValueError("bad body")
    touched = []
    with LOCK, conn() as c:
        now = tick()
        for ch in changes:
            if not isinstance(ch, dict):
                continue
            kind, iid, upd, data = ch.get("kind"), ch.get("id"), ch.get("upd"), ch.get("data")
            if kind not in KINDS or not (isinstance(iid, str) and ID_RE.match(iid)) \
                    or not isinstance(upd, (int, float)) or not isinstance(data, dict):
                continue
            raw = json.dumps(data, ensure_ascii=False)
            if len(raw) > 200_000:
                continue
            row = c.execute("SELECT upd FROM docs WHERE kind=? AND id=?", (kind, iid)).fetchone()
            if row is None or upd > row["upd"]:
                if kind == "inst":  # привязку к Telegram ведёт сервер — не даём телефону её стереть
                    old = get_doc(c, "inst", iid)
                    if old and old.get("chat") and not data.get("chat"):
                        data = dict(data, chat=old["chat"])
                        raw = json.dumps(data, ensure_ascii=False)
                c.execute("INSERT OR REPLACE INTO docs VALUES(?,?,?,?,?,?)",
                          (kind, iid, raw, int(upd), 1 if ch.get("del") else 0, now))
                if kind in ("order", "inst"):
                    touched.append((kind, iid))
        docs = []
        for r in c.execute("SELECT kind,id,data,upd,del FROM docs WHERE srv>? ORDER BY srv", (since,)):
            docs.append({"kind": r["kind"], "id": r["id"], "upd": r["upd"], "del": r["del"], "data": json.loads(r["data"])})
    for t in touched:
        NOTIFY.put(t)
    return {"now": now, "docs": docs, "bot": BOT_NAME[0]}


# ---------------------------------------------------------------- расчёты (как в приложении)
def r2(v):
    return round((v or 0) * 100) / 100


def money(v):
    v = r2(v)
    s = f"{abs(v):,.2f}".replace(",", " ")
    if s.endswith(".00"):
        s = s[:-3]
    return ("−$" if v < 0 else "$") + s


def f(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def days_since(ms):
    return int((time.time() * 1000 - f(ms)) // 86_400_000)


def calc_all(D):
    sett = D["set"].get("main", {})
    svc_default = f(sett.get("svc", 10))

    def cat_svc(k):
        c = D["cat"].get(k)
        return bool(c.get("svc")) if c else k == "cam"

    def ocalc(o):
        L = o.get("lines") or []
        goods = sum(f(l.get("q")) * f(l.get("sell")) for l in L)
        cams = sum(f(l.get("q")) for l in L if cat_svc(l.get("cat")))
        rate = f(o["svcRate"]) if o.get("svcRate") is not None else svc_default
        sub = goods + cams * rate
        total = sub - sub * f(o.get("dsc")) / 100
        buy = sum(f(l.get("q")) * f(l.get("buy")) for l in L)
        cost = buy + f(o.get("instPay")) + sum(f(e.get("s")) for e in o.get("exp") or [])
        paid = sum(f(p.get("s")) for p in o.get("pays") or [])
        active = o.get("status") in ("work", "done")
        debt = max(r2(total - paid), 0) if active else 0
        return {"total": total, "cost": cost, "paid": paid, "debt": debt}

    sm = {i: 0.0 for i in D["item"]}
    for v in D["move"].values():
        if v.get("item") in sm:
            sm[v["item"]] += f(v.get("q"))
    for r in D["rev"].values():
        for l in r.get("lines") or []:
            if l.get("item") in sm:
                sm[l["item"]] += f(l.get("fact")) - f(l.get("sys"))
    for o in D["order"].values():
        if o.get("status") in ("work", "done"):
            for l in o.get("lines") or []:
                if l.get("item") in sm:
                    sm[l["item"]] -= f(l.get("q"))
    stock = sum(max(sm[i], 0) * f(it.get("buy")) for i, it in D["item"].items())

    ev = []
    for o in D["order"].values():
        for p in o.get("pays") or []:
            ev.append({"ts": f(p.get("ts")) or f(o.get("ts")), "s": f(p.get("s"))})
        if o.get("status") == "done" and f(o.get("instPay")) > 0:
            ev.append({"ts": f(o.get("doneAt")) or f(o.get("upd")), "s": -f(o.get("instPay"))})
        if o.get("status") in ("work", "done"):
            for e in o.get("exp") or []:
                ev.append({"ts": f(e.get("ts")) or f(o.get("ts")), "s": -f(e.get("s"))})
    for v in D["move"].values():
        if v.get("pay") == "cash":
            ev.append({"ts": f(v.get("ts")), "s": -f(v.get("q")) * f(v.get("buy"))})
    for k in D["cash"].values():
        kind = k.get("kind")
        ev.append({"ts": f(k.get("ts")), "s": f(k.get("s")) if kind == "in" else -f(k.get("s")) if kind == "out" else 0,
                   "chk": f(k.get("s")) if kind == "check" else None})
    ev.sort(key=lambda e: e["ts"])
    run, last = 0.0, None
    for e in ev:
        if e.get("chk") is not None:
            e["first"] = last is None
            e["diff"] = 0 if e["first"] else r2(e["chk"] - run)
            run, last = e["chk"], e
        else:
            run += e["s"]
    oc = {oid: ocalc(o) for oid, o in D["order"].items()}
    debts = sum(x["debt"] for x in oc.values())
    deb = sum(f(e.get("s")) for e in D["entry"].values() if e.get("kind") == "debit")
    cred = sum(f(e.get("s")) for e in D["entry"].values() if e.get("kind") == "credit")
    total = stock + debts + deb - cred  # касса в баланс не входит
    return {"sm": sm, "stock": stock, "cash": r2(run), "ev": ev, "last": last, "oc": oc,
            "debts": debts, "deb": deb, "cred": cred, "total": r2(total)}


def warnings(D, B, prev_total=None):
    W = []
    now_ms = time.time() * 1000
    neg = [it["n"] for i, it in D["item"].items() if B["sm"].get(i, 0) < 0]
    if neg:
        W.append("Остаток ушёл в минус: " + ", ".join(neg[:4]) + ("…" if len(neg) > 4 else "") + ". Проверьте приход или сделайте ревизию.")
    for oid, o in D["order"].items():
        c, t = B["oc"][oid], o.get("obj") or o.get("cli") or "заказ"
        if o.get("status") == "done" and c["debt"] > 0:
            d = days_since(o.get("doneAt") or o.get("upd"))
            if d >= 3:
                W.append(f"{t}: долг {money(c['debt'])} уже {d} дн. после установки.")
        if o.get("status") == "work":
            d = days_since(o.get("workAt") or o.get("ts"))
            if d >= 14:
                W.append(f"{t}: в процессе уже {d} дн.")
    if B["cash"] < 0:
        W.append(f"Касса в минусе ({money(B['cash'])}). Вероятно, не записан приход денег или начальный остаток.")
    L = B["last"]
    if L and L.get("diff"):
        W.append(f"Последний пересчёт кассы: расхождение {money(L['diff'])}. Возможно, не записан {'расход' if L['diff'] < 0 else 'приход'}.")
    if B["ev"] and (not L or days_since(L["ts"]) > 7):
        W.append(f"Кассу не пересчитывали {days_since(L['ts'])} дн." if L else "Кассу ещё ни разу не пересчитывали.")
    if B["ev"] and not any(e["s"] < 0 and now_ms - e["ts"] < 7 * 86_400_000 for e in B["ev"]):
        W.append("За 7 дней не записано ни одного расхода. Не забыли бензин, крепёж, связь?")
    revs = sorted(D["rev"].values(), key=lambda r: -f(r.get("ts")))
    if D["item"] and (not revs or days_since(revs[0].get("ts")) > 30):
        W.append(f"Последняя ревизия склада была {days_since(revs[0].get('ts'))} дн. назад." if revs else "Ревизию склада ещё не проводили.")
    if revs and days_since(revs[0].get("ts")) <= 7:
        sh = sum(max(f(l.get("sys")) - f(l.get("fact")), 0) * f(D["item"].get(l.get("item"), {}).get("buy"))
                 for l in revs[0].get("lines") or [])
        if sh > 0:
            W.append(f"Последняя ревизия: недостача на {money(sh)}.")
    nob = [i for i, it in D["item"].items() if f(it.get("buy")) <= 0 and B["sm"].get(i, 0) > 0]
    if nob:
        W.append(f"Нет цены закупки у {len(nob)} товаров на складе — баланс занижен.")
    if prev_total is not None:
        ch = B["total"] - prev_total
        if abs(ch) >= 100 and abs(ch) >= abs(prev_total) * 0.15:
            W.append(f"Баланс за сутки изменился на {money(ch)} — проверьте, всё ли записано верно.")
    return W


def summary_text(save=False):
    with LOCK, conn() as c:
        D = load_all(c)
        B = calc_all(D)
        today = datetime.now(TZ).strftime("%Y-%m-%d")
        prev = c.execute("SELECT data FROM snaps WHERE day<? ORDER BY day DESC LIMIT 1", (today,)).fetchone()
        # считаем из составляющих: в старых снимках total включал кассу
        p = json.loads(prev["data"]) if prev else None
        prev_total = r2(p["stock"] + p["debts"] + p["deb"] - p["cred"]) if p else None
        W = warnings(D, B, prev_total)
        if save:
            c.execute("INSERT OR REPLACE INTO snaps VALUES(?,?,?)", (today, B["total"], json.dumps(
                {"cash": B["cash"], "stock": B["stock"], "debts": B["debts"], "deb": B["deb"], "cred": B["cred"]})))
    e = html.escape
    lines = [f"📊 <b>Сводка Nano-calc — {datetime.now(TZ).strftime('%d.%m.%Y')}</b>", ""]
    ch = f" (вчера {money(prev_total)}, {'+' if B['total'] - prev_total >= 0 else ''}{money(B['total'] - prev_total)})" if prev_total is not None else ""
    lines.append(f"💰 Баланс: <b>{money(B['total'])}</b>{ch}")
    lines.append(f"   Склад {money(B['stock'])} · Долги клиентов {money(B['debts'])}")
    lines.append(f"   Мне должны {money(B['deb'])} · Я должен {money(B['cred'])}")
    work = [o for o in D["order"].values() if o.get("status") == "work"]
    lines.append(f"📋 В процессе: {len(work)}")
    debtors = sorted([(o, B["oc"][oid]["debt"]) for oid, o in D["order"].items() if B["oc"][oid]["debt"] > 0], key=lambda x: -x[1])
    lines.append("")
    if debtors:
        lines.append(f"💸 <b>Должники ({len(debtors)}) — {money(sum(d for _, d in debtors))}:</b>")
        for o, d in debtors[:20]:
            who = ", ".join(x for x in (o.get("cli"), o.get("tel")) if x)
            dd = f", {days_since(o['doneAt'])} дн." if o.get("doneAt") else ""
            lines.append(f"• {e(o.get('obj') or o.get('no') or '')}{' (' + e(who) + ')' if who else ''} — <b>{money(d)}</b>{dd}")
    else:
        lines.append("💸 Должников нет.")
    lines.append("")
    if W:
        lines.append("⚠️ <b>Внимание:</b>")
        lines += ["• " + e(w) for w in W]
    else:
        lines.append("✅ Замечаний нет.")
    return "\n".join(lines)


# ---------------------------------------------------------------- Telegram
def tg(method, **params):
    if not BOT_TOKEN:
        return None
    data = json.dumps(params).encode()
    req = urllib.request.Request(f"{TG_API}/bot{BOT_TOKEN}/{method}", data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=70) as r:
            res = json.loads(r.read())
            return res.get("result") if res.get("ok") else None
    except (urllib.error.URLError, OSError, ValueError) as ex:
        log("tg error", method, ex)
        return None


def send(chat, text, **kw):
    return tg("sendMessage", chat_id=chat, text=text, parse_mode="HTML", disable_web_page_preview=True, **kw)


def phone9(s):
    d = re.sub(r"\D", "", str(s or ""))
    return d[-9:] if len(d) >= 9 else ""


def order_text(o, title):
    e = html.escape
    L = [f"{title} <b>{e(o.get('no') or '')}</b>"]
    if o.get("obj"):
        L.append(f"📍 Объект: {e(o['obj'])}")
    who = " · ".join(x for x in (o.get("cli"), o.get("tel")) if x)
    if who:
        L.append(f"👤 Клиент: {e(who)}")
    if o.get("addr"):
        L.append(f"🏠 Адрес: {e(o['addr'])}")
    L.append("")
    L.append("📦 <b>Забрать со склада:</b>")
    items = [l for l in o.get("lines") or [] if f(l.get("q")) > 0]
    for l in items:
        q = f(l.get("q"))
        L.append(f"• {e(l.get('n') or '')} — {int(q) if q == int(q) else q} {e(l.get('unit') or 'шт')}")
    if not items:
        L.append("• —")
    if o.get("note"):
        L += ["", f"📝 {e(o['note'])}"]
    return "\n".join(L)


def done_kb(oid):
    return {"inline_keyboard": [[{"text": "✅ Установка завершена", "callback_data": f"done:{oid}"}]]}


def order_hash(o):
    keep = [o.get(k) for k in ("status", "inst", "obj", "cli", "tel", "addr", "note")]
    keep.append([(l.get("n"), l.get("q"), l.get("unit")) for l in o.get("lines") or []])
    return json.dumps(keep, ensure_ascii=False, sort_keys=True)


def process_order(oid):
    with LOCK, conn() as c:
        o = get_doc(c, "order", oid)
        s = c.execute("SELECT * FROM sent WHERE order_id=?", (oid,)).fetchone()
        inst = get_doc(c, "inst", o.get("inst")) if o and o.get("inst") else None
        chat = inst.get("chat") if inst else None
    if o and o.get("status") == "work" and chat:
        h = order_hash(o)
        if s and s["inst"] == o.get("inst") and s["hash"] == h:
            return
        if s and s["inst"] != o.get("inst") and s["chat"]:
            send(s["chat"], f"↩️ Заказ <b>{html.escape(o.get('no') or '')}</b> снят с вас.")
        title = "✏️ Заказ изменён" if s and s["inst"] == o.get("inst") else "🆕 Новый заказ"
        send(chat, order_text(o, title), reply_markup=done_kb(oid))
        with LOCK, conn() as c:
            c.execute("INSERT OR REPLACE INTO sent VALUES(?,?,?,?)", (oid, o.get("inst"), chat, h))
        return
    if s:
        if s["chat"] and (not o or o.get("status") in ("cancel", "calc") or o.get("inst") != s["inst"]):
            what = "отменён" if (not o or o.get("status") == "cancel") else "снят с вас"
            send(s["chat"], f"❌ Заказ <b>{html.escape((o or {}).get('no') or '')}</b> {what}.")
        with LOCK, conn() as c:
            c.execute("DELETE FROM sent WHERE order_id=?", (oid,))


def notify_worker():
    while True:
        kind, iid = NOTIFY.get()
        try:
            if kind == "order":
                process_order(iid)
            elif kind == "inst":
                with LOCK, conn() as c:
                    ids = [r["id"] for r in c.execute("SELECT id,data FROM docs WHERE kind='order' AND del=0")
                           if json.loads(r["data"]).get("inst") == iid]
                for oid in ids:
                    process_order(oid)
        except Exception as ex:  # noqa
            log("notify error", ex)


def inst_by_chat(c, chat):
    for r in c.execute("SELECT id,data,upd FROM docs WHERE kind='inst' AND del=0"):
        d = json.loads(r["data"])
        if d.get("chat") == chat:
            d["id"], d["upd"] = r["id"], r["upd"]
            return d
    return None


def active_orders(c, iid):
    out = []
    for r in c.execute("SELECT id,data,upd FROM docs WHERE kind='order' AND del=0"):
        d = json.loads(r["data"])
        if d.get("inst") == iid and d.get("status") == "work":
            d["id"] = r["id"]
            out.append(d)
    return out


def send_orders(chat, iid):
    with LOCK, conn() as c:
        L = active_orders(c, iid)
    if not L:
        send(chat, "Активных заказов нет.")
    for o in L:
        send(chat, order_text(o, "🔧 Заказ"), reply_markup=done_kb(o["id"]))


def handle(u):
    if "callback_query" in u:
        q = u["callback_query"]
        chat = q["message"]["chat"]["id"]
        data = q.get("data") or ""
        tg("answerCallbackQuery", callback_query_id=q["id"])
        if data.startswith("done:"):
            oid = data[5:]
            with LOCK, conn() as c:
                inst = inst_by_chat(c, chat)
                o = get_doc(c, "order", oid)
                ok = inst and o and o.get("inst") == inst["id"] and o.get("status") == "work"
                if ok:
                    c.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (chat, oid))
            if ok:
                send(chat, f"Заказ <b>{html.escape(o.get('no') or '')}</b>: напишите короткий комментарий об установке "
                           f"(что сделано, замечания). Если нечего добавить — отправьте «-».")
            else:
                send(chat, "Этот заказ уже не активен или закреплён не за вами.")
        return
    m = u.get("message")
    if not m:
        return
    chat = m["chat"]["id"]
    uid = m.get("from", {}).get("id")
    text = (m.get("text") or "").strip()
    if uid in ADMINS:
        if text.startswith("/svodka") or text.startswith("/summary"):
            send(chat, summary_text())
        else:
            send(chat, "Здравствуйте! Это бот Nano-calc.\nКаждый день в " + SUMMARY_AT +
                 " я присылаю сводку: баланс, должники и предупреждения.\nКоманда /svodka — сводка сейчас.\n"
                 "Сюда же приходят отметки установщиков о завершении работ.")
        return
    mm = re.match(r"^/start\s+([A-Za-z0-9_-]{6,64})$", text)
    if mm:
        code = mm.group(1)
        with LOCK, conn() as c:
            found = None
            for r in c.execute("SELECT id,data,upd FROM docs WHERE kind='inst' AND del=0"):
                d = json.loads(r["data"])
                if d.get("code") and hmac.compare_digest(str(d["code"]), code):
                    d["id"], d["upd"] = r["id"], r["upd"]
                    found = d
                    break
            if found:
                old = found.get("chat")
                found["chat"] = chat
                server_put(c, "inst", found)
                c.execute("UPDATE sent SET chat=? WHERE inst=?", (chat, found["id"]))
        if found:
            name = html.escape(found.get("n") or "")
            send(chat, f"Готово, {name}! Вы подключены к Nano-calc.\nСюда будут приходить ваши заказы: что забрать со склада и куда ехать.\n/zakazy — активные заказы.",
                 reply_markup={"remove_keyboard": True})
            if old and old != chat:
                send(old, "Ваш аккаунт Nano-calc подключён на другом Telegram. Здесь заказы больше приходить не будут.")
            for a in ADMINS:
                send(a, f"🔗 Установщик <b>{name}</b> подключился к боту по ссылке.")
            send_orders(chat, found["id"])
        else:
            send(chat, "Ссылка недействительна. Попросите у владельца новую ссылку.")
        return
    if "contact" in m:
        ct = m["contact"]
        if ct.get("user_id") != uid:
            send(chat, "Отправьте, пожалуйста, свой номер кнопкой ниже.")
            return
        p = phone9(ct.get("phone_number"))
        with LOCK, conn() as c:
            found = None
            for r in c.execute("SELECT id,data,upd FROM docs WHERE kind='inst' AND del=0"):
                d = json.loads(r["data"])
                if p and phone9(d.get("tel")) == p:
                    d["id"], d["upd"] = r["id"], r["upd"]
                    found = d
                    break
            if found:
                found["chat"] = chat
                server_put(c, "inst", found)
        if found:
            send(chat, f"Готово, {html.escape(found.get('n') or '')}! Вы подключены к Nano-calc.\n"
                       f"Сюда будут приходить ваши заказы. /zakazy — активные заказы.", reply_markup={"remove_keyboard": True})
            for a in ADMINS:
                send(a, f"🔗 Установщик <b>{html.escape(found.get('n') or '')}</b> подключился к боту.")
            send_orders(chat, found["id"])
        else:
            send(chat, "Ваш номер не найден в бригаде. Попросите владельца добавить вас в Nano-calc (Настройки → Бригада установщиков) с этим номером, потом отправьте номер ещё раз.")
        return
    with LOCK, conn() as c:
        inst = inst_by_chat(c, chat)
        st = c.execute("SELECT order_id FROM state WHERE chat=?", (chat,)).fetchone()
    if not inst:
        send(chat, "Здравствуйте! Чтобы получать заказы, откройте ссылку-приглашение от владельца или отправьте свой номер кнопкой ниже.",
             reply_markup={"keyboard": [[{"text": "📱 Отправить мой номер", "request_contact": True}]],
                           "resize_keyboard": True, "one_time_keyboard": True})
        return
    if st and text and not text.startswith("/"):
        note = "" if text in ("-", "—") else text[:1000]
        with LOCK, conn() as c:
            c.execute("DELETE FROM state WHERE chat=?", (chat,))
            o = get_doc(c, "order", st["order_id"])
            ok = o and o.get("inst") == inst["id"] and o.get("status") == "work"
            if ok:
                o.update(status="done", doneAt=int(time.time() * 1000), doneNote=note, doneBy=inst.get("n") or "установщик")
                server_put(c, "order", o)
                c.execute("DELETE FROM sent WHERE order_id=?", (o["id"],))
        if ok:
            send(chat, f"✅ Спасибо! Заказ <b>{html.escape(o.get('no') or '')}</b> отмечен как завершённый.")
            for a in ADMINS:
                send(a, f"✅ <b>{html.escape(inst.get('n') or '')}</b> завершил установку: "
                        f"{html.escape(o.get('obj') or o.get('no') or '')}" + (f"\n💬 {html.escape(note)}" if note else ""))
        else:
            send(chat, "Заказ уже не активен.")
        return
    send_orders(chat, inst["id"])


def bot_loop():
    me = None
    while not me:
        me = tg("getMe")
        if not me:
            time.sleep(15)
    BOT_NAME[0] = me.get("username") or ""
    log("bot @" + BOT_NAME[0])
    tg("setMyCommands", commands=[{"command": "zakazy", "description": "Мои активные заказы"},
                                  {"command": "svodka", "description": "Сводка (для владельца)"}])
    with conn() as c:
        off = int(kv_get(c, "tg_offset", "0"))
    while True:
        ups = tg("getUpdates", offset=off, timeout=50, allowed_updates=["message", "callback_query"])
        if ups is None:
            time.sleep(5)
            continue
        for u in ups:
            off = u["update_id"] + 1
            try:
                handle(u)
            except Exception as ex:  # noqa
                log("handle error", ex)
        if ups:
            with conn() as c:
                kv_set(c, "tg_offset", off)


def summary_loop():
    hh, mm = (int(x) for x in SUMMARY_AT.split(":"))
    while True:
        try:
            now = datetime.now(TZ)
            today = now.strftime("%Y-%m-%d")
            with conn() as c:
                last = kv_get(c, "summary_day", "")
            if (now.hour, now.minute) >= (hh, mm) and last != today:
                text = summary_text(save=True)
                for a in ADMINS:
                    send(a, text)
                with conn() as c:
                    kv_set(c, "summary_day", today)
                log("summary sent")
        except Exception as ex:  # noqa
            log("summary error", ex)
        time.sleep(30)


# ---------------------------------------------------------------- HTTP
class H(BaseHTTPRequestHandler):
    server_version = "NanoCalc/2.0"

    def _send(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self._cors()
        self.end_headers()
        self.wfile.write(data)

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Max-Age", "86400")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        if self.path.split("?")[0] in ("/api/ping", "/"):
            return self._send(200, {"ok": True, "app": "nano-calc", "v": 2})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path.split("?")[0] != "/api/sync":
            return self._send(404, {"error": "not found"})
        if not KEY or not hmac.compare_digest(self.headers.get("X-Key", ""), KEY):
            return self._send(401, {"error": "bad key"})
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if size > 20_000_000:
                return self._send(413, {"error": "too large"})
            body = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
            return self._send(200, sync(body))
        except (ValueError, json.JSONDecodeError):
            return self._send(400, {"error": "bad request"})

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    if not KEY:
        raise SystemExit("NANO_KEY не задан")
    init()
    threading.Thread(target=notify_worker, daemon=True).start()
    if BOT_TOKEN:
        threading.Thread(target=bot_loop, daemon=True).start()
        if ADMINS:
            threading.Thread(target=summary_loop, daemon=True).start()
    else:
        log("BOT_TOKEN не задан — Telegram-бот выключен")
    log(f"Nano-calc server on {HOST}:{PORT}")
    ThreadingHTTPServer((HOST, PORT), H).serve_forever()

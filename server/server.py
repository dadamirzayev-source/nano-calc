#!/usr/bin/env python3
"""Сервер Nano-calc: хранит данные (склад, заказы, касса, баланс), синхронизирует телефоны,
Telegram-бот для установщиков и ежедневная сводка владельцу.
Только стандартная библиотека Python + SQLite. Слушает 127.0.0.1, наружу — через Caddy (HTTPS)."""
import hashlib, hmac, html, json, urllib.parse, os, queue, re, sqlite3, threading, time, urllib.request, urllib.error, uuid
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
DEPLOY_KEY = os.environ.get("DEPLOY_KEY", "")
FILES = os.environ.get("NANO_FILES", os.path.join(os.path.dirname(DB) or ".", "files"))
APK = os.path.join(FILES, "Nano-calc.apk")
HB_URL = os.environ.get("HISSOBOT_URL", "http://127.0.0.1:8010").rstrip("/")
HB_PASSWORD = os.environ.get("HISSOBOT_PASSWORD", "")
HB_CLIENT = os.environ.get("HISSOBOT_CLIENT", "Aziz Nano")
HB_LABEL = os.environ.get("HISSOBOT_LABEL", "Olim ako")
APK_META = os.path.join(FILES, "app.json")
BUNDLE = os.path.join(FILES, "server-bundle.tar.gz")
GH_REPO = os.environ.get("GITHUB_REPO", "dadamirzayev-source/nano-calc")
DOMAIN = os.environ.get("NANO_DOMAIN", "").strip()
PHOTOS = os.path.join(FILES, "photos")
PH_RE = re.compile(r"^p[A-Za-z0-9]{8,40}$")
APP_HTML = os.path.join(os.path.dirname(os.path.abspath(__file__)), "miniapp.html")
UNITS_UZ = {"шт": "dona", "м": "m", "компл": "komplekt", "упак": "qadoq"}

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
        CREATE TABLE IF NOT EXISTS devices(th TEXT PRIMARY KEY, name TEXT, created INTEGER, last INTEGER, revoked INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS pairs(code TEXT PRIMARY KEY, name TEXT, created INTEGER, status TEXT, token TEXT);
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
    e = hb_ext() if HB_PASSWORD else None
    return {"now": now, "docs": docs, "bot": BOT_NAME[0], "ext": [e] if e else []}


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
        total = sub - min(sub, sub * f(o.get("dsc")) / 100 + f(o.get("dscS")))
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
    ext = hb_ext() if HB_PASSWORD else None
    if ext and ext.get("total") is not None:
        if ext["total"] > 0:
            cred += ext["total"]   # клиент в долгу в My-Hissobot → «Я должен»
        else:
            deb += -ext["total"]   # предоплата → «Мне должны»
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
    ext = hb_ext() if HB_PASSWORD else None
    if ext:
        if ext.get("total") is not None:
            side = "я должен" if ext["total"] > 0 else "мне должны"
            lines.append(f"   {e(ext['label'])} (My-Hissobot): {money(abs(ext['total']))} — {side}" + (f" ⚠️ {e(ext['err'])}" if ext.get("err") else ""))
        elif ext.get("err"):
            lines.append(f"   {e(ext['label'])}: ⚠️ {e(ext['err'])}")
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
    # склад: закончились / заканчиваются
    hist = set()
    for v in D["move"].values():
        hist.add(v.get("item"))
    for r in D["rev"].values():
        for l in r.get("lines") or []:
            hist.add(l.get("item"))
    for o in D["order"].values():
        for l in o.get("lines") or []:
            hist.add(l.get("item"))
    min_def = f(D["set"].get("main", {}).get("minDef", 2)) if D["set"].get("main", {}).get("minDef") is not None else 2.0
    out_l, low_l = [], []
    for iid, it in D["item"].items():
        if iid not in hist:
            continue
        q = r2(B["sm"].get(iid, 0))
        unit = it.get("unit") or "шт"
        mn = f(it["min"]) if it.get("min") not in (None, "") else (min_def if unit == "шт" else 0)
        qs = int(q) if q == int(q) else q
        if q <= 0:
            out_l.append(f"• {e(it.get('n') or '')}" + (f" ({qs} {e(unit)})" if q < 0 else ""))
        elif mn > 0 and q <= mn:
            low_l.append(f"• {e(it.get('n') or '')} — осталось {qs} {e(unit)}")
    lines.append("")
    if out_l or low_l:
        lines.append("📦 <b>Склад:</b>")
        if out_l:
            lines.append(f"Закончились ({len(out_l)}):")
            lines += out_l[:25]
        if low_l:
            lines.append(f"Заканчиваются ({len(low_l)}):")
            lines += low_l[:25]
    else:
        lines.append("📦 Склад: всего хватает.")
    lines.append("")
    if W:
        lines.append("⚠️ <b>Внимание:</b>")
        lines += ["• " + e(w) for w in W]
    else:
        lines.append("✅ Замечаний нет.")
    return "\n".join(lines)


# ---------------------------------------------------------------- My-Hissobot: долг клиента
HB = {"ext": None, "login": None}


def hb_req(method, path, token=None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(HB_URL + path, data=data, method=method,
                                 headers={"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as ex:
        try:
            return ex.code, json.loads(ex.read() or b"null")
        except ValueError:
            return ex.code, None


def hb_norm(s):
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def hb_fetch():
    """Берёт итог клиента в $ (плюс — клиент должен, минус — предоплата). Возвращает dict для приложения."""
    with conn() as c:
        token = kv_get(c, "hb_token", "")
    if not token:
        return hb_login()
    st, L = hb_req("GET", "/api/clients", token)
    if st == 401:
        with conn() as c:
            kv_set(c, "hb_token", "")
        return hb_login()
    if st != 200 or not isinstance(L, list):
        raise RuntimeError(f"My-Hissobot ответил {st}")
    cl = next((x for x in L if hb_norm(x.get("name")) == hb_norm(HB_CLIENT)), None)
    if not cl:
        return {"label": HB_LABEL, "err": f"Клиент «{HB_CLIENT}» не найден в My-Hissobot"}
    st, card = hb_req("GET", f"/api/clients/{cl['id']}", token)
    bal = cl.get("balance") or {}
    usd, uzs = f(bal.get("USD")), f(bal.get("UZS"))
    total = f(card.get("total_usd")) if st == 200 and card and card.get("total_usd") is not None else None
    rate = f((card or {}).get("rate", {}).get("usd_uzs")) if st == 200 and card and card.get("rate") else 0
    if total is None:
        total = usd + (uzs / rate if rate else 0)
    return {"label": HB_LABEL, "client": cl.get("name"), "total": r2(total), "usd": r2(usd), "uzs": r2(uzs),
            "rate": rate, "ts": int(time.time() * 1000)}


def hb_login():
    if not HB_PASSWORD:
        return {"label": HB_LABEL, "err": "Не задан пароль My-Hissobot (HISSOBOT_PASSWORD)"}
    lg = HB["login"]
    if lg and time.time() - lg["t"] < 600:
        st, r = hb_req("GET", f"/api/auth/login/{lg['id']}")
        if st == 200 and r and r.get("status") == "approved" and r.get("token"):
            with conn() as c:
                kv_set(c, "hb_token", r["token"])
            HB["login"] = None
            for a in ADMINS:
                send(a, "🔗 Nano-calc подключён к My-Hissobot.")
            return hb_fetch()
        if st == 200 and r and r.get("status") in ("pending",):
            return {"label": HB_LABEL, "err": "Ждём «Разрешить» в боте My-Hissobot"}
        HB["login"] = None
        return {"label": HB_LABEL, "err": "Вход в My-Hissobot отклонён или устарел"}
    st, r = hb_req("POST", "/api/auth/login", body={"password": HB_PASSWORD, "device": "Nano-calc сервер"})
    if st != 200 or not r or not r.get("request_id"):
        return {"label": HB_LABEL, "err": (r or {}).get("detail") or (r or {}).get("error") or f"Вход в My-Hissobot: ошибка {st}"}
    HB["login"] = {"id": r["request_id"], "t": time.time()}
    if r.get("status") == "approved":
        return hb_login()
    for a in ADMINS:
        send(a, "🔐 Nano-calc просит вход в My-Hissobot, чтобы показывать долг «" + html.escape(HB_CLIENT) +
             "». Нажмите «✅ Разрешить» в боте My-Hissobot.")
    return {"label": HB_LABEL, "err": "Ждём «Разрешить» в боте My-Hissobot"}


def hb_loop():
    while True:
        try:
            e = hb_fetch()
        except Exception as ex:  # noqa
            old = HB["ext"] or {}
            e = {**{k: v for k, v in old.items() if k != "err"}, "label": HB_LABEL, "err": "Нет связи с My-Hissobot"}
            log("hissobot error", ex)
        if e.get("err") and HB["ext"] and HB["ext"].get("total") is not None:
            e = {**HB["ext"], "err": e["err"]}
        HB["ext"] = e
        with conn() as c:
            kv_set(c, "hb_ext", json.dumps(e, ensure_ascii=False))
        time.sleep(30 if HB["login"] else 600)


def hb_ext():
    if HB["ext"] is None:
        with conn() as c:
            v = kv_get(c, "hb_ext", "")
        HB["ext"] = json.loads(v) if v else None
    return HB["ext"]


# ---------------------------------------------------------------- новые версии программы с GitHub
def release_loop():
    """Раз в 30 минут берёт последнюю версию APK из GitHub Releases и кладёт на сервер,
    чтобы её видели все телефоны (и старые версии программы)."""
    while True:
        try:
            req = urllib.request.Request(f"https://api.github.com/repos/{GH_REPO}/releases/latest",
                                         headers={"Accept": "application/vnd.github+json", "User-Agent": "nano-calc"})
            with urllib.request.urlopen(req, timeout=30) as r:
                d = json.loads(r.read())
            m = re.search(r"(\d+)$", str(d.get("tag_name") or ""))
            asset = next((a for a in d.get("assets") or [] if str(a.get("name", "")).lower().endswith(".apk")), None)
            if m and asset:
                code = 100 + int(m.group(1))
                cur = (app_meta() or {}).get("code", 0)
                if code > cur:
                    url = str(asset.get("browser_download_url") or "")
                    if url.startswith(f"https://github.com/{GH_REPO}/"):
                        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "nano-calc"}), timeout=120) as r:
                            data = r.read()
                        if data.startswith(b"PK") and len(data) < 80_000_000:
                            os.makedirs(FILES, exist_ok=True)
                            with open(APK + ".tmp", "wb") as fh:
                                fh.write(data)
                            os.replace(APK + ".tmp", APK)
                            name = re.sub(r"[^0-9A-Za-z._-]", "", str(d.get("tag_name") or "")).lstrip("v")[:20]
                            with open(APK_META, "w") as fh:
                                json.dump({"code": code, "name": name, "ts": int(time.time() * 1000)}, fh)
                            log("new app version from GitHub:", name)
        except Exception as ex:  # noqa
            log("release check:", ex)
        time.sleep(1800)


# ---------------------------------------------------------------- доступ устройств
def th(token):
    return hashlib.sha256(token.encode()).hexdigest()


def auth(key):
    """'ok' — мастер-ключ или разрешённое устройство; 'revoked' — устройство отключено; None — нет доступа."""
    if not key:
        return None
    if KEY and hmac.compare_digest(key, KEY):
        return "ok"
    with conn() as c:
        r = c.execute("SELECT revoked FROM devices WHERE th=?", (th(key),)).fetchone()
        if not r:
            return None
        if r["revoked"]:
            return "revoked"
        c.execute("UPDATE devices SET last=? WHERE th=?", (int(time.time() * 1000), th(key)))
    return "ok"


PAIR_TTL = 10 * 60 * 1000


def pair_start(name):
    name = re.sub(r"[\x00-\x1f<>]", "", str(name or "Телефон"))[:60] or "Телефон"
    now = int(time.time() * 1000)
    if not BOT_TOKEN or not ADMINS:
        return {"error": "bot"}
    with LOCK, conn() as c:
        c.execute("DELETE FROM pairs WHERE created<?", (now - PAIR_TTL,))
        if c.execute("SELECT count(*) n FROM pairs WHERE status='wait'").fetchone()["n"] >= 5:
            return {"error": "busy"}
        code = "".join(__import__("secrets").choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))
        c.execute("INSERT INTO pairs VALUES(?,?,?,?,?)", (code, name, now, "wait", None))
    kb = {"inline_keyboard": [[{"text": "✅ Разрешить", "callback_data": f"pa:{code}"},
                               {"text": "❌ Отклонить", "callback_data": f"pd:{code}"}]]}
    for a in ADMINS:
        send(a, f"📱 Новое устройство просит доступ к Nano-calc:\n<b>{html.escape(name)}</b>\nКод: <code>{code}</code>\n\n"
                f"Разрешайте, только если это ваш телефон или телефон вашего сотрудника и код совпадает с кодом на экране.",
             reply_markup=kb)
    return {"code": code}


def pair_status(code):
    now = int(time.time() * 1000)
    with LOCK, conn() as c:
        r = c.execute("SELECT * FROM pairs WHERE code=?", (str(code)[:16],)).fetchone()
        if not r or r["created"] < now - PAIR_TTL:
            return {"status": "expired"}
        if r["status"] == "ok" and r["token"]:
            c.execute("UPDATE pairs SET token=NULL, status='done' WHERE code=?", (r["code"],))
            return {"status": "ok", "token": r["token"]}
        return {"status": {"wait": "wait", "deny": "denied"}.get(r["status"], "expired")}


def pair_decide(code, ok, chat):
    now = int(time.time() * 1000)
    with LOCK, conn() as c:
        r = c.execute("SELECT * FROM pairs WHERE code=?", (code,)).fetchone()
        if not r or r["status"] != "wait" or r["created"] < now - PAIR_TTL:
            return send(chat, "Запрос уже обработан или устарел.")
        if ok:
            token = __import__("secrets").token_urlsafe(32)
            c.execute("INSERT INTO devices VALUES(?,?,?,?,0)", (th(token), r["name"], now, now))
            c.execute("UPDATE pairs SET status='ok', token=? WHERE code=?", (token, code))
        else:
            c.execute("UPDATE pairs SET status='deny' WHERE code=?", (code,))
    send(chat, f"{'✅ Доступ разрешён' if ok else '❌ Доступ отклонён'}: {html.escape(r['name'])}")


def devices_msg(chat):
    with conn() as c:
        L = c.execute("SELECT th,name,created,last FROM devices WHERE revoked=0 ORDER BY created").fetchall()
    if not L:
        return send(chat, "Подключённых устройств нет (кроме входа по мастер-ключу).")
    for r in L:
        last = datetime.fromtimestamp(r["last"] / 1000, TZ).strftime("%d.%m %H:%M")
        send(chat, f"📱 <b>{html.escape(r['name'] or '')}</b>\nПоследняя связь: {last}",
             reply_markup={"inline_keyboard": [[{"text": "🚫 Отключить", "callback_data": f"dr:{r['th'][:24]}"}]]})


def device_revoke(prefix, chat):
    with LOCK, conn() as c:
        r = c.execute("SELECT th,name FROM devices WHERE th LIKE ? AND revoked=0", (prefix + "%",)).fetchone()
        if r:
            c.execute("UPDATE devices SET revoked=1 WHERE th=?", (r["th"],))
    send(chat, f"🚫 Устройство отключено: {html.escape(r['name'])}. Данные на нём сотрутся при следующей связи." if r else "Устройство не найдено.")


# ---------------------------------------------------------------- мини-приложение для бригады
def tg_user(init_data):
    """Проверка подписи initData из Telegram Mini App. Возвращает id пользователя Telegram или None."""
    if not BOT_TOKEN or not init_data or len(init_data) > 8000:
        return None
    try:
        d = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    h = d.pop("hash", "")
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    if not h or not hmac.compare_digest(hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest(), h):
        return None
    try:
        if time.time() - int(d.get("auth_date", "0")) > 7 * 86400:
            return None
        return int(json.loads(d.get("user", "{}")).get("id"))
    except (ValueError, TypeError, AttributeError):
        return None


def app_orders(uid):
    with conn() as c:
        inst = inst_by_chat(c, uid)
        if not inst:
            return {"error": "not_linked"}
        out = []
        now = time.time() * 1000
        for r in c.execute("SELECT id,data FROM docs WHERE kind='order' AND del=0"):
            o = json.loads(r["data"])
            if o.get("inst") != inst["id"]:
                continue
            st = o.get("status")
            if st == "work" or (st == "done" and now - f(o.get("doneAt")) < 3 * 86400000):
                out.append({"id": r["id"], "no": o.get("no") or "", "obj": o.get("obj") or "", "addr": o.get("addr") or "",
                            "cli": o.get("cli") or "", "tel": o.get("tel") or "", "note": o.get("note") or "",
                            "status": st, "doneAt": o.get("doneAt") or 0, "ts": o.get("ts") or 0,
                            "lines": [{"n": l.get("n") or "", "q": f(l.get("q")),
                                       "u": UNITS_UZ.get(l.get("unit") or "шт", l.get("unit") or "")}
                                      for l in o.get("lines") or [] if f(l.get("q")) > 0]})
    out.sort(key=lambda x: (x["status"] != "work", -f(x["ts"])))
    return {"name": inst.get("n") or "", "orders": out}


def own_order(uid, oid):
    with conn() as c:
        inst = inst_by_chat(c, uid)
        o = get_doc(c, "order", str(oid)) if inst and ID_RE.match(str(oid)) else None
    if not o or o.get("inst") != inst["id"] or o.get("status") != "work":
        return None, None
    return inst, o


def send_photos(chat, paths, caption):
    if not paths:
        return send(chat, caption)
    b = uuid.uuid4().hex
    media, parts = [], []
    for i, pth in enumerate(paths[:10]):
        item = {"type": "photo", "media": f"attach://f{i}"}
        if i == 0:
            item.update(caption=caption[:1000], parse_mode="HTML")
        media.append(item)
        with open(pth, "rb") as fh:
            data = fh.read()
        parts.append(f"--{b}\r\nContent-Disposition: form-data; name=\"f{i}\"; filename=\"f{i}.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n".encode() + data + b"\r\n")
    head = [f"--{b}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat}\r\n".encode(),
            f"--{b}\r\nContent-Disposition: form-data; name=\"media\"\r\n\r\n{json.dumps(media)}\r\n".encode()]
    req = urllib.request.Request(f"{TG_API}/bot{BOT_TOKEN}/sendMediaGroup", data=b"".join(head + parts) + f"--{b}--\r\n".encode(),
                                 headers={"Content-Type": f"multipart/form-data; boundary={b}"})
    try:
        urllib.request.urlopen(req, timeout=120).read()
    except (urllib.error.URLError, OSError) as ex:
        log("sendMediaGroup error", ex)
        send(chat, caption)


def app_done(uid, oid, note, photos):
    with LOCK:
        inst, o = own_order(uid, oid)
        if not o:
            return {"error": "not_active"}
        ph = [p for p in (photos or [])[:12] if isinstance(p, str) and PH_RE.match(p)
              and os.path.exists(os.path.join(PHOTOS, o["id"], p + ".jpg"))]
        note = str(note or "").strip()[:1000]
        o.update(status="done", doneAt=int(time.time() * 1000), doneNote=note, doneBy=inst.get("n") or "o'rnatuvchi", photos=ph)
        with conn() as c:
            server_put(c, "order", o)
            c.execute("DELETE FROM sent WHERE order_id=?", (o["id"],))
    cap = (f"✅ <b>{html.escape(inst.get('n') or '')}</b> завершил установку: {html.escape(o.get('obj') or o.get('no') or '')}"
           + (f"\n💬 {html.escape(note)}" if note else "") + (f"\n📷 Фото: {len(ph)}" if ph else ""))
    paths = [os.path.join(PHOTOS, o["id"], p + ".jpg") for p in ph]
    for a in ADMINS:
        threading.Thread(target=send_photos, args=(a, paths, cap), daemon=True).start()
    return {"ok": True}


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


def app_meta():
    try:
        with open(APK_META) as fh:
            m = json.load(fh)
        m["size"] = os.path.getsize(APK)
        return m
    except (OSError, ValueError):
        return None


def send_apk(chat):
    m = app_meta()
    if not m or not BOT_TOKEN:
        return send(chat, "Файл программы на сервере пока не загружен.")
    with open(APK, "rb") as fh:
        data = fh.read()
    b = uuid.uuid4().hex
    parts = []
    for k, v in (("chat_id", str(chat)), ("caption", f"Nano-calc {m.get('name', '')}. Откройте файл на телефоне и нажмите «Установить» / «Обновить».")):
        parts.append(f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
    parts.append(f"--{b}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"Nano-calc-{m.get('name', '')}.apk\"\r\n"
                 f"Content-Type: application/vnd.android.package-archive\r\n\r\n".encode() + data + b"\r\n")
    parts.append(f"--{b}--\r\n".encode())
    req = urllib.request.Request(f"{TG_API}/bot{BOT_TOKEN}/sendDocument", data=b"".join(parts),
                                 headers={"Content-Type": f"multipart/form-data; boundary={b}"})
    try:
        urllib.request.urlopen(req, timeout=120).read()
    except (urllib.error.URLError, OSError) as ex:
        log("sendDocument error", ex)
        send(chat, "Не удалось отправить файл.")


def send(chat, text, **kw):
    return tg("sendMessage", chat_id=chat, text=text, parse_mode="HTML", disable_web_page_preview=True, **kw)


def phone9(s):
    d = re.sub(r"\D", "", str(s or ""))
    return d[-9:] if len(d) >= 9 else ""


def order_text(o, title):
    e = html.escape
    L = [f"{title} <b>{e(o.get('no') or '')}</b>"]
    if o.get("obj"):
        L.append(f"📍 Obyekt: {e(o['obj'])}")
    who = " · ".join(x for x in (o.get("cli"), o.get("tel")) if x)
    if who:
        L.append(f"👤 Mijoz: {e(who)}")
    if o.get("addr"):
        L.append(f"🏠 Manzil: {e(o['addr'])}")
    L.append("")
    L.append("📦 <b>Ombordan olish:</b>")
    items = [l for l in o.get("lines") or [] if f(l.get("q")) > 0]
    for l in items:
        q = f(l.get("q"))
        L.append(f"• {e(l.get('n') or '')} — {int(q) if q == int(q) else q} {e(UNITS_UZ.get(l.get('unit') or 'шт', l.get('unit') or ''))}")
    if not items:
        L.append("• —")
    if o.get("note"):
        L += ["", f"📝 {e(o['note'])}"]
    return "\n".join(L)


def done_kb(oid):
    if DOMAIN:
        return {"inline_keyboard": [[{"text": "📋 Buyurtmani ochish", "web_app": {"url": f"https://{DOMAIN}/app?o={oid}"}}]]}
    return {"inline_keyboard": [[{"text": "✅ O'rnatish tugadi", "callback_data": f"done:{oid}"}]]}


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
            send(s["chat"], f"↩️ <b>{html.escape(o.get('no') or '')}</b> buyurtmasi sizdan olindi.")
        title = "✏️ Buyurtma o'zgardi" if s and s["inst"] == o.get("inst") else "🆕 Yangi buyurtma"
        send(chat, order_text(o, title), reply_markup=done_kb(oid))
        with LOCK, conn() as c:
            c.execute("INSERT OR REPLACE INTO sent VALUES(?,?,?,?)", (oid, o.get("inst"), chat, h))
        return
    if s:
        if s["chat"] and (not o or o.get("status") in ("cancel", "calc") or o.get("inst") != s["inst"]):
            what = "bekor qilindi" if (not o or o.get("status") == "cancel") else "sizdan olindi"
            send(s["chat"], f"❌ <b>{html.escape((o or {}).get('no') or '')}</b> buyurtmasi {what}.")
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
        send(chat, "Hozircha faol buyurtmalar yo'q.")
    for o in L:
        send(chat, order_text(o, "🔧 Buyurtma"), reply_markup=done_kb(o["id"]))


def handle(u):
    if "callback_query" in u:
        q = u["callback_query"]
        chat = q["message"]["chat"]["id"]
        data = q.get("data") or ""
        tg("answerCallbackQuery", callback_query_id=q["id"])
        if q.get("from", {}).get("id") in ADMINS and data[:3] in ("pa:", "pd:", "dr:"):
            if data[:3] == "dr:":
                return device_revoke(data[3:], chat)
            return pair_decide(data[3:], data[:3] == "pa:", chat)
        if data.startswith("done:"):
            oid = data[5:]
            with LOCK, conn() as c:
                inst = inst_by_chat(c, chat)
                o = get_doc(c, "order", oid)
                ok = inst and o and o.get("inst") == inst["id"] and o.get("status") == "work"
                if ok:
                    c.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (chat, oid))
            if ok:
                send(chat, f"<b>{html.escape(o.get('no') or '')}</b>: o'rnatish haqida qisqa izoh yozing "
                           f"(nima qilindi, kamchiliklar). Qo'shimcha yo'q bo'lsa «-» yuboring.")
            else:
                send(chat, "Bu buyurtma faol emas yoki sizga biriktirilmagan.")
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
        elif text.startswith("/apk"):
            send_apk(chat)
        elif text.startswith("/devices"):
            devices_msg(chat)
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
            send(chat, f"Tayyor, {name}! Siz Nano-calc'ga ulandingiz.\nBuyurtmalaringiz shu yerga keladi: ombordan nima olish va qayerga borish.\nPastdagi «Buyurtmalar» tugmasini bosing.",
                 reply_markup={"remove_keyboard": True})
            if old and old != chat:
                send(old, "Nano-calc hisobingiz boshqa Telegram'ga ulandi. Bu yerga buyurtmalar endi kelmaydi.")
            for a in ADMINS:
                send(a, f"🔗 Установщик <b>{name}</b> подключился к боту по ссылке.")
            send_orders(chat, found["id"])
        else:
            send(chat, "Havola eskirgan. Egasidan yangi havola so'rang.")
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
            send(chat, f"Tayyor, {html.escape(found.get('n') or '')}! Siz Nano-calc'ga ulandingiz.\n"
                       f"Buyurtmalaringiz shu yerga keladi. Pastdagi «Buyurtmalar» tugmasini bosing.", reply_markup={"remove_keyboard": True})
            for a in ADMINS:
                send(a, f"🔗 Установщик <b>{html.escape(found.get('n') or '')}</b> подключился к боту.")
            send_orders(chat, found["id"])
        else:
            send(chat, "Raqamingiz brigadada topilmadi. Egasidan sizni Nano-calc'ga shu raqam bilan qo'shishini so'rang, keyin raqamni qayta yuboring.")
        return
    with LOCK, conn() as c:
        inst = inst_by_chat(c, chat)
        st = c.execute("SELECT order_id FROM state WHERE chat=?", (chat,)).fetchone()
    if not inst:
        send(chat, "Assalomu alaykum! Buyurtmalarni olish uchun egasi yuborgan havolani oching yoki pastdagi tugma bilan raqamingizni yuboring.",
             reply_markup={"keyboard": [[{"text": "📱 Raqamimni yuborish", "request_contact": True}]],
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
            send(chat, f"✅ Rahmat! <b>{html.escape(o.get('no') or '')}</b> buyurtmasi bajarildi deb belgilandi.")
            for a in ADMINS:
                send(a, f"✅ <b>{html.escape(inst.get('n') or '')}</b> завершил установку: "
                        f"{html.escape(o.get('obj') or o.get('no') or '')}" + (f"\n💬 {html.escape(note)}" if note else ""))
        else:
            send(chat, "Buyurtma faol emas.")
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
    if DOMAIN:
        tg("setChatMenuButton", menu_button={"type": "web_app", "text": "Buyurtmalar", "web_app": {"url": f"https://{DOMAIN}/app"}})
    tg("setMyCommands", commands=[{"command": "zakazy", "description": "Mening buyurtmalarim"},
                                  {"command": "svodka", "description": "Сводка (для владельца)"},
                                  {"command": "apk", "description": "Файл программы (для владельца)"},
                                  {"command": "devices", "description": "Телефоны с доступом (для владельца)"}])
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

    def _key_ok(self):
        return auth(self.headers.get("X-Key", "")) == "ok"

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/api/ping", "/"):
            return self._send(200, {"ok": True, "app": "nano-calc", "v": 3})
        if path in ("/app", "/app/"):
            try:
                with open(APP_HTML, "rb") as fh:
                    data = fh.read()
            except OSError:
                return self._send(404, {"error": "no app"})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if path.startswith("/api/photo/"):
            if not self._key_ok():
                return self._send(401, {"error": "bad key"})
            parts = path.split("/")
            if len(parts) != 5 or not ID_RE.match(parts[3]) or not PH_RE.match(parts[4]):
                return self._send(404, {"error": "no photo"})
            fp = os.path.join(PHOTOS, parts[3], parts[4] + ".jpg")
            if not os.path.exists(fp):
                return self._send(404, {"error": "no photo"})
            with open(fp, "rb") as fh:
                data = fh.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=31536000")
            self._cors()
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/api/app":
            if not self._key_ok():
                return self._send(401, {"error": "bad key"})
            return self._send(200, app_meta() or {})
        if path == "/api/app.apk":
            if not self._key_ok():
                return self._send(401, {"error": "bad key"})
            m = app_meta()
            if not m:
                return self._send(404, {"error": "no apk"})
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.android.package-archive")
            self.send_header("Content-Length", str(m["size"]))
            self.send_header("Content-Disposition", f'attachment; filename="Nano-calc-{m.get("name", "")}.apk"')
            self.end_headers()
            with open(APK, "rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return
        self._send(404, {"error": "not found"})

    def do_PUT(self):
        """Загрузка файлов новой версии из GitHub Actions (ключ DEPLOY_KEY).
        Сохраняются как файлы; код сервера сам не запускается — его ставит владелец командой update.sh."""
        path = self.path.split("?")[0]
        if not DEPLOY_KEY or not hmac.compare_digest(self.headers.get("X-Deploy", ""), DEPLOY_KEY):
            return self._send(401, {"error": "bad deploy key"})
        size = int(self.headers.get("Content-Length") or 0)
        if size <= 0 or size > 80_000_000:
            return self._send(413, {"error": "bad size"})
        body = self.rfile.read(size)
        os.makedirs(FILES, exist_ok=True)
        if path == "/api/deploy/apk":
            try:
                code = int(self.headers.get("X-App-Code", "0"))
            except ValueError:
                code = 0
            name = re.sub(r"[^0-9A-Za-z._-]", "", self.headers.get("X-App-Name", ""))[:20]
            if not body.startswith(b"PK") or code <= 0:
                return self._send(400, {"error": "not an apk"})
            with open(APK + ".tmp", "wb") as fh:
                fh.write(body)
            os.replace(APK + ".tmp", APK)
            with open(APK_META, "w") as fh:
                json.dump({"code": code, "name": name, "ts": int(time.time() * 1000)}, fh)
            log("apk uploaded", name)
            return self._send(200, {"ok": True})
        if path == "/api/deploy/bundle":
            if not body.startswith(b"\x1f\x8b"):
                return self._send(400, {"error": "not gzip"})
            with open(BUNDLE + ".tmp", "wb") as fh:
                fh.write(body)
            os.replace(BUNDLE + ".tmp", BUNDLE)
            log("server bundle uploaded (install with update.sh)")
            return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/api/tg/photo":
            uid = tg_user(self.headers.get("X-Init", ""))
            size = int(self.headers.get("Content-Length") or 0)
            if not uid:
                return self._send(401, {"error": "auth"})
            if size <= 0 or size > 700_000:
                return self._send(413, {"error": "size"})
            data = self.rfile.read(size)
            inst, o = own_order(uid, self.headers.get("X-Order", ""))
            if not o:
                return self._send(400, {"error": "not_active"})
            if not data.startswith(b"\xff\xd8"):
                return self._send(400, {"error": "not jpeg"})
            d = os.path.join(PHOTOS, o["id"])
            os.makedirs(d, exist_ok=True)
            if len(os.listdir(d)) >= 30:
                return self._send(400, {"error": "too many"})
            pid = "p" + uuid.uuid4().hex[:16]
            with open(os.path.join(d, pid + ".jpg"), "wb") as fh:
                fh.write(data)
            return self._send(200, {"id": pid})
        if path in ("/api/tg/orders", "/api/tg/done"):
            try:
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(size, 100_000)) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except (ValueError, json.JSONDecodeError):
                return self._send(400, {"error": "bad request"})
            uid = tg_user(str(body.get("init") or ""))
            if not uid:
                return self._send(401, {"error": "auth"})
            if path == "/api/tg/orders":
                return self._send(200, app_orders(uid))
            return self._send(200, app_done(uid, body.get("order"), body.get("note"), body.get("photos")))
        if path not in ("/api/sync", "/api/pair/start", "/api/pair/status"):
            return self._send(404, {"error": "not found"})
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if size > 20_000_000:
                return self._send(413, {"error": "too large"})
            body = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
            if path == "/api/pair/start":
                return self._send(200, pair_start(body.get("name")))
            if path == "/api/pair/status":
                return self._send(200, pair_status(body.get("code") or ""))
            a = auth(self.headers.get("X-Key", ""))
            if a != "ok":
                return self._send(401, {"error": a or "bad key"})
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
    threading.Thread(target=release_loop, daemon=True).start()
    if HB_PASSWORD:
        threading.Thread(target=hb_loop, daemon=True).start()
    if BOT_TOKEN:
        threading.Thread(target=bot_loop, daemon=True).start()
        if ADMINS:
            threading.Thread(target=summary_loop, daemon=True).start()
    else:
        log("BOT_TOKEN не задан — Telegram-бот выключен")
    log(f"Nano-calc server on {HOST}:{PORT}")
    ThreadingHTTPServer((HOST, PORT), H).serve_forever()

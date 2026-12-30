#!/usr/bin/env python3
"""Збирач графіків Маячка: раз на ~15 хв качає графік відключень з кількох джерел і дописує КОЖНУ нову версію.

Працює на GitHub Actions у публічному репозиторії, тож ПК користувача вмикати не треба.
Ритм у програмі читає з сайту лише маленький підсумок (docs/data/schedules/<оператор>__<черга>.json):
скільки разів змінювався графік, наскільки перший варіант збігся з останнім, наскільки розходились джерела.

Файли (усе в --out, зазвичай docs/data):
  schedules/<op>__<група>.json  — підсумок для програми: days (30 діб) і stats
  versions/<op>__<група>.json   — сирі версії за останні 3 доби (додаються лише коли щось змінилось)
  schedules/_status.json        — «збирач живий»: час останньої перевірки й які джерела відповіли (ok), а для тих, що ні, – чому (why)

Лише стандартна бібліотека + requests. Нічого не вигадуємо: джерело не відповіло — версія не пишеться.
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Kyiv")
MIRROR = "https://raw.githubusercontent.com/mrkaktuz/outages-data/data/"
OPER_BASE = "https://off.energy.mk.ua"
KEEP_VERSION_DAYS = 3      # стільки діб тримаємо сирі версії
PARTIAL_GRACE_MIN = 30     # збирач, що почав не пізніше ніж за стільки хвилин після півночі, вважаємо таким, що бачив добу повністю
KEEP_SUMMARY_DAYS = 30     # стільки діб тримаємо підсумки
LATE_PUBLISH_HOUR = 22     # порожній «завтра» після цієї години вважаємо опублікованим порожнім
HEARTBEAT_MIN = 60         # «живий» пишемо не частіше, щоб не засмічувати історію комітів
GPV_REPOS = [("yaroslav2901/OE_OUTAGE_DATA", "data"), ("Baskerville42/outage-data-ua", "data")]
SVB_BASE = "https://raw.githubusercontent.com/Svitlobot-official/timetables/main/"     # Світлобот, CC BY 4.0
SVB_REGIONS = ("vinnytsia", "kirovohrad", "chernivtsi", "volyn", "sumy",                      # тут Світлобот – єдине джерело програми
               "cherkasy", "chernihiv", "dnipro_cek", "dnipro_dtek", "ivano_frankivsk", "kharkiv", "khmelnytskyi",   # решта – запасні:
               "kyiv", "kyiv_oblast", "lviv", "mykolaiv", "odesa", "poltava", "rivne", "ternopil",                   # історія пишеться
               "zakarpattia", "zaporizhzhia", "zhytomyr")                                                            # окремо (svb-*)
GPV_STALE_H = 36           # файл джерела (ГПВ, Світлобот, дзеркало), не оновлений довше, не пишемо: це збій джерела, а не графік
SLOT_KIND = {"no": ("off", 0, 60), "first": ("off", 0, 30), "second": ("off", 30, 60),
             "maybe": ("maybe", 0, 60), "mfirst": ("maybe", 0, 30), "msecond": ("maybe", 30, 60)}
_NAME = re.compile(r"\d+\.\d+")


# ───────────────────────── розбір джерел (без мережі) ─────────────────────────
FLICKER_S = 30 * 60


def merge(spans):
    out = []
    for s, e in sorted(spans):
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def parse_mirror(data, now=None):
    """Файл дзеркала → ({група: {"off": [(a,b)], "maybe": [...]}}, updatedAt). Несправне дзеркало → None.
    Застаріле (не оновлювалось понад GPV_STALE_H і нема жодного проміжку від сьогодні) → теж None."""
    if not isinstance(data, dict) or (data.get("status") or {}).get("ok", True) is False:
        return None
    groups, confirmed = {}, set()
    for name, sched in (data.get("schedules") or {}).items():
        off, maybe = [], []
        for i in (sched or {}).get("intervals", []):
            if i.get("origin") == "preset":                    # шаблон («preset») – тижнева заготовка, а не відповідь про цю добу: не беремо й у жовту зону
                continue
            pair = (dt.datetime.fromisoformat(i["start"]), dt.datetime.fromisoformat(i["end"]))
            (off if i.get("kind") == "off" else maybe).append(pair)
            confirmed.update(_dates(*pair))
        groups[name] = {"off": merge(off), "maybe": merge(maybe), "confirmed": confirmed}   # одна множина на всі черги файлу
    if now is not None and _stale(data.get("updatedAt"), now):
        start = dt.datetime.combine(now.date(), dt.time.min, tzinfo=TZ)
        if not any(e > start for g in groups.values() for k in ("off", "maybe") for _s, e in g[k]):
            return None
    return groups, data.get("updatedAt")


def _dates(start, end):
    """Київські доби, які зачіпає проміжок."""
    d, last = start.astimezone(TZ).date(), (end.astimezone(TZ) - dt.timedelta(seconds=1)).date()
    out = []
    while d <= last and len(out) < 14:
        out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


def _stale(updated, now):
    """Чи мітка оновлення старша за GPV_STALE_H. Мітки нема чи вона нечитна – не судимо."""
    try:
        u = dt.datetime.fromisoformat(str(updated).replace("Z", "+00:00"))
        if u.tzinfo is None:
            u = u.replace(tzinfo=TZ)
        return now - u > dt.timedelta(hours=GPV_STALE_H)
    except Exception:
        return False


def _gpv_base(ts):
    """Місцева північ доби за міткою (файли мають мітку або 00:00 UTC, або київську північ — див. програму)."""
    u = dt.datetime.fromtimestamp(int(ts), tz=dt.timezone.utc)
    d = u.date() + dt.timedelta(days=1) if u.hour >= 12 else u.date()
    return dt.datetime(d.year, d.month, d.day, tzinfo=TZ)


def parse_gpv_all(data, now):
    """Файл ГПВ: fact.data[<unix>]["GPV5.2"]["1".."24"] = yes/no/first/second/maybe/... → ({група: {"off","maybe"}}, updated).
    Файл, що застарів або не має сьогоднішньої доби, — None (не вигадуємо)."""
    fact = (data or {}).get("fact") or {}
    days = fact.get("data") or {}
    if not days or ((data.get("lastUpdateStatus") or {}).get("ok") is False):
        return None
    try:
        u = dt.datetime.strptime(str(fact.get("update")), "%d.%m.%Y %H:%M").replace(tzinfo=TZ)
        if now - u > dt.timedelta(hours=GPV_STALE_H):
            return None
    except Exception:
        pass
    if now.date() not in {_gpv_base(ts).date() for ts in days}:
        return None
    raw = {}
    for ts, groups in days.items():
        base = _gpv_base(ts)
        for gk, slots in (groups or {}).items():
            if not str(gk).startswith("GPV") or not slots:
                continue
            g = raw.setdefault(str(gk)[3:], {"off": [], "maybe": []})
            g.setdefault("confirmed", set()).add(base.date().isoformat())
            for hk, st in slots.items():
                spec = SLOT_KIND.get(str(st).lower())
                if spec:
                    g[spec[0]].append((base + dt.timedelta(hours=int(hk) - 1, minutes=spec[1]),
                                       base + dt.timedelta(hours=int(hk) - 1, minutes=spec[2])))
    return {g: {"off": merge(v["off"]), "maybe": merge(v["maybe"]), "confirmed": v["confirmed"]} for g, v in raw.items()}, data.get("lastUpdated")


# ── чому джерело не взяли ──
# Коди в _status.json → why: error – не скачався чи не читається; source_error – джерело саме повідомляє про збій;
# stale – давно не оновлювалось; no_today – свіже, але на сьогодні в ньому нічого нема («графіка нема»).
def why_mirror(data):
    """Причина для parse_mirror, що повернув None."""
    if not isinstance(data, dict):
        return "error"
    if (data.get("status") or {}).get("ok", True) is False:
        return "source_error"
    return "stale"


def why_gpv(data, now):
    """Причина для parse_gpv_all, що повернув None."""
    if not isinstance(data, dict) or not isinstance(data.get("fact"), dict):
        return "error"
    if (data.get("lastUpdateStatus") or {}).get("ok") is False:
        return "source_error"
    try:
        u = dt.datetime.strptime(str(data["fact"].get("update")), "%d.%m.%Y %H:%M").replace(tzinfo=TZ)
        if now - u > dt.timedelta(hours=GPV_STALE_H):
            return "stale"
    except Exception:
        if _stale(data.get("lastUpdated"), now):
            return "stale"
    return "no_today"


def why_svb(data, now):
    """Причина для parse_svb, що повернув None."""
    if not isinstance(data, dict) or not isinstance(data.get("days"), list):
        return "error"
    return "stale" if _stale(data.get("source_updated_at") or data.get("updated_at"), now) else "no_today"


def parse_svb(data, now):
    """Світлобот: days[] = {date, slots: 24 числа (0 світло є, 1 немає всю годину, 2 немає перші 30 хв, 3 немає другі 30 хв) або null}.
    → ({"off": [...], "maybe": []}, updated); застарілий файл чи без сьогоднішньої доби – None (не вигадуємо)."""
    off, pub = [], set()
    for d in (data or {}).get("days") or []:
        slots = d.get("slots")
        if not slots or len(slots) != 24:
            continue
        try:
            day = dt.date.fromisoformat(str(d["date"])[:10])
        except Exception:
            continue
        base = dt.datetime(day.year, day.month, day.day, tzinfo=TZ)
        pub.add(day)
        for h, st in enumerate(slots):
            a, b = {1: (0, 60), 2: (0, 30), 3: (30, 60)}.get(st, (None, None))
            if a is not None:
                off.append((base + dt.timedelta(hours=h, minutes=a), base + dt.timedelta(hours=h, minutes=b)))
    upd = data.get("source_updated_at") or data.get("updated_at") if isinstance(data, dict) else None
    try:
        u = dt.datetime.fromisoformat(str(upd))
        if u.tzinfo is None:
            u = u.replace(tzinfo=TZ)
        if now - u > dt.timedelta(hours=GPV_STALE_H):
            return None
    except Exception:
        pass
    if now.date() not in pub:
        return None
    return {"off": merge(off), "maybe": [], "confirmed": {d.isoformat() for d in pub}}, (data.get("updated_at") if isinstance(data, dict) else None)


def gpv_slug(repo, name):
    return "gpv-" + re.sub(r"[^0-9a-z]+", "-", (repo.split("/")[0] + "-" + name.rsplit(".", 1)[0]).lower()).strip("-")


def _secs(t):
    h, m, *s = (int(x) for x in str(t).split(":"))
    return h * 3600 + m * 60 + (s[0] if s else 0)


def _local_day(ts):
    """Місцева північ доби, якої стосується мітка `from` (вона в UTC: 22:00Z = місцева північ наступної доби)."""
    loc = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(TZ)
    d = loc.date() + dt.timedelta(days=1) if loc.hour >= 12 else loc.date()
    return dt.datetime(d.year, d.month, d.day, tzinfo=TZ)


def parse_operator(schedules, time_series, queues):
    """Сайт оператора → ({група: {"off","maybe","pale","known"}}, updated). Проміжки доби, активні графіки, черги.
    known – доби, для яких у відповіді є дані хоч якоїсь черги: лише про них можна казати «у вашої черги відключень нема»."""
    qname = {}
    for q in queues or []:
        m = _NAME.search(str(q.get("name", "")))
        if m and q.get("id") is not None:
            qname[q["id"]] = m.group(0)
    slots = {t["id"]: (_secs(t["start"]), _secs(t["end"])) for t in time_series or [] if t.get("id") is not None}
    raw = {g: {"off": [], "maybe": [], "pale": []} for g in set(qname.values())}
    updated, known = None, set()
    for sch in schedules or []:
        base = _local_day(sch.get("from"))
        for s in sch.get("series") or []:
            g = qname.get(s.get("outage_queue_id"))
            if g is None or s.get("time_series_id") not in slots:
                continue
            a_s, b_s = slots[s["time_series_id"]]
            if b_s <= a_s:
                b_s += 86400
            span = (base + dt.timedelta(seconds=a_s), base + dt.timedelta(seconds=b_s))
            kind = str(s.get("type", "")).upper()
            if kind:
                known.add(base.date().isoformat())
            if kind in ("OFF", "SURE_OFF"):
                raw[g]["off"].append(span)
            elif kind == "PROBABLY_OFF":
                raw[g]["maybe"].append(span)
            elif kind == "POSSIBLE_OUTAGE":                              # бліде «Відключення можливе» (бежева зона Миколаєва)
                raw[g]["pale"].append(span)
            u = s.get("updated_at") or s.get("created_at")
            if u and (updated is None or str(u) > updated):
                updated = str(u)
    return {g: {"off": merge(v["off"]), "maybe": merge(v["maybe"]), "pale": merge(v["pale"]), "known": known} for g, v in raw.items()}, updated


# ───────────────────────── доба в хвилинах ─────────────────────────
def clip(spans, day):
    """Проміжки → відрізки в хвилинах від місцевої півночі доби `day` (date): [[a, b], …]."""
    start = dt.datetime.combine(day, dt.time.min, tzinfo=TZ)
    end = start + dt.timedelta(days=1)
    out = []
    for s, e in spans or []:
        lo, hi = max(s.astimezone(TZ), start), min(e.astimezone(TZ), end)
        if hi > lo:
            out.append([int((lo - start).total_seconds() // 60), int((hi - start).total_seconds() // 60)])
    return sorted(out)


def minutes(segs):
    m = set()
    for a, b in segs or []:
        m.update(range(int(a), int(b)))
    return m


def overlap(first, last):
    """Частка збігу двох планів доби 0..1; обидва порожні — це «відключень не було», збіг повний."""
    a, b = minutes(first), minutes(last)
    union = a | b
    return 1.0 if not union else len(a & b) / len(union)


def known_days(days, vdata, src, spans, known, now):
    """Джерело, що саме каже, які доби віддало (known): непідтверджене «сьогодні» не вважаємо порожнім, а лишаємо,
    яким його бачили востаннє (або не пишемо зовсім). None – джерело такого не каже, усе як було."""
    today = now.date()
    iso = today.isoformat()
    end = dt.datetime.combine(today, dt.time.min, tzinfo=TZ) + dt.timedelta(days=1)
    if known is None or iso in known or days.get(iso) or any(e > end for _s, e in spans or []):
        return days, True
    days = {k: v for k, v in days.items() if k != iso}
    prev = next((v for v in reversed(vdata.get("versions", [])) if v["src"] == src), None)
    if prev and iso in prev["days"]:
        days[iso] = prev["days"][iso]
    return days, False


def day_view(off, now):
    """Що записуємо у версію: сьогодні завжди, завтра — лише якщо там є відключення (порожнє завтра ≠ «опубліковано»)."""
    today = now.date()
    out = {}
    for add in (0, 1):
        d = today + dt.timedelta(days=add)
        segs = clip(off, d)
        if add == 0 or segs:
            out[d.isoformat()] = segs
    return out


# ───────────────────────── версії ─────────────────────────
def changed(prev_days, cur_days, today):
    """Чи змінився графік. Порівнюємо лише доби від сьогодні й далі; відсутня доба = порожня (опівночі ключі зсуваються — це не зміна)."""
    t = today.isoformat()
    for d in set(prev_days) | set(cur_days):
        if d >= t and prev_days.get(d, []) != cur_days.get(d, []):
            return True
    return False


def add_version(vdata, src, days, updated, now):
    """Дописує версію джерела, якщо щось змінилось. Графік, що раптом став повністю порожнім, приймаємо лише з другого разу
    (це частіше збій джерела, ніж рішення оператора). Повертає True, якщо файл змінився."""
    vers = vdata.setdefault("versions", [])
    prev = next((v for v in reversed(vers) if v["src"] == src), None)
    susp = vdata.setdefault("suspect", {})
    if prev is None:
        vers.append({"t": now.isoformat(timespec="seconds"), "src": src, "updated": updated, "days": days})
        return True
    if not changed(prev["days"], days, now.date()):
        cleared = susp.pop(src, None) is not None
        if now.date().isoformat() not in prev["days"] and now.date().isoformat() in days:
            # нова доба без змін (тиха): теж записуємо, інакше вона зникала з історії, а стара версія через 3 доби стиралась
            vers.append({"t": now.isoformat(timespec="seconds"), "src": src, "updated": updated, "days": days})
            return True
        return cleared
    all_empty = not any(days.get(d) for d in days if d >= now.date().isoformat())
    prev_has = any(prev["days"].get(d) for d in prev["days"] if d >= now.date().isoformat())
    if all_empty and prev_has and src not in susp:
        susp[src] = now.isoformat(timespec="seconds")
        return True
    susp.pop(src, None)
    vers.append({"t": now.isoformat(timespec="seconds"), "src": src, "updated": updated, "days": days})
    return True


def prune_versions(vdata, now):
    cutoff = (now.date() - dt.timedelta(days=KEEP_VERSION_DAYS)).isoformat()
    before = len(vdata.get("versions", []))
    vdata["versions"] = [v for v in vdata.get("versions", []) if v["t"][:10] >= cutoff]
    return len(vdata["versions"]) != before


# ───────────────────────── підсумок доби ─────────────────────────
def _series(vers, src, iso):
    """Версії джерела, що стосуються доби iso: [(коли, відрізки)] — лише коли план доби змінювався.
    Версії, зроблені вже після цієї доби, не беремо: далі ключ доби зникає з версій, це не «зміна»."""
    out, last = [], None
    for v in vers:
        if v["src"] != src or v["t"][:10] > iso:
            continue
        if iso not in v["days"] and last is None:
            continue
        segs = v["days"].get(iso, [])
        if last is None or segs != last:
            out.append((dt.datetime.fromisoformat(v["t"]), segs))
            last = segs
    return out


def _no_flicker(ser):
    """Як у програмі (його «так» 22 Dec): план змінили й не пізніше ніж за 30 хв повернули як було – це мигтіння, а не дві зміни."""
    out = []
    for t, segs in ser:
        if len(out) >= 2 and out[-2][1] == segs and (t - out[-1][0]).total_seconds() <= FLICKER_S:
            out.pop()
            continue
        out.append((t, segs))
    return out


def _diverge(vers, iso):
    """Найбільша розбіжність двох джерел за добу, у хвилинах (різниця множин хвилин)."""
    best, latest = 0, {}
    lo = (dt.date.fromisoformat(iso) - dt.timedelta(days=1)).isoformat()
    for v in vers:
        if not (lo <= v["t"][:10] <= iso):
            continue
        if iso not in v["days"] and v["src"] not in latest:          # джерело про цю добу нічого не казало: це не «інший графік»
            continue
        latest[v["src"]] = minutes(v["days"].get(iso, []))
        if len(latest) == 2:
            a, b = latest.values()
            best = max(best, len(a ^ b))
    return best


def summarize_day(vers, iso, now, empty_at=None):
    """Підсумок доби iso за версіями. Основне джерело — оператор, якщо він відповідав, інакше дзеркало.
    changes — скільки разів план доби мінявся ПІСЛЯ першої публікації; first/last — перший і останній варіант."""
    day = dt.date.fromisoformat(iso)
    have = {v["src"] for v in vers}
    src = next((x for x in ("oper", "mirror", "gpv") if x in have), None)
    if src is None:
        return None
    ser = _series(vers, src, iso)
    if not ser:
        return None
    nonempty = [i for i, (_, s) in enumerate(ser) if s]
    closed = day < now.date()
    empty_t = dt.datetime.fromisoformat(empty_at) if empty_at else None          # коли джерело віддало цю добу порожньою (для нашої черги)
    if nonempty:
        i0 = nonempty[0]
        plan = ser[i0:]
        if empty_t and empty_t < ser[i0][0]:                              # спершу «відключень нема», потім додали – це зміна, як у програмі
            plan = [(empty_t, [])] + plan
        first_t, first, last = plan[0][0], plan[0][1], plan[-1][1]
        changes, kind = len(_no_flicker(plan)) - 1, "outages"
    else:
        if day > now.date():
            return {"date": iso, "kind": "open", "closed": False}
        first_t, first, last, changes, kind = empty_t, [], [], 0, "none"
    start = dt.datetime.combine(day, dt.time.min, tzinfo=TZ)
    # день неповний, якщо збирач почав стежити вже посеред доби: ранішніх версій ми не бачили, їх «зміни» не рахуємо за правду
    earliest = min(dt.datetime.fromisoformat(v["t"]) for v in vers if v["src"] == src)
    partial = earliest > start + dt.timedelta(minutes=PARTIAL_GRACE_MIN)
    per_src = {s: max(0, len(_series(vers, s, iso)) - 1) for s in sorted({v["src"] for v in vers}) if _series(vers, s, iso)}
    return {"date": iso, "kind": kind, "closed": closed, "src": src, "pre": bool(first_t and first_t < start), "partial": partial,
            "first_seen": first_t.isoformat(timespec="minutes") if first_t else None,
            "first": first, "last": last, "changes": changes,
            "pct": round(100 * overlap(first, last)), "diverge_min": _diverge(vers, iso), "per_src": per_src}


def refresh_summary(sdata, vdata, now):
    """Перераховує відкриті доби, закриті (минулі) заморожує, старе прибирає, рахує stats."""
    days = sdata.setdefault("days", {})
    vers = vdata.get("versions", [])
    dates = {d for v in vers for d in v["days"]}
    for iso in sorted(dates):
        old = days.get(iso)
        if old and old.get("closed") and old.get("frozen"):
            continue
        src = next((x for x in ("oper", "mirror", "gpv") if any(v["src"] == x for v in vers)), None)
        s = summarize_day(vers, iso, now, vdata.get("empty_ok", {}).get(f"{src}|{iso}"))
        if s is None:
            continue
        if old:                                                       # доба закривається: зони, записані, поки вона була відкрита, не губимо
            for k in ZONE_KEYS:
                if k in old and k not in s:
                    s[k] = old[k]
        if s.get("src") == "mirror" and s.get("kind") == "none" and not s.get("pale") and iso not in vdata.get("confirmed", []):
            s["unconfirmed"] = s["partial"] = True      # порожньо в усіх черг: зберігаємо, але не рахуємо (partial пропускає й програма 6.3.3)
        if s.get("closed"):
            s["frozen"] = True
        days[iso] = s
    cutoff = (now.date() - dt.timedelta(days=KEEP_SUMMARY_DAYS)).isoformat()
    for iso in [k for k in days if k < cutoff]:
        del days[iso]
    sdata["stats"] = stats(days)
    sdata["v"] = 1


def stats(days):
    """Те, що показує верхня картка Ритму: скільки закритих діб, у скількох графік змінювався, середній збіг."""
    closed = [d for d in days.values() if d.get("closed") and d.get("kind") in ("outages", "none") and not d.get("partial")]
    if not closed:
        return {"days": 0, "changed_days": 0, "changed_pct": None, "avg_match": None}
    ch = sum(1 for d in closed if d.get("changes", 0) > 0)
    return {"days": len(closed), "changed_days": ch, "changed_pct": round(100 * ch / len(closed)),
            "avg_match": round(sum(d["pct"] for d in closed) / len(closed))}


# ───────────────────────── файли ─────────────────────────
def _read(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True)
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == text:
                return False
    except OSError:
        pass
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    return True


def safe_name(op, group):
    return re.sub(r"[^0-9A-Za-z._-]", "_", f"{op}__{group}")


def _remember_first(dd, key):
    """Перший непорожній вигляд зони за добу (key_first) і останній (key): Ритмові потрібні обидва, щоб бачити, чим «можливе» стало."""
    if dd.get(key) and not dd.get(key + "_first"):
        dd[key + "_first"] = dd[key]


ZONE_KEYS = ("maybe", "maybe_first", "pale", "pale_first", "zextra")


def _zone_changes(vdata, dd, src, iso, cur, red_changed, now):
    """Програма рахує зміною будь-яку зону; тут у zextra лічимо оновлення, де мінялась лише жовта чи бежева (червоні вже в changes).
    Мигтіння (повернули за 30 хв) не рахується."""
    zones = vdata.setdefault("zones", {})
    key = f"{src}|{iso}"
    seen = zones.get(key)
    if seen is None:
        zones[key] = {"cur": cur}
        return
    if seen["cur"] == cur:
        return
    undo = seen.pop("undo", None)
    if not red_changed:
        if undo and undo["cur"] == cur and (now - dt.datetime.fromisoformat(undo["t"])).total_seconds() <= FLICKER_S:
            dd["zextra"] = max(0, dd.get("zextra", 0) - 1)
        else:
            dd["zextra"] = dd.get("zextra", 0) + 1
            seen["undo"] = {"cur": seen["cur"], "t": now.isoformat(timespec="seconds")}
    seen["cur"] = cur


def record(out_dir, op, group, src, spans, updated, now, maybe=None, pale=None, known=None, confirmed=None):
    """Усе для однієї пари (оператор, черга, джерело): версія → підсумок. Повертає True, якщо щось записано."""
    vpath = os.path.join(out_dir, "versions", safe_name(op, group) + ".json")
    spath = os.path.join(out_dir, "schedules", safe_name(op, group) + ".json")
    vdata = _read(vpath, {"v": 1, "op": op, "group": group, "versions": []})
    sdata = _read(spath, {"v": 1, "op": op, "group": group, "days": {}})
    silent = known is not None and not known                # джерело відповіло порожнечею: версію не пишемо, але минулі доби закриваємо
    days, today_known = known_days(day_view(spans, now), vdata, src, spans, known, now)
    before = next((v["days"] for v in reversed(vdata.get("versions", [])) if v["src"] == src), {})
    ch = False if silent else add_version(vdata, src, days, updated, now)
    after = next((v["days"] for v in reversed(vdata.get("versions", [])) if v["src"] == src), {})
    cutoff = (now.date() - dt.timedelta(days=KEEP_VERSION_DAYS)).isoformat()
    for day in (now.date(), now.date() + dt.timedelta(days=1)):          # джерело віддало добу, а в нашої черги порожньо
        iso = day.isoformat()
        if (iso in (known or ()) or iso in (confirmed or ())) and not clip(spans, day):
            vdata.setdefault("empty_ok", {}).setdefault(f"{src}|{iso}", now.isoformat(timespec="seconds"))
    for name in ("empty_ok", "zones"):
        for key in [k for k in vdata.get(name, {}) if k.split("|")[-1] < cutoff]:
            del vdata[name][key]
    ch = prune_versions(vdata, now) or ch
    if confirmed is not None:                               # раз підтверджена доба такою й лишається (скасування – теж відповідь)
        vdata["confirmed"] = sorted(d for d in set(vdata.get("confirmed", [])) | set(confirmed) if d >= cutoff)
    refresh_summary(sdata, vdata, now)
    # «можливі» відключення (жовта зона) пишемо окремим полем відкритих діб і лише в підсумок: у версії й у Ритм вони не потрапляють
    for iso in ([] if silent else days):
        if iso == now.date().isoformat() and not today_known:
            continue
        dd = sdata["days"].get(iso)
        if dd is not None and not dd.get("closed"):
            day = dt.date.fromisoformat(iso)
            if dd.get("src") == src:                             # лише основне джерело доби, інакше два джерела «міняли» б графік по черзі
                _zone_changes(vdata, dd, src, iso, [clip(maybe, day), None if pale is None else clip(pale, day)],
                              before.get(iso, []) != after.get(iso, []), now)
            dd["maybe"] = clip(maybe, day)
            _remember_first(dd, "maybe")
            if pale is not None:                                          # лише джерела, що віддають бліду зону (сайт оператора Миколаєва); в інших полів нема
                dd["pale"] = clip(pale, day)
                _remember_first(dd, "pale")
    if not vdata["versions"] and not sdata["days"]:          # про цю чергу ще нічого не відомо: порожніх файлів не створюємо
        return False
    a = _write(vpath, vdata)
    b = _write(spath, sdata)
    return ch or a or b


def heartbeat(out_dir, ok, now, why=None):
    path = os.path.join(out_dir, "schedules", "_status.json")
    old = _read(path, {})
    try:
        age = (now - dt.datetime.fromisoformat(old["checked"])).total_seconds() / 60
    except Exception:
        age = 10 ** 6
    if age < HEARTBEAT_MIN and old.get("ok") == ok and old.get("why", {}) == (why or {}):
        return False
    return _write(path, {"v": 1, "checked": now.isoformat(timespec="minutes"), "ok": ok, "why": why or {}})


# ───────────────────────── мережа ─────────────────────────
def _get_json(url, headers=None):
    import requests
    h = {"User-Agent": "MayachokCollector"}
    h.update(headers or {})
    r = requests.get(url, timeout=20, headers=h)
    r.raise_for_status()
    return r.json()


def _gh_headers():
    tok = os.environ.get("GITHUB_TOKEN")
    return {"Accept": "application/vnd.github+json", **({"Authorization": f"Bearer {tok}"} if tok else {})}


def list_gpv(get):
    """[(slug, url)] файлів ГПВ з обох репозиторіїв. Недоступний репозиторій пропускаємо."""
    out = []
    for repo, path in GPV_REPOS:
        try:
            for f in get(f"https://api.github.com/repos/{repo}/contents/{path}", _gh_headers()):
                name, url = str(f.get("name", "")), f.get("download_url")
                if f.get("type") == "file" and name.lower().endswith(".json") and url:
                    out.append((gpv_slug(repo, name), url))
        except Exception as e:
            print(f"gpv list {repo}: {e}", file=sys.stderr)
    return out


def _call(get, url, headers=None):
    return get(url, headers) if headers else get(url)


def _known_ops(path):
    """Записи попереднього покажчика; нема або зіпсований – порожньо."""
    try:
        with open(path, encoding="utf-8") as f:
            ops = json.load(f)["ops"]
        return ops if isinstance(ops, dict) else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def run(out_dir, ops="all", now=None, get=_get_json):
    """ops: "all" (усе дзеркало + ГПВ) або імена дзеркальних операторів через кому."""
    now = now or dt.datetime.now(TZ)
    ok, why, wrote, index = {}, {}, False, {}
    mirror_ops = []
    if ops == "all":
        try:
            idx = _call(get, MIRROR + "index.json")
            mirror_ops = [str(x["id"]) for x in (idx.get("sources") or []) if x.get("id")]
        except Exception as e:
            print(f"index: {e}", file=sys.stderr)
        mirror_ops = mirror_ops or ["mykolaiv"]
    else:
        mirror_ops = [x for x in ops.split(",") if x]
    for op in mirror_ops:
        mir = oper = None
        try:
            data = _call(get, MIRROR + f"{op}.json")
            mir = parse_mirror(data, now)
            ok[f"{op}/mirror"] = mir is not None
            if mir is None:
                why[f"{op}/mirror"] = why_mirror(data)
        except Exception as e:
            ok[f"{op}/mirror"] = False
            why[f"{op}/mirror"] = "error"
            print(f"mirror {op}: {e}", file=sys.stderr)
        if op == "mykolaiv":
            try:
                oper = parse_operator(get(OPER_BASE + "/api/v2/schedule/active"), get(OPER_BASE + "/api/schedule/time-series"),
                                      get(OPER_BASE + "/api/outage-queue/by-type/3"))
                ok[f"{op}/oper"] = True
            except Exception as e:
                ok[f"{op}/oper"] = False
                why[f"{op}/oper"] = "error"
                print(f"operator {op}: {e}", file=sys.stderr)
        index[op] = {"slug": op}
        for src, res in (("mirror", mir), ("oper", oper)):
            if not res:
                continue
            groups, updated = res
            for group, sp in groups.items():
                wrote = record(out_dir, op, group, src, sp["off"], updated, now, sp.get("maybe"), sp.get("pale"), sp.get("known"), sp.get("confirmed")) or wrote
    if ops == "all":
        for slug, url in list_gpv(get):
            try:
                data = _call(get, url)
                res = parse_gpv_all(data, now)
                if res is None:
                    why[slug] = why_gpv(data, now)
            except Exception as e:
                res = None
                why[slug] = "error"
                print(f"gpv {slug}: {e}", file=sys.stderr)
            ok[slug] = res is not None
            index["gpv|" + url] = {"slug": slug}
            if res:
                for group, sp in res[0].items():
                    wrote = record(out_dir, slug, group, "gpv", sp["off"], res[1], now, sp.get("maybe"), confirmed=sp.get("confirmed")) or wrote
    if ops == "all":
        try:
            groups = _call(get, SVB_BASE + "index.json").get("groups") or []
        except Exception as e:
            groups = []
            print(f"svb index: {e}", file=sys.stderr)
        for reg in SVB_REGIONS:
            slug = "svb-" + reg
            for g in sorted({str(x["group"]) for x in groups if x.get("region") == reg and x.get("group")}):
                try:
                    data = _call(get, SVB_BASE + f"{reg}/{g}.json")
                    res = parse_svb(data, now)
                    if res is None:
                        why[f"{slug}/{g}"] = why_svb(data, now)
                except Exception as e:
                    res = None
                    why[f"{slug}/{g}"] = "error"
                    print(f"svb {reg}/{g}: {e}", file=sys.stderr)
                ok[f"{slug}/{g}"] = res is not None
                if res:
                    index["svb|" + reg] = {"slug": slug}
                    wrote = record(out_dir, slug, g, "gpv", res[0]["off"], res[1], now, confirmed=res[0].get("confirmed")) or wrote
    if index:
        path = os.path.join(out_dir, "index.json")
        # не отримали список (GitHub не відповів) – раніше відомі джерела з покажчика не викидаємо: інакше програма пише E-COL-03
        wrote = _write(path, {"v": 1, "ops": {**_known_ops(path), **index}}) or wrote
    wrote = heartbeat(out_dir, ok, now, why) or wrote
    return wrote


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default="docs/data")
    ap.add_argument("--ops", default="all", help='"all" або оператори дзеркала через кому')
    a = ap.parse_args(argv)
    run(a.out, a.ops)
    return 0


if __name__ == "__main__":
    sys.exit(main())

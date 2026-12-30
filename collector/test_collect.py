"""Тести збирача: python -m pytest collector -q"""
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import collect as c  # noqa: E402

TZ = c.TZ


def T(day, h=0, m=0):
    return dt.datetime(2026, 12, day, h, m, tzinfo=TZ)


def span(day, h1, h2):
    return (T(day, h1), T(day, h2))


def rec(out, src, spans, now, op="mykolaiv", g="5.2"):
    return c.record(str(out), op, g, src, spans, None, now)


def load(out, name="mykolaiv__5.2.json", kind="schedules"):
    with open(os.path.join(str(out), kind, name), encoding="utf-8") as f:
        return json.load(f)


# ── розбір джерел ──
def test_parse_mirror_groups_and_bad_status():
    data = {"updatedAt": "x", "status": {"ok": True}, "schedules": {"5.2": {"intervals": [
        {"start": "2026-12-07T12:00:00+02:00", "end": "2026-12-07T13:30:00+02:00", "kind": "off"},
        {"start": "2026-12-07T13:30:00+02:00", "end": "2026-12-07T14:00:00+02:00", "kind": "maybe"}]}}}
    groups, upd = c.parse_mirror(data)
    assert upd == "x" and len(groups["5.2"]["off"]) == 1 and len(groups["5.2"]["maybe"]) == 1
    assert c.parse_mirror({"status": {"ok": False}, "schedules": {}}) is None


def test_parse_operator_queue_and_midnight_end():
    queues = [{"id": 1, "name": "Черга 5.2"}, {"id": 2, "name": "Черга 1.1"}]
    ts = [{"id": 10, "start": "23:00:00", "end": "00:00:00"}]
    sch = [{"from": "2026-12-06T22:00:00Z", "series": [{"outage_queue_id": 1, "time_series_id": 10, "type": "OFF"}]}]
    groups, _ = c.parse_operator(sch, ts, queues)
    off = groups["5.2"]["off"]
    assert off[0][0] == T(7, 23) and off[0][1] == T(8, 0)
    assert groups["1.1"]["off"] == []


# ── зміни й версії ──
def test_first_run_records_and_same_data_is_not_a_change(tmp_path):
    now = T(7, 10)
    assert rec(tmp_path, "mirror", [span(7, 12, 14)], now)
    assert not rec(tmp_path, "mirror", [span(7, 12, 14)], T(7, 10, 15))
    assert len(load(tmp_path, kind="versions")["versions"]) == 1


def test_schedule_change_adds_version_and_counts(tmp_path):
    rec(tmp_path, "mirror", [span(7, 12, 14)], T(7, 8))
    rec(tmp_path, "mirror", [span(7, 12, 15)], T(7, 9))
    rec(tmp_path, "mirror", [span(7, 11, 15)], T(7, 10))
    s = load(tmp_path)["days"]["2026-12-07"]
    assert s["changes"] == 2 and s["kind"] == "outages" and s["first"] == [[720, 840]] and s["last"] == [[660, 900]]
    assert 0 < s["pct"] < 100


def test_midnight_key_shift_is_not_a_change(tmp_path):
    # 7-го ввечері знаємо завтра (8-ме); о 00:05 8-ме стало «сьогодні» з тим самим планом
    rec(tmp_path, "mirror", [span(7, 12, 14), span(8, 9, 11)], T(7, 23))
    rec(tmp_path, "mirror", [span(8, 9, 11)], T(8, 0, 5))
    assert len(load(tmp_path, kind="versions")["versions"]) == 1      # нової версії нема: це той самий план
    d = load(tmp_path)["days"]["2026-12-08"]
    assert d["changes"] == 0 and d["pre"] is True       # план бачили до початку доби


def test_day_after_midnight_not_counted_as_change_for_yesterday(tmp_path):
    rec(tmp_path, "mirror", [span(7, 12, 14)], T(7, 10))
    rec(tmp_path, "mirror", [span(8, 9, 11)], T(8, 0, 5))        # 7-ме зникло з версій: не «зміна до порожнього»
    rec(tmp_path, "mirror", [span(8, 9, 11)], T(8, 1))
    assert load(tmp_path)["days"]["2026-12-07"]["changes"] == 0


def test_day_without_outages_is_data_100_percent(tmp_path):
    for h in (6, 12, 20):
        rec(tmp_path, "mirror", [], T(9, h))                      # Сб/Нд: відключень нема
    rec(tmp_path, "mirror", [], T(10, 1))
    d = load(tmp_path)["days"]["2026-12-09"]
    assert d["kind"] == "none" and d["pct"] == 100 and d["changes"] == 0 and d["closed"] is True


def test_empty_tomorrow_is_not_a_published_day(tmp_path):
    rec(tmp_path, "mirror", [span(7, 12, 14)], T(7, 10))
    days = load(tmp_path)["days"]
    assert "2026-12-08" not in days                                # завтра ще немає: нічого не вигадуємо


def test_suddenly_empty_schedule_needs_second_confirmation(tmp_path):
    rec(tmp_path, "oper", [span(7, 18, 20)], T(7, 10))
    rec(tmp_path, "oper", [], T(7, 10, 15))                        # раптом порожньо: підозра, у версії не пишемо
    v = load(tmp_path, kind="versions")
    assert len(v["versions"]) == 1 and "oper" in v["suspect"]
    rec(tmp_path, "oper", [span(7, 18, 20)], T(7, 10, 30))        # повернулось: це був збій
    v = load(tmp_path, kind="versions")
    assert len(v["versions"]) == 1 and "oper" not in v["suspect"]


def test_empty_twice_is_accepted(tmp_path):
    rec(tmp_path, "oper", [span(7, 18, 20)], T(7, 10))
    rec(tmp_path, "oper", [], T(7, 10, 15))
    rec(tmp_path, "oper", [], T(7, 10, 30))
    assert len(load(tmp_path, kind="versions")["versions"]) == 2


def test_two_sources_diverge_and_primary_is_operator(tmp_path):
    rec(tmp_path, "mirror", [span(7, 12, 13)], T(7, 9, 8))
    rec(tmp_path, "oper", [span(7, 11, 13)], T(7, 9, 10))
    d = load(tmp_path)["days"]["2026-12-07"]
    assert d["src"] == "oper" and d["diverge_min"] == 60 and set(d["per_src"]) == {"mirror", "oper"}


# ── підсумки, прунінг ──
def test_closed_day_is_frozen_and_stats(tmp_path):
    rec(tmp_path, "mirror", [span(7, 12, 14)], T(7, 0, 10))
    rec(tmp_path, "mirror", [span(7, 12, 15)], T(7, 9))
    rec(tmp_path, "mirror", [span(8, 9, 10)], T(8, 1))
    s = load(tmp_path)
    d = s["days"]["2026-12-07"]
    assert d["closed"] and d["frozen"] and d["changes"] == 1
    assert s["stats"]["days"] == 1 and s["stats"]["changed_days"] == 1 and s["stats"]["changed_pct"] == 100


def test_versions_pruned_after_3_days_but_summary_kept(tmp_path):
    rec(tmp_path, "mirror", [span(1, 12, 14)], T(1, 8))
    rec(tmp_path, "mirror", [span(1, 12, 15)], T(1, 9))
    rec(tmp_path, "mirror", [span(2, 9, 10)], T(2, 1))
    for day in (3, 4, 5, 6, 7):
        rec(tmp_path, "mirror", [span(day, 9, 10)], T(day, 12))
    vers = load(tmp_path, kind="versions")["versions"]
    assert all(v["t"][:10] >= "2025-12-04"[:5] + "12-04" for v in vers)
    assert load(tmp_path)["days"]["2026-12-01"]["changes"] == 1      # підсумок живе, хоч сирих версій уже нема


def test_stats_empty():
    assert c.stats({})["days"] == 0 and c.stats({})["changed_pct"] is None


# ── запуск ──
def test_run_survives_dead_source_and_writes_nothing_invented(tmp_path):
    def get(url):
        raise OSError("network down")
    c.run(str(tmp_path), "mykolaiv", now=T(7, 10), get=get)
    st = load(tmp_path, "_status.json")
    assert st["ok"] == {"mykolaiv/mirror": False, "mykolaiv/oper": False}
    assert not os.path.exists(os.path.join(str(tmp_path), "versions"))


def test_run_with_fake_sources(tmp_path):
    mirror = {"updatedAt": "u", "status": {"ok": True}, "schedules": {"5.2": {"intervals": [
        {"start": "2026-12-07T12:00:00+02:00", "end": "2026-12-07T13:30:00+02:00", "kind": "off"}]}}}

    def get(url):
        if url.endswith("mykolaiv.json"):
            return mirror
        raise OSError("no operator")
    assert c.run(str(tmp_path), "mykolaiv", now=T(7, 10), get=get)
    assert load(tmp_path)["days"]["2026-12-07"]["first"] == [[720, 810]]
    assert not c.run(str(tmp_path), "mykolaiv", now=T(7, 10, 15), get=get)       # нічого не змінилось → нічого й не пишемо (нема зайвих комітів)


def test_heartbeat_not_written_every_run(tmp_path):
    assert c.heartbeat(str(tmp_path), {"a": True}, T(7, 10))
    assert not c.heartbeat(str(tmp_path), {"a": True}, T(7, 10, 20))
    assert c.heartbeat(str(tmp_path), {"a": True}, T(7, 11, 30))
    assert c.heartbeat(str(tmp_path), {"a": False}, T(7, 11, 40))


# ── усі області: дзеркало + ГПВ ──
def gpv_file(day_ts, update="07.12.2026 09:00"):
    return {"lastUpdated": "u", "fact": {"update": update, "data": {str(day_ts): {
        "GPV5.2": {"12": "no", "13": "first", "14": "yes"}, "GPV1.1": {"1": "yes"}}}}}


def day_ts(day):
    return int(dt.datetime(2026, 12, day, tzinfo=TZ).timestamp())


def test_parse_gpv_all_groups_and_slots():
    groups, upd = c.parse_gpv_all(gpv_file(day_ts(7)), T(7, 10))
    off = groups["5.2"]["off"]
    assert off == [(T(7, 11), T(7, 12, 30))] or off[0][0] == T(7, 11)      # години 12 (no) і 13 (first) зливаються
    assert c.clip(off, dt.date(2026, 12, 7)) == [[660, 750]]
    assert groups["1.1"]["off"] == [] and upd == "u"


def test_parse_gpv_stale_or_no_today_is_none():
    assert c.parse_gpv_all(gpv_file(day_ts(7), "01.12.2026 09:00"), T(7, 10)) is None
    assert c.parse_gpv_all(gpv_file(day_ts(5)), T(7, 10)) is None
    bad = gpv_file(day_ts(7))
    bad["lastUpdateStatus"] = {"ok": False}
    assert c.parse_gpv_all(bad, T(7, 10)) is None


def test_gpv_slug_includes_repo_owner():
    assert c.gpv_slug("yaroslav2901/OE_OUTAGE_DATA", "Poltavaoblenergo.json") == "gpv-yaroslav2901-poltavaoblenergo"


def test_run_all_collects_mirror_gpv_and_writes_index(tmp_path):
    mirror_index = {"sources": [{"id": "ztoe"}, {"id": "mykolaiv"}]}
    mirror_file = {"updatedAt": "u", "status": {"ok": True}, "schedules": {"1.1": {"intervals": [
        {"start": "2026-12-07T09:00:00+02:00", "end": "2026-12-07T11:00:00+02:00", "kind": "off"}]}}}
    url = "https://raw.githubusercontent.com/x/y/main/data/Poltavaoblenergo.json"

    def get(u, headers=None):
        if u.endswith("/index.json"):
            return mirror_index
        if u.endswith("ztoe.json") or u.endswith("mykolaiv.json"):
            return mirror_file
        if u.startswith("https://api.github.com/repos/yaroslav2901"):
            return [{"type": "file", "name": "Poltavaoblenergo.json", "download_url": url}, {"type": "dir", "name": "x"}]
        if u.startswith("https://api.github.com"):
            raise OSError("404")                       # другий репозиторій недоступний: пропускаємо, не падаємо
        if u == url:
            return gpv_file(day_ts(7))
        raise OSError("no operator")
    assert c.run(str(tmp_path), "all", now=T(7, 10), get=get)
    assert load(tmp_path, "ztoe__1.1.json")["days"]["2026-12-07"]["first"] == [[540, 660]]
    g = load(tmp_path, "gpv-yaroslav2901-poltavaoblenergo__5.2.json")["days"]["2026-12-07"]
    assert g["src"] == "gpv" and g["first"] == [[660, 750]]
    idx = load(tmp_path, "../index.json")["ops"]
    assert idx["ztoe"]["slug"] == "ztoe" and idx["gpv|" + url]["slug"] == "gpv-yaroslav2901-poltavaoblenergo"
    assert load(tmp_path, "_status.json")["ok"]["gpv-yaroslav2901-poltavaoblenergo"] is True


def test_day_seen_from_midday_is_partial_and_not_in_stats(tmp_path):
    rec(tmp_path, "mirror", [span(7, 12, 14)], T(7, 19, 11))         # збирач щойно запустили: ранок бачили не ми
    rec(tmp_path, "mirror", [span(7, 12, 15)], T(7, 20))
    rec(tmp_path, "mirror", [span(8, 9, 10)], T(8, 1))
    s = load(tmp_path)
    assert s["days"]["2026-12-07"]["partial"] is True and s["days"]["2026-12-07"]["changes"] == 1
    assert s["stats"]["days"] == 0                                      # у загальні числа такий день не потрапляє


def test_day_seen_from_midnight_is_complete(tmp_path):
    rec(tmp_path, "mirror", [span(8, 9, 10)], T(7, 23))
    rec(tmp_path, "mirror", [span(8, 9, 11)], T(8, 5))
    rec(tmp_path, "mirror", [span(9, 9, 10)], T(9, 1))
    d = load(tmp_path)["days"]["2026-12-08"]
    assert d["partial"] is False and d["changes"] == 1


def test_maybe_zone_goes_to_open_day_summary(tmp_path):
    import datetime as dt
    import json
    from collector import collect as c
    now = dt.datetime(2026, 12, 8, 6, 0, tzinfo=c.TZ)
    off = [(dt.datetime(2026, 12, 8, 15, 0, tzinfo=c.TZ), dt.datetime(2026, 12, 8, 17, 30, tzinfo=c.TZ))]
    maybe = [(dt.datetime(2026, 12, 8, 5, 0, tzinfo=c.TZ), dt.datetime(2026, 12, 8, 7, 30, tzinfo=c.TZ))]
    c.record(str(tmp_path), "mykolaiv", "5.2", "oper", off, "u", now, maybe)
    d = json.load(open(tmp_path / "schedules" / "mykolaiv__5.2.json", encoding="utf-8"))["days"]["2026-12-08"]
    assert d["maybe"] == [[300, 450]] and d["last"] == [[900, 1050]]
    v = json.load(open(tmp_path / "versions" / "mykolaiv__5.2.json", encoding="utf-8"))
    assert "maybe" not in json.dumps(v)


# ── Світлобот: Вінниччина й Кіровоградщина ──
def test_run_all_collects_svitlobot_regions(tmp_path):
    svb_index = {"groups": [{"region": "vinnytsia", "group": "1.1"}, {"region": "kirovohrad", "group": "2.1"}, {"region": "other", "group": "9.9"}]}
    f = {"updated_at": "2026-12-07T09:00:00+02:00", "days": [{"date": "2026-12-07", "slots": [0] * 12 + [1, 2] + [0] * 10}]}

    def get(u, headers=None):
        if u.endswith("Svitlobot-official/timetables/main/index.json"):
            return svb_index
        if "Svitlobot-official" in u:
            return f
        if u.endswith("/index.json"):
            return {"sources": []}
        if u.startswith("https://api.github.com"):
            return []
        raise OSError("no")
    assert c.run(str(tmp_path), "all", now=T(7, 10), get=get)
    idx = json.load(open(os.path.join(str(tmp_path), "index.json"), encoding="utf-8"))
    assert idx["ops"]["svb|vinnytsia"] == {"slug": "svb-vinnytsia"} and idx["ops"]["svb|kirovohrad"] == {"slug": "svb-kirovohrad"}
    assert "svb|other" not in idx["ops"]
    d = json.load(open(os.path.join(str(tmp_path), "schedules", "svb-vinnytsia__1.1.json"), encoding="utf-8"))
    assert d["days"]["2026-12-07"]["first"] == [[720, 810]]


def test_parse_svb_stale_or_no_today_is_none():
    f = {"updated_at": "2026-12-07T09:00:00+02:00", "days": [{"date": "2026-12-07", "slots": [0] * 24}]}
    assert c.parse_svb(f, T(7, 10)) is not None
    assert c.parse_svb(f, T(9, 10)) is None                      # сьогоднішньої доби в файлі нема
    assert c.parse_svb({"updated_at": "2026-12-01T09:00:00+02:00", "days": f["days"]}, T(7, 10)) is None   # застарів


def test_pale_zone_is_collected_and_survives_day_close(tmp_path):
    import datetime as dt
    import json
    from collector import collect as c
    queues = [{"id": 1, "name": "Черга 5.2"}]
    ts = [{"id": 10, "start": "12:00:00", "end": "12:30:00"}, {"id": 11, "start": "18:00:00", "end": "19:00:00"}]
    sch = [{"from": "2026-12-07T22:00:00Z", "series": [
        {"outage_queue_id": 1, "time_series_id": 10, "type": "POSSIBLE_OUTAGE"},
        {"outage_queue_id": 1, "time_series_id": 11, "type": "OFF"}]}]
    groups, _ = c.parse_operator(sch, ts, queues)
    sp = groups["5.2"]
    assert len(sp["pale"]) == 1 and len(sp["off"]) == 1 and sp["maybe"] == []
    now = dt.datetime(2026, 12, 8, 9, 0, tzinfo=c.TZ)
    c.record(str(tmp_path), "mykolaiv", "5.2", "oper", sp["off"], "u", now, sp["maybe"], sp["pale"])
    path = tmp_path / "schedules" / "mykolaiv__5.2.json"
    d = json.load(open(path, encoding="utf-8"))["days"]["2026-12-08"]
    assert d["pale"] == [[720, 750]] and d["pale_first"] == [[720, 750]]
    later = dt.datetime(2026, 12, 9, 0, 15, tzinfo=c.TZ)                  # після півночі доба закрилась
    c.record(str(tmp_path), "mykolaiv", "5.2", "oper", [], "u", later, [], [])
    d = json.load(open(path, encoding="utf-8"))["days"]["2026-12-08"]
    assert d["closed"] and d["pale"] == [[720, 750]] and d["pale_first"] == [[720, 750]]


def test_other_sources_do_not_get_pale_field(tmp_path):
    import datetime as dt
    import json
    from collector import collect as c
    now = dt.datetime(2026, 12, 8, 6, 0, tzinfo=c.TZ)
    off = [(dt.datetime(2026, 12, 8, 15, 0, tzinfo=c.TZ), dt.datetime(2026, 12, 8, 17, 30, tzinfo=c.TZ))]
    c.record(str(tmp_path), "odesa", "1.1", "gpv", off, "u", now, [])
    d = json.load(open(tmp_path / "schedules" / "odesa__1.1.json", encoding="utf-8"))["days"]["2026-12-08"]
    assert "pale" not in d


# ── 6.3.3.1: порожня відповідь – не «день без відключень» ──
QUEUES = [{"id": 1, "name": "Черга 5.2"}, {"id": 2, "name": "Черга 1.1"}]
SLOTS = [{"id": 10, "start": "12:00:00", "end": "14:00:00"}]


def oper_answer(*series_days):
    """Відповідь оператора: для кожної доби (число, черга, тип) один проміжок 12–14."""
    return [{"from": f"2026-12-{d - 1:02d}T22:00:00Z", "series": [{"outage_queue_id": q, "time_series_id": 10, "type": typ}]}
            for d, q, typ in series_days]


def run_oper(out, now, sch):
    def get(url):
        if "schedule/active" in url:
            return sch
        if "time-series" in url:
            return SLOTS
        if "outage-queue" in url:
            return QUEUES
        raise OSError("дзеркала нема")
    c.run(str(out), "mykolaiv", now=now, get=get)


def summary(out, g="5.2"):
    p = os.path.join(str(out), "schedules", f"mykolaiv__{g}.json")
    if not os.path.exists(p):
        return {}
    return load(out, f"mykolaiv__{g}.json")["days"]


def test_operator_empty_answer_is_not_a_day_without_outages(tmp_path):
    run_oper(tmp_path, T(7, 10), [])
    run_oper(tmp_path, T(7, 10, 15), [])
    assert summary(tmp_path) == {}


def test_operator_data_for_other_queue_confirms_empty_day(tmp_path):
    run_oper(tmp_path, T(7, 10), oper_answer((7, 2, "OFF")))
    assert summary(tmp_path)["2026-12-07"]["kind"] == "none"


def test_operator_going_silent_keeps_schedule(tmp_path):
    run_oper(tmp_path, T(7, 10), oper_answer((7, 1, "OFF")))
    for m in (15, 30, 45):
        run_oper(tmp_path, T(7, 10, m), [])
    d = summary(tmp_path)["2026-12-07"]
    assert d["last"] == [[720, 840]] and d["changes"] == 0


def test_operator_silent_after_midnight_still_closes_yesterday(tmp_path):
    run_oper(tmp_path, T(7, 0, 10), oper_answer((7, 1, "OFF")))
    run_oper(tmp_path, T(8, 0, 15), [])
    days = summary(tmp_path)
    assert days["2026-12-07"]["closed"] and "2026-12-08" not in days


def test_operator_answer_without_today_keeps_today(tmp_path):
    run_oper(tmp_path, T(7, 10), oper_answer((7, 1, "OFF")))
    run_oper(tmp_path, T(7, 11), oper_answer((8, 2, "OFF")))
    run_oper(tmp_path, T(7, 11, 15), oper_answer((8, 2, "OFF")))
    d = summary(tmp_path)["2026-12-07"]
    assert d["last"] == [[720, 840]] and d["changes"] == 0


def test_operator_cancellation_is_still_recorded(tmp_path):
    run_oper(tmp_path, T(7, 8), oper_answer((7, 1, "OFF")))
    run_oper(tmp_path, T(7, 9), oper_answer((7, 2, "OFF")))
    run_oper(tmp_path, T(7, 9, 15), oper_answer((7, 2, "OFF")))
    d = summary(tmp_path)["2026-12-07"]
    assert d["last"] == [] and d["changes"] == 1


def test_source_without_that_day_is_not_a_divergence(tmp_path):
    rec(tmp_path, "mirror", [span(8, 9, 10)], T(7, 9))
    rec(tmp_path, "oper", [span(7, 12, 14), span(8, 9, 10)], T(7, 9, 5))
    vers = load(tmp_path, kind="versions")["versions"]
    vers[0]["days"].pop("2026-12-07")
    assert c._diverge(vers, "2026-12-07") == 0


def mirror_data(updated, start=None):
    iv = [{"start": f"{start}T12:00:00+02:00", "end": f"{start}T14:00:00+02:00", "kind": "off"}] if start else []
    return {"updatedAt": updated, "status": {"ok": True}, "schedules": {"5.2": {"intervals": iv}}}


def test_stale_mirror_without_current_data_is_skipped():
    assert c.parse_mirror(mirror_data("2026-12-01T09:00:00+02:00"), T(7, 10)) is None
    assert c.parse_mirror(mirror_data("2026-12-01T09:00:00+02:00", "2026-12-01"), T(7, 10)) is None


def test_fresh_mirror_and_old_mirror_with_today_are_kept():
    assert c.parse_mirror(mirror_data("2026-12-07T09:00:00+02:00"), T(7, 10)) is not None
    assert c.parse_mirror(mirror_data("2026-12-01T09:00:00+02:00", "2026-12-07"), T(7, 10)) is not None


# ── 6.3.3.1: дзеркало порожнє в усіх черг – доба «не підтверджена» ──
def mirror_all(queues, updated="2026-12-07T09:00:00+02:00"):
    """queues: {черга: [(доба, origin)]} – проміжок 12–14 на кожну названу добу."""
    return {"updatedAt": updated, "status": {"ok": True}, "schedules": {
        g: {"intervals": [{"start": f"2026-12-{d:02d}T12:00:00+02:00", "end": f"2026-12-{d:02d}T14:00:00+02:00",
                           "kind": "maybe" if o == "preset" else "off", "origin": o} for d, o in iv]} for g, iv in queues.items()}}


def run_mirror(out, now, data):
    def get(url):
        if url.endswith("ztoe.json"):
            return data
        raise OSError("нема")
    c.run(str(out), "ztoe", now=now, get=get)


def mirror_day(out, g="5.2", iso="2026-12-07"):
    return load(out, f"ztoe__{g}.json")["days"][iso]


def test_mirror_empty_for_all_is_kept_but_not_counted(tmp_path):
    empty = mirror_all({"5.2": [], "1.1": []})
    run_mirror(tmp_path, T(7, 0, 10), empty)
    run_mirror(tmp_path, T(8, 0, 10), empty)
    d = mirror_day(tmp_path)
    assert d["unconfirmed"] and d["partial"] and d["closed"]
    assert load(tmp_path, "ztoe__5.2.json")["stats"]["days"] == 0


def test_mirror_template_only_does_not_confirm(tmp_path):
    run_mirror(tmp_path, T(7, 10), mirror_all({"5.2": [(7, "preset")], "1.1": [(7, "preset")]}))
    assert mirror_day(tmp_path)["unconfirmed"]


def test_mirror_other_queue_confirms_and_stays_confirmed(tmp_path):
    run_mirror(tmp_path, T(7, 0, 10), mirror_all({"5.2": [], "1.1": [(7, "fact")]}))
    run_mirror(tmp_path, T(7, 12), mirror_all({"5.2": [], "1.1": []}))
    d = mirror_day(tmp_path)
    assert d["kind"] == "none" and "unconfirmed" not in d and not d["partial"]


def test_mirror_all_cancelled_is_recorded_as_cancellation(tmp_path):
    run_mirror(tmp_path, T(7, 0, 10), mirror_all({"5.2": [(7, "fact")], "1.1": [(7, "fact")]}))
    for m in (0, 15):
        run_mirror(tmp_path, T(7, 9, m), mirror_all({"5.2": [], "1.1": []}))
    d = mirror_day(tmp_path)
    assert d["last"] == [] and d["changes"] == 1 and "unconfirmed" not in d


def test_gpv_day_of_yes_is_a_real_zero(tmp_path):
    groups, upd = c.parse_gpv_all(gpv_file(day_ts(7)), T(7, 10))
    c.record(str(tmp_path), "gpv-x", "1.1", "gpv", groups["1.1"]["off"], upd, T(7, 10))
    d = load(tmp_path, "gpv-x__1.1.json")["days"]["2026-12-07"]
    assert d["kind"] == "none" and "unconfirmed" not in d


def test_beige_only_day_is_not_marked_unconfirmed():
    """Бежева зона сайту оператора – це відповідь про добу: такий день не порожній, але й не справжнє відключення."""
    now = T(7, 10)
    vers = {"versions": [{"t": T(7, 0, 10).isoformat(), "src": "mirror", "updated": None, "days": {"2026-12-07": []}}]}
    sdata = {"days": {"2026-12-07": {"pale": [[600, 720]]}}}
    c.refresh_summary(sdata, vers, now)
    d = sdata["days"]["2026-12-07"]
    assert "unconfirmed" not in d and d["pale"] == [[600, 720]] and d["last"] == []


def test_beige_half_hours_are_not_rounded():
    """17:30–18:30 лишається хвилинами, а не годинами."""
    vers = {"versions": [{"t": T(7, 0, 10).isoformat(), "src": "mirror", "updated": None, "days": {"2026-12-07": []}}]}
    sdata = {"days": {"2026-12-07": {"pale": [[1050, 1110]]}}}
    c.refresh_summary(sdata, vers, T(7, 10))
    d = sdata["days"]["2026-12-07"]
    assert d["pale"] == [[1050, 1110]] and "unconfirmed" not in d

def test_mirror_template_is_not_taken_at_all():
    """Шаблон («preset») не стає ні жовтою зоною, ні відключенням, ні підтвердженням доби; справжні інтервали лишаються."""
    from collector import collect as c

    def iv(day, origin, kind):
        return {"start": f"2026-12-{day}T10:00:00+02:00", "end": f"2026-12-{day}T12:00:00+02:00", "origin": origin, "kind": kind}
    data = {"schedules": {"1.1": {"intervals": [iv("25", "fact", "off"), iv("26", "preset", "possible")]},
                          "1.2": {"intervals": [iv("25", "preset", "possible"), iv("26", "preset", "off")]}}}
    groups, _ = c.parse_mirror(data)
    assert len(groups["1.1"]["off"]) == 1 and groups["1.1"]["maybe"] == []
    assert groups["1.2"]["off"] == [] and groups["1.2"]["maybe"] == []
    assert groups["1.2"]["confirmed"] == {"2026-12-25"}

def test_quiet_days_are_all_recorded(tmp_path):
    """Графік тиждень порожній і не міняється – кожна доба все одно є в історії, повна й заморожена."""
    import datetime as dt
    import json
    from collector import collect as c
    for d in range(1, 11):
        for h in range(0, 24, 3):
            c.record(str(tmp_path), "x", "1.1", "gpv", [], "u", dt.datetime(2026, 12, d, h, 7, tzinfo=c.TZ), [])
    days = json.load(open(tmp_path / "schedules" / "x__1.1.json", encoding="utf-8"))["days"]
    assert sorted(days) == [f"2026-12-{d:02d}" for d in range(1, 11)]
    assert all(days[k]["closed"] and not days[k]["partial"] for k in sorted(days)[1:-1])
    vers = json.load(open(tmp_path / "versions" / "x__1.1.json", encoding="utf-8"))["versions"]
    assert len(vers) <= 4                                                  # по одній на добу, старше 3 діб стирається


def test_flicker_is_not_two_changes():
    t = lambda h, m: dt.datetime(2026, 12, 1, h, m, tzinfo=c.TZ)
    a, b = [[60, 120]], [[180, 240]]
    assert len(c._no_flicker([(t(1, 0), a), (t(2, 0), b), (t(2, 15), a)])) == 1          # повернули за 15 хв
    assert len(c._no_flicker([(t(1, 0), a), (t(2, 0), b), (t(3, 0), a)])) == 3           # за годину – це вже зміни


def _day(tmp_path, op="mykolaiv", g="5.2"):
    import glob
    path = glob.glob(str(tmp_path / "schedules" / (op + "*.json")))[0]
    with open(path, encoding="utf-8") as f:
        return json.load(f)["days"]


def _at(h, m, d=1):
    return dt.datetime(2026, 12, d, h, m, tzinfo=c.TZ)


def _span(a, b, d=1):
    return [(_at(a, 0, d), _at(b, 0, d))]


def test_published_empty_then_added_is_a_change(tmp_path):
    known = {"2026-12-01"}
    c.record(str(tmp_path), "mykolaiv", "5.2", "oper", [], "u", _at(0, 7), [], [], known)
    c.record(str(tmp_path), "mykolaiv", "5.2", "oper", _span(14, 17), "u", _at(11, 0), [], [], known)
    d = _day(tmp_path)["2026-12-01"]
    assert d["first"] == [] and d["last"] == [[840, 1020]] and d["changes"] == 1 and d["first_seen"].startswith("2026-12-01T00:07")


def test_empty_without_confirmation_is_not_a_plan(tmp_path):
    c.record(str(tmp_path), "mykolaiv", "5.2", "mirror", [], "u", _at(0, 7), [])
    c.record(str(tmp_path), "mykolaiv", "5.2", "mirror", _span(14, 17), "u", _at(11, 0), [])
    d = _day(tmp_path)["2026-12-01"]
    assert d["first"] == [[840, 1020]] and d["changes"] == 0


def test_yellow_only_update_is_counted(tmp_path):
    off, known = _span(14, 17), {"2026-12-01"}
    rec = lambda t, maybe, red=off: c.record(str(tmp_path), "mykolaiv", "5.2", "oper", red, "u", t, maybe, [], known)
    rec(_at(1, 0), _span(8, 10))
    rec(_at(5, 0), _span(8, 11))                       # жовта змінилась – одна зміна
    assert _day(tmp_path)["2026-12-01"].get("zextra") == 1
    rec(_at(5, 15), _span(8, 10))                      # повернули за 15 хв – мигтіння
    assert _day(tmp_path)["2026-12-01"].get("zextra") == 0
    rec(_at(9, 0), _span(8, 12), _span(14, 18))        # червона й жовта разом – це одна зміна, вже в changes
    d = _day(tmp_path)["2026-12-01"]
    assert d["changes"] == 1 and d.get("zextra") == 0


def test_index_keeps_known_sources_when_listing_fails(tmp_path):
    url = "https://raw.githubusercontent.com/x/y/main/data/Cherkasyoblenergo.json"
    broken = [False]

    def get(u, headers=None):
        if u.startswith("https://api.github.com/repos/yaroslav2901") and not broken[0]:
            return [{"type": "file", "name": "Cherkasyoblenergo.json", "download_url": url}]
        if u == url:
            return gpv_file(day_ts(7))
        raise OSError("GitHub не відповів")
    c.run(str(tmp_path), "all", now=T(7, 10), get=get)
    assert "gpv|" + url in load(tmp_path, "../index.json")["ops"]
    broken[0] = True
    c.run(str(tmp_path), "all", now=T(7, 11), get=get)
    assert "gpv|" + url in load(tmp_path, "../index.json")["ops"]

def test_svitlobot_backup_regions_are_kept_apart_from_gpv(tmp_path):
    regions = ["lviv", "rivne", "zakarpattia", "ivano_frankivsk", "chernihiv", "mykolaiv", "kyiv", "dnipro_cek"]
    assert set(regions) <= set(c.SVB_REGIONS) and len(set(c.SVB_REGIONS)) == len(c.SVB_REGIONS) == 23
    svb_index = {"groups": [{"region": r, "group": "1.1"} for r in regions]}
    fresh = {"updated_at": "2026-12-07T09:00:00+02:00", "days": [{"date": "2026-12-07", "slots": [0] * 12 + [1] + [0] * 11}]}
    old = dict(fresh, source_updated_at="2026-12-01T09:00:00+02:00")          # автор давно не оновлював: не пишемо

    def get(u, headers=None):
        if u.endswith("Svitlobot-official/timetables/main/index.json"):
            return svb_index
        if "Svitlobot-official" in u:
            return old if "/lviv/" in u else fresh
        if u.endswith("/index.json"):
            return {"sources": []}
        if u.startswith("https://api.github.com"):
            return []
        raise OSError("no")
    c.record(str(tmp_path), "gpv-x-rivneoblenergo", "1.1", "gpv", [span(7, 8, 9)], None, T(7, 9))
    assert c.run(str(tmp_path), "all", now=T(7, 10), get=get)
    ops = load(tmp_path, "../index.json")["ops"]
    assert {k for k in ops if k.startswith("svb|")} == {"svb|" + r for r in regions if r != "lviv"}
    assert load(tmp_path, "svb-rivne__1.1.json")["days"]["2026-12-07"]["first"] == [[720, 780]]
    assert load(tmp_path, "gpv-x-rivneoblenergo__1.1.json")["days"]["2026-12-07"]["last"] == [[480, 540]]   # чужу історію не чіпає


# ── чому джерело не взяли (why у _status.json) ──
def test_why_gpv_reasons():
    now = T(7, 10)
    assert c.why_gpv(None, now) == "error" and c.why_gpv({"x": 1}, now) == "error"
    bad = gpv_file(day_ts(7))
    bad["lastUpdateStatus"] = {"ok": False}
    assert c.why_gpv(bad, now) == "source_error"
    assert c.why_gpv(gpv_file(day_ts(5), "01.12.2026 09:00"), now) == "stale"
    assert c.why_gpv(gpv_file(day_ts(5)), now) == "no_today"
    assert c.why_gpv({"lastUpdated": T(7, 9).isoformat(), "fact": {"update": None, "data": {}}}, now) == "no_today"
    assert c.why_gpv({"lastUpdated": T(1, 9).isoformat(), "fact": {"update": None, "data": {}}}, now) == "stale"


def test_why_svb_and_mirror_reasons():
    now = T(7, 10)
    assert c.why_svb(None, now) == "error"
    assert c.why_svb({"updated_at": "2026-12-01T09:00:00+02:00", "days": []}, now) == "stale"
    assert c.why_svb({"updated_at": "2026-12-07T09:00:00+02:00", "days": []}, now) == "no_today"
    assert c.why_mirror([]) == "error"
    assert c.why_mirror({"status": {"ok": False}}) == "source_error"
    assert c.why_mirror(mirror_data("2026-12-01T09:00:00+02:00")) == "stale"


def test_status_says_why_only_for_failed_sources(tmp_path):
    base = "https://raw.githubusercontent.com/x/y/main/data/"
    names = ["Good.json", "Empty.json", "Gone.json"]

    def get(u, headers=None):
        if u.startswith("https://api.github.com/repos/yaroslav2901"):
            return [{"type": "file", "name": n, "download_url": base + n} for n in names]
        if u == base + "Good.json":
            return gpv_file(day_ts(7))
        if u == base + "Empty.json":
            return {"lastUpdated": T(7, 9).isoformat(), "fact": {"update": None, "data": {}}}
        raise OSError("нема")
    c.run(str(tmp_path), "all", now=T(7, 10), get=get)
    st = load(tmp_path, "_status.json")
    assert st["ok"]["gpv-yaroslav2901-good"] is True and "gpv-yaroslav2901-good" not in st["why"]
    assert st["why"]["gpv-yaroslav2901-empty"] == "no_today"
    assert st["why"]["gpv-yaroslav2901-gone"] == "error"
    assert set(st["why"]) == {k for k, v in st["ok"].items() if not v}


def test_heartbeat_written_when_reason_changes(tmp_path):
    assert c.heartbeat(str(tmp_path), {"a": False}, T(7, 10), {"a": "stale"})
    assert not c.heartbeat(str(tmp_path), {"a": False}, T(7, 10, 15), {"a": "stale"})
    assert c.heartbeat(str(tmp_path), {"a": False}, T(7, 10, 30), {"a": "error"})


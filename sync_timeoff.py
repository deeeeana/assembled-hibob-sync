#!/usr/bin/env python3
"""
Assembled -> HiBob: перенос одобренных отпусков (одностороннее).

Команды:
  dump-updates --since 2026-12-01T00:00:00Z   показать сырой ответ /time_off/updates
  dump-request <id>                           показать сырую заявку Assembled
  dump-people                                 показать сырой ответ /people
  hibob-policies                              показать типы политик HiBob
  run --since 2026-12-01T00:00:00Z [--apply] [--limit N]
                                              синхронизация (без --apply это пробный прогон)

Настройки берутся из переменных окружения (см. .env.example) и mapping.json.
"""
import argparse
import csv
import hashlib
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
ASSEMBLED_BASE = "https://api.assembledhq.com/v0"


def env(name, default=None, required=False):
    value = os.environ.get(name, default)
    if required and not value:
        sys.exit(f"Не задана переменная окружения {name}")
    return value


class Config:
    def __init__(self, need_hibob=True, need_assembled=True):
        self.assembled_key = env("ASSEMBLED_API_KEY", required=need_assembled)
        self.hibob_user = env("HIBOB_SERVICE_USER_ID", required=need_hibob)
        self.hibob_token = env("HIBOB_SERVICE_USER_TOKEN", required=need_hibob)
        self.hibob_base = env("HIBOB_BASE_URL", "https://api.hibob.com/v1").rstrip("/")
        self.skip_approval = env("HIBOB_SKIP_APPROVAL", "true").lower() == "true"
        self.approver = env("HIBOB_APPROVER_ID")
        self.default_tz = env("DEFAULT_TZ", "Europe/Nicosia")
        self.shift_policy = env("SHIFT_POLICY", "Shift")
        self.shift_hours = int(env("SHIFT_HOURS", "8"))
        self.overtime_policy = env("OVERTIME_POLICY", "Overtime")
        _m = env("MIN_END_DATE")  # не переносить заявки, закончившиеся раньше этой даты
        self.min_end_date = datetime.fromisoformat(_m).date() if _m else None
        self.only_email = None  # пилот: переносить заявки только этого сотрудника (--only-email)
        self.full_day_min_h = float(env("FULL_DAY_MIN_HOURS", "7"))
        self.half_min_h = float(env("HALF_DAY_MIN_HOURS", "3"))
        self.half_max_h = float(env("HALF_DAY_MAX_HOURS", "5"))
        self.approved_statuses = {
            s.strip().lower() for s in env("APPROVED_STATUSES", "approved").split(",")
        }
        self.slack_webhook = env("SLACK_WEBHOOK_URL")
        self.state_path = env("STATE_DB", os.path.join(HERE, "state.db"))
        self.review_path = env("REVIEW_CSV", os.path.join(HERE, "review.csv"))
        with open(os.path.join(HERE, "mapping.json"), encoding="utf-8") as f:
            self.types = json.load(f)["types"]


# --------------------------------------------------------------------------- HTTP

class ApiError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def http(method, url, retries=4, **kwargs):
    r = None
    for attempt in range(retries):
        r = requests.request(method, url, timeout=30, **kwargs)
        if r.status_code in (429, 500, 502, 503, 504) and attempt < retries - 1:
            time.sleep(float(r.headers.get("Retry-After", 2 ** attempt)))
            continue
        return r
    return r


def as_list(payload, *keys):
    """Достаёт список объектов из ответа: список, словарь по ключу или словарь id -> объект."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for k in keys:
            if k in payload:
                v = payload[k]
                return list(v.values()) if isinstance(v, dict) else list(v or [])
    raise ApiError(f"в ответе нет ожидаемого ключа {keys}: {str(payload)[:200]}")


# --------------------------------------------------------------------------- Assembled

class Assembled:
    def __init__(self, cfg):
        self.auth = (cfg.assembled_key, "")
        self._people = None
        self._requests_cache = None
        self._full_loaded = False

    def get(self, path, **params):
        r = http("GET", f"{ASSEMBLED_BASE}{path}", auth=self.auth, params=params)
        if not r.ok:
            raise ApiError(f"Assembled GET {path} -> {r.status_code}: {r.text[:300]}")
        return r.json()

    def get_paged(self, path, list_keys, **params):
        """Читает все страницы (в ответе есть total, limit, offset) и возвращает общий список."""
        items, offset = [], 0
        while True:
            data = self.get(path, offset=offset, **params)
            page = as_list(data, *list_keys)
            items.extend(page)
            offset += len(page)
            total = data.get("total") if isinstance(data, dict) else None
            if not page or total is None or offset >= total:
                return items

    def updates(self, since_ts):
        return self.get("/time_off/updates", updated_since=int(since_ts))

    def update_request_ids(self, since_ts):
        ids = []
        for u in self.get_paged("/time_off/updates", ("time_off_updates", "updates"),
                                updated_since=int(since_ts)):
            rid = u.get("time_off_request_id") or u.get("request_id")
            if rid and str(rid) not in ids:
                ids.append(str(rid))
        return ids

    def load_requests(self, since_ts):
        """Заявки, изменённые с момента since_ts. Отдельного запроса «одна заявка» в API нет."""
        self._requests_cache = {}
        self._full_loaded = int(since_ts) <= 1
        self._merge_requests(int(since_ts))
        return self._requests_cache

    def _merge_requests(self, since_ts):
        for x in self.get_paged("/time_off/requests", ("time_off_requests", "requests"),
                                updated_since=since_ts):
            key = x.get("id") or x.get("time_off_request_id")
            if key:
                self._requests_cache[str(key)] = x

    def fetch_request(self, rid):
        if self._requests_cache is None:
            raise ApiError("заявки не загружены: сначала вызовите load_requests(since)")
        rid = str(rid)
        if rid not in self._requests_cache and not self._full_loaded:
            # заявку могли создать раньше окна since, а одобрить внутри него:
            # один раз подгружаем весь список и ищем там
            self._merge_requests(1)
            self._full_loaded = True
        return self._requests_cache.get(rid)

    def people(self):
        if self._people is None:
            self._people = {}
            for p in self.get_paged("/people", ("people",), limit=500, include_deleted="true"):
                for key in (p.get("id"), p.get("agent_id")):  # в заявке agent_id, ищем по обоим
                    if key:
                        self._people[str(key)] = p
        return self._people


# --------------------------------------------------------------------------- HiBob

class HiBob:
    def __init__(self, cfg):
        self.cfg = cfg
        self.auth = (cfg.hibob_user, cfg.hibob_token)
        self._emp_cache = {}

    def _call(self, method, path, **kw):
        r = http(method, f"{self.cfg.hibob_base}{path}", auth=self.auth,
                 headers={"Accept": "application/json"}, **kw)
        if not r.ok:
            raise ApiError(f"HiBob {method} {path} -> {r.status_code}: {r.text[:300]}", r.status_code)
        return r

    def employee_id(self, email):
        if email in self._emp_cache:
            return self._emp_cache[email]
        body = {
            "fields": ["root.id", "root.email"],
            "filters": [{"fieldPath": "root.email", "operator": "equals", "values": [email]}],
        }
        data = self._call("POST", "/people/search", json=body).json()
        emp_id = None
        for e in data.get("employees", []):
            emp_id = e.get("id") or (e.get("root") or {}).get("id")
            if emp_id:
                break
        self._emp_cache[email] = emp_id
        return emp_id

    def employee_calendar_fields(self, email):
        """Запасной путь: (calendarId, siteId) из карточки сотрудника через /people/search."""
        body = {"fields": ["root.id", "payroll.employment.calendarId", "work.siteId"],
                "filters": [{"fieldPath": "root.email", "operator": "equals", "values": [email]}]}
        data = self._call("POST", "/people/search", json=body).json()
        for e in data.get("employees", []):
            def pick(flat, *path):
                if flat in e:
                    return e[flat]
                cur = e
                for k in path:
                    cur = cur.get(k) if isinstance(cur, dict) else None
                return cur
            cal = pick("payroll.employment.calendarId", "payroll", "employment", "calendarId")
            site = pick("work.siteId", "work", "siteId")
            return (str(cal) if cal not in (None, "") else None, str(site) if site not in (None, "") else None)
        return (None, None)

    def employee_ids_bulk(self):
        """Один запрос на всех: {email: employeeId}."""
        body = {"fields": ["root.id", "root.email"]}
        data = self._call("POST", "/people/search", json=body).json()
        out = {}
        for e in data.get("employees", []):
            email = ((e.get("root") or {}).get("email") or e.get("root.email") or e.get("email") or "").strip().lower()
            eid = e.get("id") or (e.get("root") or {}).get("id") or e.get("root.id")
            if email and eid:
                out[email] = str(eid)
        return out

    def whosout(self, date_from, date_to):
        """Заявки (включая ожидающие) за период, кусками по 31 дню."""
        outs, d = [], date_from
        while d < date_to:
            end = min(d + timedelta(days=30), date_to)
            params = {"from": d.isoformat(), "to": end.isoformat(), "includePending": "true",
                      "includeHourly": "true", "includeWorkingRequests": "true", "includePrivate": "true"}
            try:
                data = self._call("GET", "/timeoff/whosout", params=params).json()
            except ApiError as e:
                if e.status not in (400, 403):
                    raise
                print(f"! includePrivate недоступен ({e.status}), приватные политики будут скрыты как Out of office",
                      file=sys.stderr)
                params.pop("includePrivate")
                data = self._call("GET", "/timeoff/whosout", params=params).json()
            outs.extend(data.get("outs", []))
            d = end + timedelta(days=1)
        return outs

    def employees_bulk(self):
        """Один запрос на всех: {email: (calendarId, siteId)}."""
        body = {"fields": ["root.id", "root.email", "payroll.employment.calendarId", "work.siteId"]}
        data = self._call("POST", "/people/search", json=body).json()
        out = {}
        for e in data.get("employees", []):
            def pick(flat, *path):
                if flat in e:
                    return e[flat]
                cur = e
                for k in path:
                    cur = cur.get(k) if isinstance(cur, dict) else None
                return cur
            email = (pick("root.email", "root", "email") or e.get("email") or "").strip().lower()
            cal = pick("payroll.employment.calendarId", "payroll", "employment", "calendarId")
            site = pick("work.siteId", "work", "siteId")
            if email:
                out[email] = (str(cal) if cal not in (None, "") else None,
                              str(site) if site not in (None, "") else None)
        return out

    def employee_calendars(self, emp_ids):
        """{employeeId: calendarId} — эффективный праздничный календарь сотрудника."""
        out = {}
        ids = list(emp_ids)
        for i in range(0, len(ids), 1000):
            cursor = None
            while True:
                body = {"fields": ["/employeeCalendar/employeeId", "/employeeCalendar/calendarId"],
                        "filters": [{"fieldId": "/employeeCalendar/employeeId", "operator": "equals",
                                     "values": ids[i:i + 1000]}],
                        "limit": 1000}
                if cursor:
                    body["cursor"] = cursor
                data = self._call("POST", "/timeoff/calendars/employees/search", json=body).json()
                for it in data.get("items", []):
                    out[str(it.get("/employeeCalendar/employeeId"))] = it.get("/employeeCalendar/calendarId")
                cursor = (data.get("response_metadata") or {}).get("next_cursor")
                if not cursor:
                    break
        return out

    def holidays_by_calendar(self, date_from, date_to):
        """{calendarId: {date: название}} — выходные по праздникам (целый день)."""
        out, cursor = {}, None
        self.holidays_by_site = {}
        while True:
            body = {"filters": [
                        {"fieldId": "/calendarEvent/startDate", "operator": "from", "values": [date_from.isoformat()]},
                        {"fieldId": "/calendarEvent/startDate", "operator": "to", "values": [date_to.isoformat()]}],
                    "limit": 500}
            if cursor:
                body["cursor"] = cursor
            data = self._call("POST", "/timeoff/calendars/events/search", json=body).json()
            for ev in data.get("items", []):
                if ev.get("/calendarEvent/datePortion", "all_day") != "all_day":
                    continue
                if ev.get("/calendarEvent/isWorkingDay") is True:
                    continue
                cal = str(ev.get("/calendarEvent/calendarId"))
                d0 = datetime.fromisoformat(ev["/calendarEvent/startDate"]).date()
                d1 = datetime.fromisoformat(ev.get("/calendarEvent/endDate") or ev["/calendarEvent/startDate"]).date()
                d = d0
                while d <= d1:
                    name = ev.get("/calendarEvent/name") or "holiday"
                    out.setdefault(cal, {})[d] = name
                    site = ev.get("/calendarEvent/siteId")
                    if site is not None:
                        self.holidays_by_site.setdefault(str(site), {})[d] = name
                    d += timedelta(days=1)
            cursor = (data.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return out

    def policy_types(self):
        return self._call("GET", "/timeoff/policy-types").json()

    def build_body(self, policy, seg, description):
        if seg["kind"] == "days":
            body = {
                "requestRangeType": "days",
                "policyType": policy,
                "startDate": seg["start"],
                "startDatePortion": "all_day",
                "endDate": seg["end"],
                "endDatePortion": "all_day",
            }
        else:  # half
            body = {
                "requestRangeType": "portionOnRange",
                "policyType": policy,
                "startDate": seg["date"],
                "endDate": seg["date"],
                "dayPortion": seg["portion"],
            }
        body["description"] = description
        if self.cfg.skip_approval:
            body["skipManagerApproval"] = True
            if self.cfg.approver:
                body["approver"] = self.cfg.approver
        return body

    def create_request(self, emp_id, body):
        r = self._call("POST", f"/timeoff/employees/{emp_id}/requests", json=body)
        try:
            data = r.json()
        except ValueError:
            data = {}
        if isinstance(data, dict):
            return data.get("requestId") or data.get("id") or data.get("timeoffRequestId")
        return None

    def cancel_request(self, emp_id, request_id):
        self._call("DELETE", f"/timeoff/employees/{emp_id}/requests/{request_id}")


# --------------------------------------------------------------------------- состояние

class State:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS links ("
                        "assembled_id TEXT PRIMARY KEY, employee_id TEXT, "
                        "fingerprint TEXT, hibob_ids TEXT, updated_at TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
        self.db.commit()

    def get_link(self, rid):
        row = self.db.execute("SELECT employee_id, fingerprint, hibob_ids FROM links "
                              "WHERE assembled_id=?", (rid,)).fetchone()
        if not row:
            return None
        return {"employee_id": row[0], "fingerprint": row[1], "hibob_ids": json.loads(row[2])}

    def save_link(self, rid, emp_id, fingerprint, hibob_ids):
        self.db.execute("INSERT OR REPLACE INTO links VALUES (?,?,?,?,?)",
                        (rid, emp_id, fingerprint, json.dumps(hibob_ids),
                         datetime.now(timezone.utc).isoformat()))
        self.db.commit()

    def list_links(self, prefix):
        rows = self.db.execute("SELECT assembled_id, employee_id, fingerprint, hibob_ids FROM links "
                               "WHERE assembled_id LIKE ?", (prefix + "%",)).fetchall()
        return [{"id": r[0], "employee_id": r[1], "fingerprint": r[2], "hibob_ids": json.loads(r[3])} for r in rows]

    def delete_link(self, rid):
        self.db.execute("DELETE FROM links WHERE assembled_id=?", (rid,))
        self.db.commit()

    def get_cursor(self):
        row = self.db.execute("SELECT v FROM meta WHERE k='cursor'").fetchone()
        return float(row[0]) if row else None

    def set_cursor(self, ts):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES ('cursor', ?)", (str(ts),))
        self.db.commit()


# --------------------------------------------------------------------------- логика

class NeedsReview(Exception):
    pass


def parse_ts(value, tz):
    if value is None:
        return None
    if isinstance(value, (int, float)) or str(value).isdigit():
        return datetime.fromtimestamp(float(value), tz=timezone.utc).astimezone(tz)
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def normalize(raw, people, cfg):
    """Приводит заявку Assembled к единому виду. Имена полей собраны здесь,
    если в вашем ответе они называются иначе, править нужно только эту функцию."""
    rid = str(raw.get("id") or raw.get("time_off_request_id") or "")
    agent_id = str(raw.get("agent_id") or raw.get("person_id") or "")
    person = people.get(agent_id, {}) if people is not None else {}
    email = str(raw.get("email") or person.get("email") or "").strip().lower()
    tz = ZoneInfo(raw.get("timezone") or person.get("timezone") or cfg.default_tz)
    return {
        "id": rid,
        "email": email,
        "type_id": str(raw.get("activity_type_id") or raw.get("type_id") or ""),
        "status": str(raw.get("status") or "").lower(),
        "start": parse_ts(raw.get("start_time"), tz),
        "end": parse_ts(raw.get("end_time"), tz),
    }


def compute_segments(start, end, cfg):
    """Один день или диапазон -> один сегмент для HiBob. Сомнительное уходит на ручную проверку."""
    if start is None or end is None or end <= start:
        raise NeedsReview("не удалось прочитать даты заявки")
    first = start.date()
    last = (end - timedelta(seconds=1)).date()
    if last > first:
        return [{"kind": "days", "start": first.isoformat(), "end": last.isoformat()}]
    hours = (end - start).total_seconds() / 3600
    if hours >= cfg.full_day_min_h:
        return [{"kind": "days", "start": first.isoformat(), "end": first.isoformat()}]
    if cfg.half_min_h <= hours <= cfg.half_max_h:
        portion = "morning" if start.hour < 12 else "afternoon"
        return [{"kind": "half", "date": first.isoformat(), "portion": portion}]
    raise NeedsReview(f"нестандартная длительность {hours:.2f} ч за {first}")


def fingerprint(email, policy, segments):
    payload = json.dumps([email, policy, segments], sort_keys=True)
    return hashlib.sha1(payload.encode()).hexdigest()


class Context:
    def __init__(self, cfg, assembled, hibob, state):
        self.cfg, self.assembled, self.hibob, self.state = cfg, assembled, hibob, state


def report_review(ctx, rid, email, reason):
    print(f"  ! НА ПРОВЕРКУ: {rid} {email}: {reason}")
    if os.path.exists(ctx.cfg.review_path):   # не дублируем уже записанную причину
        with open(ctx.cfg.review_path, newline="", encoding="utf-8") as f:
            for row in csv.reader(f):
                if len(row) >= 4 and row[1] == rid and row[3] == reason:
                    return
    new_file = not os.path.exists(ctx.cfg.review_path)
    with open(ctx.cfg.review_path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["time", "assembled_request_id", "email", "reason"])
        w.writerow([datetime.now().isoformat(timespec="seconds"), rid, email, reason])
    if ctx.cfg.slack_webhook:
        try:
            requests.post(ctx.cfg.slack_webhook, timeout=10, json={
                "text": f"Assembled -> HiBob: нужна ручная проверка заявки {rid} ({email}): {reason}"})
        except requests.RequestException:
            pass


def cancel_link(ctx, rid, link, apply):
    for hid in link["hibob_ids"]:
        if hid is None:
            print(f"  ! для {rid} неизвестен id заявки в HiBob, отмените вручную")
            continue
        print(f"  - отмена в HiBob: {hid}")
        if apply:
            ctx.hibob.cancel_request(link["employee_id"], hid)


def reconcile(ctx, rid, apply):
    cfg = ctx.cfg
    raw = ctx.assembled.fetch_request(rid)
    link = ctx.state.get_link(rid)

    if raw is None:
        if link:
            # не отменяем автоматически: отсутствие в списке не доказывает, что заявку удалили
            report_review(ctx, rid, "", "заявка связана с HiBob, но не найдена в списке Assembled")
            return "на проверку"
        return "пропуск (заявка не найдена)"

    req = normalize(raw, ctx.assembled.people(), cfg)
    mapped = cfg.types.get(req["type_id"])
    if not mapped:
        return "пропуск (тип не переносим)"

    if req["status"] not in cfg.approved_statuses:
        if link:
            cancel_link(ctx, rid, link, apply)
            if apply:
                ctx.state.delete_link(rid)
            return "отменено (в Assembled уже не одобрена)"
        return f"пропуск (статус: {req['status'] or 'нет'})"

    if cfg.min_end_date and req["end"] and (req["end"] - timedelta(seconds=1)).date() < cfg.min_end_date:
        return f"пропуск (закончилась раньше {cfg.min_end_date})"

    if not req["email"]:
        report_review(ctx, rid, "", "не найден email сотрудника в Assembled")
        return "на проверку"
    if cfg.only_email and req["email"] != cfg.only_email:
        return "пропуск (пилот: другой сотрудник)"

    if apply or ctx.cfg.hibob_user:
        emp_id = ctx.hibob.employee_id(req["email"])
    else:
        emp_id = "(поиск в HiBob пропущен: ключи не заданы)"  # только пробный прогон
    if not emp_id:
        report_review(ctx, rid, req["email"], "сотрудник не найден в HiBob")
        return "на проверку"

    try:
        segments = compute_segments(req["start"], req["end"], cfg)
    except NeedsReview as e:
        report_review(ctx, rid, req["email"], str(e))
        return "на проверку"

    policy = mapped["hibob_policy_type"]
    fp = fingerprint(req["email"], policy, segments)
    if link and link["fingerprint"] == fp:
        return "без изменений"

    if link:
        cancel_link(ctx, rid, link, apply)
        if apply:
            ctx.state.save_link(rid, emp_id, "", [])

    created = []
    for seg in segments:
        body = ctx.hibob.build_body(policy, seg, f"Assembled #{rid}")
        print(f"  + создание в HiBob ({req['email']}): {json.dumps(body, ensure_ascii=False)}")
        if apply:
            try:
                hid = ctx.hibob.create_request(emp_id, body)
            except ApiError as e:
                if e.status and 400 <= e.status < 500 and e.status not in (401, 403, 429):
                    if "conflicted" in str(e):
                        # пересечение с уже существующей заявкой в HiBob: создаём только новое,
                        # чужие заявки не трогаем. Запоминаем, чтобы не повторять попытку каждый раз.
                        ctx.state.save_link(rid, emp_id, fp, created)
                        return "пропуск (уже есть в HiBob)"
                    if "zeroDurationRequestOnBankHoliday" in str(e):
                        # HiBob не принимает заявку нулевой длительности на праздничный день.
                        # Не теряем её молча: один раз в review.csv, связь сохраняем, чтобы не дублировать.
                        report_review(ctx, rid, req["email"],
                                      "День праздничный в HiBob (нулевая длительность): API не создаёт "
                                      "такую заявку, внести вручную")
                        ctx.state.save_link(rid, emp_id, fp, created)
                        return "на проверку (праздник в HiBob)"
                    # прочие 4xx (например, не хватает баланса): на ручную проверку.
                    # Ошибки доступа и лимитов (401, 403, 429) остаются ошибками.
                    report_review(ctx, rid, req["email"], f"HiBob отклонил заявку: {e}")
                    return "на проверку (HiBob отклонил)"
                raise
            if hid is None:
                print("  ! HiBob не вернул id заявки: запомните её вручную, автоотмена для неё невозможна")
            created.append(hid)
    if apply:
        ctx.state.save_link(rid, emp_id, fp, created)
    return "обновлено" if link else "создано"


def run_sync(ctx, since_ts, apply, limit=None):
    started = time.time()
    ids = ctx.assembled.update_request_ids(since_ts)
    ctx.assembled.load_requests(since_ts)
    if limit:
        ids = ids[:limit]
    print(f"Изменённых заявок: {len(ids)} ({'ПРИМЕНЕНИЕ' if apply else 'пробный прогон'})")
    errors = 0
    for rid in ids:
        print(f"- заявка {rid}")
        try:
            print(f"  = {reconcile(ctx, rid, apply)}")
        except (ApiError, requests.RequestException) as e:
            errors += 1
            print(f"  ! ОШИБКА: {e}")
    partial = bool(limit or ctx.cfg.only_email)
    if apply and not partial:
        if errors == 0:
            ctx.state.set_cursor(started - 120)  # небольшое перекрытие: повторная обработка безопасна
        else:
            print(f"Ошибок: {errors}. Курсор не сдвинут, в следующий раз всё повторится.")
    elif apply and partial:
        print("Задан --limit или --only-email: курсор не сдвигается.")
    return errors


# --------------------------------------------------------------------------- CLI

def parse_since(text):
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


# Типы активностей Assembled, которые НЕ считаются работой (отсутствия, перерывы, овертайм: он идёт отдельным потоком).
NON_WORK_TYPES = {
    "7fb4234c-5496-4201-ae96-544779bd42d1",  # Vacation
    "48a4bad8-bbb1-413c-9c3e-88b3587e96db",  # Sickleave
    "1e4b1233-1426-49cb-94aa-0bc7a1558995",  # Comp. for Weekend Work
    "ba64ed21-f763-486f-8087-263cc217b036",  # Comp. for Bank Holiday
    "5f43faa0-ea42-4028-9f71-99bf6e520d36",  # Bank Holiday -- OFF
    "01daf040-7cc7-44c5-b342-c3e69d3c4441",  # Childcare leave
    "f122fcb7-9312-4cb6-b216-cd8e3898125a",  # bereavement leave
    "28267850-700d-48db-ad51-e0a6cf4d91e7",  # unavailable
    "904ee3c1-2090-4ab5-a18a-1234017bad45",  # Doctors appointment
    "016b34e0-86ac-46cd-9e2b-76beb19a7360",  # On Demand
    "3ef79f6d-4007-4cdb-894f-f2a16dd1fc06",  # Overtime
    "76aefbd8-b369-4461-b578-f1aea40ff576",  # OT- All in Active
    "8b6f0411-09eb-44ef-94c6-06e9d45524a2",  # Lunch
    "db3a7c75-ac71-4cb2-858d-550df7c9b8db",  # Break
}


def seconds_by_day(intervals, tz, window_start, window_end):
    """Секунды по локальным дням. Пересекающиеся интервалы считаются один раз."""
    ivs = sorted((max(a, window_start), min(b, window_end)) for a, b in intervals)
    merged = []
    for a, b in ivs:
        if a >= b:
            continue
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    per_day = {}
    for a, b in merged:
        cur = a
        while cur < b:
            d = datetime.fromtimestamp(cur, tz).date()
            nxt = datetime.combine(d + timedelta(days=1), datetime.min.time(), tz).timestamp()
            end = min(b, nxt)
            per_day[d] = per_day.get(d, 0) + (end - cur)
            cur = end
    return per_day


def available_by_day(states, tz, window_start, window_end, work_states):
    """Секунды в рабочих статусах по локальным дням (факт, по agent states)."""
    return seconds_by_day([(x["start_time"], x["end_time"]) for x in states
                           if x.get("state") in work_states], tz, window_start, window_end)


def scheduled_work_by_day(activities, tz, window_start, window_end):
    """Секунды рабочих активностей в расписании по локальным дням."""
    return seconds_by_day([(x["start_time"], x["end_time"]) for x in activities
                           if x.get("type_id") not in NON_WORK_TYPES], tz, window_start, window_end)


def fetch_activities(a, agent_id, t0, t1):
    data = a.get("/activities", start_time=int(t0), end_time=int(t1), agents=agent_id)
    acts = data.get("activities", {}) if isinstance(data, dict) else {}
    return list(acts.values()) if isinstance(acts, dict) else list(acts)


def fetch_states(a, agent_id, t0, t1):
    out, offset = [], 0
    while True:
        data = a.get(f"/agents/states/{agent_id}", start_time=int(t0), end_time=int(t1), offset=offset)
        page = data.get("agent_states", []) if isinstance(data, dict) else []
        out.extend(page)
        offset += len(page)
        total = data.get("total") if isinstance(data, dict) else None
        if not page or total is None or offset >= total:
            return out


def shift_rows(cfg, date_from, date_to, min_hours, work_states, only_email=None, debug=False,
               source="schedule", holidays=True):
    """Список (email, date, day_type, hours): кто работал в выходной (сб/вс) или праздник (по календарю HiBob)."""
    a = Assembled(cfg)
    hb = HiBob(cfg) if holidays else None
    per_person = []
    seen = set()
    for person in a.people().values():
        aid = person.get("agent_id")
        if not aid or aid in seen:
            continue
        seen.add(aid)
        email = (person.get("email") or "").strip().lower()
        if only_email and email != only_email:
            continue
        tz = ZoneInfo(person.get("timezone") or cfg.default_tz)
        t0 = datetime.combine(date_from, datetime.min.time(), tz).timestamp()
        t1 = datetime.combine(date_to, datetime.min.time(), tz).timestamp()
        try:
            if source == "schedule":
                days_map = scheduled_work_by_day(fetch_activities(a, aid, t0, t1), tz, t0, t1)
            else:
                states = fetch_states(a, aid, t0, t1)
                days_map = available_by_day(states, tz, t0, t1, work_states)
        except ApiError as e:
            print(f"! {email}: {e}", file=sys.stderr)
            continue
        per_person.append((email, days_map))

    hol, hol_site, emp_cal = {}, {}, {}   # emp_cal: email -> (calendarId, siteId)
    if hb:
        try:
            hol = hb.holidays_by_calendar(date_from, date_to - timedelta(days=1))
            hol_site = hb.holidays_by_site
            emp_cal = hb.employees_bulk()
        except ApiError as e:
            print(f"! праздники HiBob недоступны, считаю только выходные: {e}", file=sys.stderr)
            hol, hol_site, emp_cal = {}, {}, {}

    rows = []
    for email, days_map in per_person:
        cal_id, site_id = emp_cal.get(email, (None, None))
        if cal_id:
            holidays_of = hol.get(str(cal_id), {})
        elif site_id:
            holidays_of = hol_site.get(str(site_id), {})
        else:
            holidays_of = {}
        for day, secs in sorted(days_map.items()):
            if secs < min_hours * 3600:
                continue
            if day in holidays_of:
                rows.append((email, day.isoformat(), "праздник: " + holidays_of[day].replace(",", " "), round(secs / 3600, 1)))
            elif day.weekday() >= 5:
                rows.append((email, day.isoformat(), "суббота" if day.weekday() == 5 else "воскресенье",
                             round(secs / 3600, 1)))
    return rows


def shift_report(*args, **kwargs):
    print("email,date,day_type,hours_worked")
    for r in shift_rows(*args, **kwargs):
        print(",".join(str(x) for x in r))


def config_error(e):
    """Отказ из-за настроек политики в HiBob (не назначена, не принимает часы и т.п.): повторим позже."""
    t = str(e).lower()
    return "does_not_exist" in t or "notallowed" in t


def day_en(day_type):
    """Описание для HiBob всегда на английском."""
    if day_type.startswith("праздник: "):
        return "public holiday: " + day_type[len("праздник: "):]
    return {"суббота": "Saturday", "воскресенье": "Sunday"}.get(day_type, day_type)


def shift_sync(cfg, date_from, date_to, min_hours, only_email, apply):
    """Создаёт в HiBob заявки Shift (1 день) за выходные/праздничные дни, когда сотрудник работал."""
    ctx = Context(cfg, Assembled(cfg), HiBob(cfg), State(cfg.state_path))
    rows = shift_rows(cfg, date_from, date_to, min_hours, set(), only_email, source="schedule", holidays=True)
    counts = {"создано": 0, "без изменений": 0, "пропуск": 0, "на проверку": 0, "ОШИБКА": 0}
    for email, day, day_type, hours in rows:
        key = f"shift:{email}:{day}"
        if ctx.state.get_link(key):
            counts["без изменений"] += 1
            continue
        try:
            emp_id = ctx.hibob.employee_id(email)
        except ApiError as e:
            print(f"! {email}: {e}")
            counts["ОШИБКА"] += 1
            continue
        if not emp_id:
            report_review(ctx, key, email, "сотрудник не найден в HiBob по email")
            counts["на проверку"] += 1
            continue
        # политика Shift в HiBob измеряется в часах: одна смена = SHIFT_HOURS часов (по умолчанию 8)
        body = {"requestRangeType": "hours", "policyType": cfg.shift_policy,
                "startDate": day, "endDate": day,
                "hours": cfg.shift_hours, "minutes": 0,
                "description": f"Assembled shift {day} ({day_en(day_type)})"}
        if cfg.skip_approval:
            body["skipManagerApproval"] = True
            if cfg.approver:
                body["approver"] = cfg.approver
        print(f"+ {email} {day} {day_type}: {json.dumps(body, ensure_ascii=False)}")
        if not apply:
            counts["создано"] += 1
            continue
        try:
            hid = ctx.hibob.create_request(emp_id, body)
        except ApiError as e:
            if e.status and 400 <= e.status < 500 and e.status not in (401, 403, 429):
                if "conflicted" in str(e):
                    print(f"  = пропуск (в HiBob на этот день уже есть другая заявка): {email} {day}")
                    print(f"    ответ HiBob: {str(e)[:400]}")
                    ctx.state.save_link(key, emp_id, "shift-h", [])
                    counts["пропуск"] += 1
                    continue
                report_review(ctx, key, email, f"HiBob отклонил Shift: {e}"[:200])
                if not config_error(e):   # политика не назначена: повторим, когда её назначат
                    ctx.state.save_link(key, emp_id, "shift-h", [])
                counts["на проверку"] += 1
                continue
            print(f"! {email} {day}: {e}")
            counts["ОШИБКА"] += 1
            continue
        ctx.state.save_link(key, emp_id, "shift-h", [hid])
        counts["создано"] += 1
    print("\n= " + " / ".join(f"{k} {v}" for k, v in counts.items()))
    return counts["ОШИБКА"] > 0

OVERTIME_TYPES = {
    "3ef79f6d-4007-4cdb-894f-f2a16dd1fc06",  # Overtime
    "76aefbd8-b369-4461-b578-f1aea40ff576",  # OT- All in Active
}


def overtime_rows(cfg, date_from, date_to, only_email=None):
    """Список (email, date, minutes): овертайм из расписания Assembled, сумма за локальный день."""
    a = Assembled(cfg)
    rows, seen = [], set()
    for person in a.people().values():
        aid = person.get("agent_id")
        if not aid or aid in seen:
            continue
        seen.add(aid)
        email = (person.get("email") or "").strip().lower()
        if only_email and email != only_email:
            continue
        tz = ZoneInfo(person.get("timezone") or cfg.default_tz)
        t0 = datetime.combine(date_from, datetime.min.time(), tz).timestamp()
        t1 = datetime.combine(date_to, datetime.min.time(), tz).timestamp()
        try:
            acts = fetch_activities(a, aid, t0, t1)
        except ApiError as e:
            print(f"! {email}: {e}", file=sys.stderr)
            continue
        ivs = [(x["start_time"], x["end_time"]) for x in acts if x.get("type_id") in OVERTIME_TYPES]
        for day, secs in sorted(seconds_by_day(ivs, tz, t0, t1).items()):
            minutes = int(round(secs / 60))
            if minutes > 0:
                rows.append((email, day.isoformat(), minutes))
    return rows


def overtime_report(*args, **kwargs):
    print("email,date,minutes")
    for r in overtime_rows(*args, **kwargs):
        print(",".join(str(x) for x in r))


def overtime_sync(cfg, date_from, date_to, only_email, apply):
    """Овертайм как взятый отпуск в HiBob: одна заявка Overtime на день, в часах и минутах."""
    ctx = Context(cfg, Assembled(cfg), HiBob(cfg), State(cfg.state_path))
    counts = {"создано": 0, "обновлено": 0, "без изменений": 0, "пропуск": 0, "на проверку": 0, "ОШИБКА": 0}
    for email, day, minutes in overtime_rows(cfg, date_from, date_to, only_email):
        key = f"overtime:{email}:{day}"
        fp = str(minutes)
        link = ctx.state.get_link(key)
        if link and link["fingerprint"] == fp:
            counts["без изменений"] += 1
            continue
        try:
            emp_id = ctx.hibob.employee_id(email)
        except ApiError as e:
            print(f"! {email}: {e}")
            counts["ОШИБКА"] += 1
            continue
        if not emp_id:
            report_review(ctx, key, email, "сотрудник не найден в HiBob по email")
            counts["на проверку"] += 1
            continue
        body = {"requestRangeType": "hours", "policyType": cfg.overtime_policy,
                "startDate": day, "endDate": day, "hours": minutes // 60, "minutes": minutes % 60,
                "description": f"Assembled overtime {day} ({minutes} min)"}
        if cfg.skip_approval:
            body["skipManagerApproval"] = True
            if cfg.approver:
                body["approver"] = cfg.approver
        verb = "обновлено" if link and link["hibob_ids"] else "создано"
        print(f"+ {email} {day} {minutes} мин ({verb}): {json.dumps(body, ensure_ascii=False)}")
        if not apply:
            counts[verb] += 1
            continue
        try:
            if link:
                cancel_link(ctx, key, link, True)   # овертайм за день изменился: старую заявку заменяем новой
            hid = ctx.hibob.create_request(emp_id, body)
        except ApiError as e:
            if e.status and 400 <= e.status < 500 and e.status not in (401, 403, 429):
                if "conflicted" in str(e):
                    print(f"  = пропуск (в HiBob на этот день уже есть другая заявка): {email} {day} {minutes} мин")
                    print(f"    ответ HiBob: {str(e)[:400]}")
                    ctx.state.save_link(key, emp_id, fp, [])
                    counts["пропуск"] += 1
                    continue
                report_review(ctx, key, email, f"HiBob отклонил Overtime: {e}"[:200])
                if not config_error(e):   # политика не назначена: повторим, когда её назначат
                    ctx.state.save_link(key, emp_id, fp, [])
                counts["на проверку"] += 1
                continue
            print(f"! {email} {day}: {e}")
            counts["ОШИБКА"] += 1
            continue
        ctx.state.save_link(key, emp_id, fp, [hid])
        counts[verb] += 1
    print("\n= " + " / ".join(f"{k} {v}" for k, v in counts.items()))
    return counts["ОШИБКА"] > 0


def shift_migrate(cfg, only_email, apply):
    """Старые смены (заявки на целые дни, созданные скриптом) отменяет в HiBob, чтобы пересоздать их в часах.
    Заявки, внесённые вручную, не трогает: берём только те, что есть в state.db."""
    state = State(cfg.state_path)
    hb = HiBob(cfg) if apply else None
    old = [l for l in state.list_links("shift:") if l["fingerprint"] == "shift" and l["hibob_ids"]]
    skipped = [l for l in state.list_links("shift:") if not l["hibob_ids"]]
    skipped += [l for l in state.list_links("overtime:") if not l["hibob_ids"]]
    done = failed = 0
    for l in old:
        email = l["id"].split(":")[1]
        if only_email and email != only_email:
            continue
        link_ok = True
        for hid in l["hibob_ids"]:
            print(f"- отмена старой смены {l['id']} (заявка HiBob {hid})")
            if not apply:
                continue
            try:
                hb.cancel_request(l["employee_id"], hid)
            except ApiError as e:
                if e.status == 404:
                    print("    уже отсутствует в HiBob")
                else:
                    print(f"! {l['id']}: {e}")
                    link_ok = False
        if apply and link_ok:
            state.delete_link(l["id"])
        elif apply:
            failed += 1
        done += 1
    # дни, пропущенные из-за конфликта, пробуем снова после миграции
    retry = [l for l in skipped if not only_email or l["id"].split(":")[1] == only_email]
    if apply:
        for l in retry:
            state.delete_link(l["id"])
    print(f"\n= старых смен к отмене: {done} / сброшено пропущенных для повторной попытки: {len(retry)} / ошибок: {failed}")
    return failed > 0


def shift_replace_old(cfg, date_from, date_to, min_hours, only_email, apply):
    """Заменяет старые смены (политика SHIFT_OLD_POLICY, целые дни) на новые в часах.
    Отменяются только заявки на один день, совпадающий с днём, когда по расписанию Assembled
    сотрудник работал в выходной или праздник. Остальные заявки не трогаются."""
    old_name = env("SHIFT_OLD_POLICY", "Shift (old)")
    ctx = Context(cfg, Assembled(cfg), HiBob(cfg), State(cfg.state_path))
    rows = shift_rows(cfg, date_from, date_to, min_hours, set(), only_email, source="schedule", holidays=True)
    ids = ctx.hibob.employee_ids_bulk()
    outs = ctx.hibob.whosout(date_from, date_to - timedelta(days=1))
    by_emp = {}
    for o in outs:
        if (o.get("policyTypeDisplayName") or o.get("policyType")) == old_name:
            by_emp.setdefault(str(o.get("employeeId")), []).append(o)
    worked = {}
    for email, day, day_type, hours in rows:
        worked.setdefault(email, set()).add(day)
    todo, review, seen = [], 0, set()
    for email, days_set in worked.items():
        eid = ids.get(email)
        for o in by_emp.get(eid, []):
            start = o.get("startDate") or o.get("date")
            end = o.get("endDate") or start
            rid = o.get("requestId")
            if not start or rid in seen:
                continue
            d0, d1 = datetime.fromisoformat(start).date(), datetime.fromisoformat(end).date()
            span = [(d0 + timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]
            hit = [d for d in span if d in days_set]
            if not hit:
                continue
            seen.add(rid)
            if len(hit) == len(span):
                todo.append((email, span, rid, eid))
            else:
                review += 1
                print(f"! {email}: старая смена {rid} ({start}..{end}), по расписанию Assembled работал только {hit}: не трогаю")
    done = failed = 0
    for email, span, rid, eid in todo:
        print(f"- отмена {old_name}: {email} {span[0]}..{span[-1]} (заявка {rid})")
        if not apply:
            continue
        try:
            ctx.hibob.cancel_request(eid, rid)
        except ApiError as e:
            if e.status != 404:
                print(f"! {email} {span[0]}: {e}")
                failed += 1
                continue
        for day in span:
            for prefix in ("shift", "overtime"):
                link = ctx.state.get_link(f"{prefix}:{email}:{day}")
                if link and not link["hibob_ids"]:
                    ctx.state.delete_link(f"{prefix}:{email}:{day}")
        done += 1
    print(f"\n= к отмене: {len(todo)} / отменено: {done} / частично подтверждённых не тронуто: {review} / ошибок: {failed}")
    return failed > 0


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("dump-updates"); s.add_argument("--since", required=True)
    s = sub.add_parser("dump-request"); s.add_argument("id")
    s.add_argument("--since", default="2026-01-01T00:00:00Z",
                   help="заявки, изменённые с этой даты (по умолчанию с начала 2026)")
    sub.add_parser("dump-people")
    sub.add_parser("dump-activity-types", help="названия типов активностей (id -> название)")
    s = sub.add_parser("dump-activities", help="расписание (смены) за период, не больше 62 дней")
    s.add_argument("--from", dest="date_from", required=True, help="YYYY-MM-DD")
    s.add_argument("--to", dest="date_to", required=True, help="YYYY-MM-DD (не включая)")
    s.add_argument("--agent", help="agent_id одного сотрудника (по желанию)")
    s = sub.add_parser("dump-states", help="проба: фактические статусы сотрудника (agent states)")
    s.add_argument("--agent", required=True, help="agent_id сотрудника")
    s.add_argument("--from", dest="date_from", required=True, help="YYYY-MM-DD")
    s.add_argument("--to", dest="date_to", required=True, help="YYYY-MM-DD (не включая)")
    s = sub.add_parser("shift-report", help="отчёт: кто работал в выходные (без записи в HiBob)")
    s.add_argument("--from", dest="date_from", required=True, help="YYYY-MM-DD")
    s.add_argument("--to", dest="date_to", required=True, help="YYYY-MM-DD (не включая)")
    s.add_argument("--min-hours", type=float, default=4.0, help="сколько часов в рабочем статусе считать сменой")
    s.add_argument("--states", default="Available", help="рабочие статусы через запятую")
    s.add_argument("--only-email", help="только один сотрудник")
    s.add_argument("--debug", action="store_true", help="(не используется)")
    s.add_argument("--no-holidays", action="store_true", help="не запрашивать праздники из HiBob, только сб/вс")
    s.add_argument("--source", choices=["schedule", "states"], default="schedule",
                   help="откуда брать работу: schedule = расписание (по умолчанию), states = фактические статусы")
    s = sub.add_parser("shift-sync", help="создать в HiBob Shift за работу в выходные/праздники")
    s.add_argument("--from", dest="date_from", help="YYYY-MM-DD (по умолчанию: сегодня минус --days-back)")
    s.add_argument("--to", dest="date_to", help="YYYY-MM-DD, не включая (по умолчанию: сегодня)")
    s.add_argument("--days-back", type=int, default=14)
    s.add_argument("--min-hours", type=float, default=4.0)
    s.add_argument("--only-email", help="пилот: только один сотрудник")
    s.add_argument("--apply", action="store_true", help="реально писать в HiBob")
    s = sub.add_parser("shift-migrate", help="отменить старые смены на целые дни, чтобы пересоздать их в часах")
    s.add_argument("--only-email")
    s.add_argument("--apply", action="store_true", help="реально отменять в HiBob")
    s = sub.add_parser("shift-replace-old", help="отменить старые смены на целые дни (политика Shift (old)) за дни работы по Assembled")
    s.add_argument("--from", dest="date_from", required=True)
    s.add_argument("--to", dest="date_to", required=True, help="не включая")
    s.add_argument("--min-hours", type=float, default=4.0)
    s.add_argument("--only-email")
    s.add_argument("--apply", action="store_true")
    s = sub.add_parser("hibob-whosout-check", help="что HiBob отдаёт по заявкам за период (диагностика)")
    s.add_argument("--from", dest="date_from", required=True)
    s.add_argument("--to", dest="date_to", required=True)
    s.add_argument("--email", help="показать заявки одного сотрудника")
    s = sub.add_parser("overtime-report", help="овертайм из Assembled по дням, без записи в HiBob")
    s.add_argument("--from", dest="date_from", required=True, help="YYYY-MM-DD")
    s.add_argument("--to", dest="date_to", required=True, help="YYYY-MM-DD, не включая")
    s.add_argument("--only-email")
    s = sub.add_parser("overtime-sync", help="создать в HiBob заявки Overtime (в минутах)")
    s.add_argument("--from", dest="date_from")
    s.add_argument("--to", dest="date_to")
    s.add_argument("--days-back", type=int, default=14)
    s.add_argument("--only-email")
    s.add_argument("--apply", action="store_true", help="реально писать в HiBob")
    s = sub.add_parser("hibob-holidays-check", help="проверка доступа к праздничным календарям HiBob")
    s.add_argument("--email", required=True, help="рабочий email любого сотрудника")
    sub.add_parser("hibob-policies")
    s = sub.add_parser("run")
    s.add_argument("--since", help="с какой даты брать изменения (нужно при первом запуске)")
    s.add_argument("--apply", action="store_true", help="реально писать в HiBob")
    s.add_argument("--limit", type=int, help="обработать не больше N заявок")
    s.add_argument("--min-end-date", help="не переносить заявки, закончившиеся раньше этой даты, YYYY-MM-DD")
    s.add_argument("--only-email", help="пилот: переносить заявки только этого сотрудника (рабочий email)")
    args = p.parse_args()

    if args.cmd == "hibob-policies":
        cfg = Config(need_assembled=False)
        print(json.dumps(HiBob(cfg).policy_types(), indent=2, ensure_ascii=False))
        return
    if args.cmd == "hibob-holidays-check":
        hb = HiBob(Config(need_assembled=False))
        emp = hb.employee_id(args.email.strip().lower())
        print("employee_id:", emp)
        try:
            print("\n0) календарь и площадка из карточки сотрудника:", hb.employee_calendar_fields(args.email.strip().lower()))
        except ApiError as e:
            print("\n0) карточка сотрудника:", e)
        for title, path, body in (
            ("1) календарь сотрудника", "/timeoff/calendars/employees/search",
             {"filters": [{"fieldId": "/employeeCalendar/employeeId", "operator": "equals", "values": [str(emp)]}]}),
            ("2) праздники за декабрь", "/timeoff/calendars/events/search",
             {"filters": [{"fieldId": "/calendarEvent/startDate", "operator": "from", "values": ["2026-12-01"]},
                          {"fieldId": "/calendarEvent/startDate", "operator": "to", "values": ["2026-12-31"]}],
              "limit": 5}),
        ):
            r = http("POST", f"{hb.cfg.hibob_base}{path}", auth=hb.auth,
                     headers={"Accept": "application/json"}, json=body)
            print(f"\n{title}: HTTP {r.status_code}")
            print(r.text[:600])
        return
    if args.cmd == "dump-activity-types":
        a = Assembled(Config(need_hibob=False))
        data = a.get("/activity_types")
        items = data.get("activity_types", data) if isinstance(data, dict) else data
        items = items.values() if isinstance(items, dict) else items
        for t in items:
            print(t.get("id"), "|", t.get("name"))
        return
    if args.cmd == "shift-replace-old":
        cfg = Config()
        sys.exit(1 if shift_replace_old(cfg, datetime.fromisoformat(args.date_from).date(),
                                        datetime.fromisoformat(args.date_to).date(), args.min_hours,
                                        args.only_email.strip().lower() if args.only_email else None, args.apply) else 0)
    if args.cmd == "hibob-whosout-check":
        hb = HiBob(Config(need_assembled=False))
        outs = hb.whosout(datetime.fromisoformat(args.date_from).date(), datetime.fromisoformat(args.date_to).date())
        names = {}
        for o in outs:
            k = (o.get("policyTypeDisplayName"), o.get("policyType"), o.get("type"))
            names[k] = names.get(k, 0) + 1
        print("всего заявок:", len(outs))
        for k, v in sorted(names.items(), key=lambda x: -x[1]):
            print(v, k)
        if args.email:
            eid = hb.employee_ids_bulk().get(args.email.strip().lower())
            print("\nemployeeId:", eid)
            for o in outs:
                if str(o.get("employeeId")) == str(eid):
                    print(json.dumps(o, ensure_ascii=False))
        return
    if args.cmd == "shift-migrate":
        cfg = Config(need_assembled=False)
        sys.exit(1 if shift_migrate(cfg, args.only_email.strip().lower() if args.only_email else None, args.apply) else 0)
    if args.cmd == "overtime-report":
        overtime_report(Config(need_hibob=False), datetime.fromisoformat(args.date_from).date(),
                        datetime.fromisoformat(args.date_to).date(),
                        args.only_email.strip().lower() if args.only_email else None)
        return
    if args.cmd == "overtime-sync":
        cfg = Config()
        today = datetime.now(ZoneInfo(cfg.default_tz)).date()
        d_to = datetime.fromisoformat(args.date_to).date() if args.date_to else today
        d_from = datetime.fromisoformat(args.date_from).date() if args.date_from else d_to - timedelta(days=args.days_back)
        sys.exit(1 if overtime_sync(cfg, d_from, d_to,
                                    args.only_email.strip().lower() if args.only_email else None, args.apply) else 0)
    if args.cmd == "shift-sync":
        cfg = Config()
        today = datetime.now(ZoneInfo(cfg.default_tz)).date()
        d_to = datetime.fromisoformat(args.date_to).date() if args.date_to else today
        d_from = datetime.fromisoformat(args.date_from).date() if args.date_from else d_to - timedelta(days=args.days_back)
        sys.exit(1 if shift_sync(cfg, d_from, d_to, args.min_hours,
                                 args.only_email.strip().lower() if args.only_email else None, args.apply) else 0)
    if args.cmd == "shift-report":
        cfg = Config(need_hibob=not args.no_holidays)
        shift_report(cfg, datetime.fromisoformat(args.date_from).date(),
                     datetime.fromisoformat(args.date_to).date(), args.min_hours,
                     {x.strip() for x in args.states.split(",")},
                     args.only_email.strip().lower() if args.only_email else None, args.debug, args.source, not args.no_holidays)
        return
    if args.cmd in ("dump-activities", "dump-states"):
        cfg = Config(need_hibob=False)
        a = Assembled(cfg)
        t0 = parse_since(args.date_from + "T00:00:00Z")
        t1 = parse_since(args.date_to + "T00:00:00Z")
        if args.cmd == "dump-activities":
            params = {"start_time": int(t0), "end_time": int(t1)}
            if args.agent:
                params["agents"] = args.agent
            out = a.get("/activities", **params)
        else:
            out = a.get(f"/agents/states/{args.agent}", start_time=int(t0), end_time=int(t1))
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return
    if args.cmd in ("dump-updates", "dump-request", "dump-people"):
        cfg = Config(need_hibob=False)
        a = Assembled(cfg)
        if args.cmd == "dump-updates":
            out = a.updates(parse_since(args.since))
        elif args.cmd == "dump-request":
            a.load_requests(parse_since(args.since))
            out = a.fetch_request(args.id)
        else:
            out = a.get("/people")
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return

    cfg = Config(need_hibob=args.apply)  # для пробного прогона ключи HiBob не обязательны
    if args.min_end_date:
        cfg.min_end_date = datetime.fromisoformat(args.min_end_date).date()
    if args.only_email:
        cfg.only_email = args.only_email.strip().lower()
    ctx = Context(cfg, Assembled(cfg), HiBob(cfg), State(cfg.state_path))
    since = ctx.state.get_cursor()
    if args.since:
        since = parse_since(args.since)
    if since is None:
        sys.exit("Первый запуск: укажите --since, например --since 2026-12-01T00:00:00Z")
    sys.exit(1 if run_sync(ctx, since, args.apply, args.limit) else 0)


if __name__ == "__main__":
    main()

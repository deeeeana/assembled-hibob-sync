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


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("dump-updates"); s.add_argument("--since", required=True)
    s = sub.add_parser("dump-request"); s.add_argument("id")
    s.add_argument("--since", default="2026-01-01T00:00:00Z",
                   help="заявки, изменённые с этой даты (по умолчанию с начала 2026)")
    sub.add_parser("dump-people")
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

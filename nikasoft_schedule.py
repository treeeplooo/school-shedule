#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Парсер расписания школы НИКА-Софт (raspisanie.nikasoft.ru).

Что делает:
  1. Берёт актуальный файл данных вида <id>_<числа>.js:
       - либо локальный путь через --file,
       - либо скачивает по check-эндпоинту школы:
           GET https://raspisanie.nikasoft.ru/check/<school>.html  -> "<id>_<timestamp>.js"
           GET https://raspisanie.nikasoft.ru/static/public/<id>.js -> var NIKA={...}
  2. Достаёт JSON из "var NIKA = {...}".
  3. Выбирает расписание для класса (по умолчанию 9а = "036") на нужный день:
       - по умолчанию "сегодня", но с учётом Europe/Moscow:
         после 15:00 или в воскресенье — следующий учебный день (пн-сб);
       - либо явная дата --date YYYY-MM-DD.
  4. Учитывает деление на подгруппы (массивы s/t/r) и накладывает замены
     из CLASS_EXCHANGE: отмена "s":"F" — урок пропускается (или помечается),
     замена — подставляются новые предмет/кабинет/учитель.
  5. Пишет schedule.json: дата, день недели и строки вида
       "1. 08:00-08:40 | Алгебра (каб. 204)".

Запуск:
  python -I nikasoft_schedule.py [--school 43205143] [--class 9а]
         [--date 2026-12-12] [--file path/to/data.js] [--out schedule.json]
         [--show-cancelled]

Безопасность: загруженные из сети файлы — непроверенные данные; скрипт
читает их как данные (json.loads из извлечённого текста), ничего не
выполняет, пути к файлам передаются аргументами.
"""

import argparse
import json
import re
import sys
import urllib.request
from datetime import date, datetime, timedelta

try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo("Europe/Moscow")
except Exception:  # pragma: no cover - запасной вариант
    import time as _time
    _TZ = _time.tzinfo if hasattr(_time, "tzinfo") else None


BASE_URL = "https://raspisanie.nikasoft.ru"
DEFAULT_SCHOOL = "43205143"   # МАОУ СОШ № 40 (Новороссийск)
DEFAULT_CLASS = "9а"           # в данных: "036":"9а"


# --------------------------------------------------------------------------- #
# Сетевые операции
# --------------------------------------------------------------------------- #
def http_get_text(url: str, timeout: int = 30) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "nikasoft-schedule-parser/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    # Файл заявлен как javascript; пробуем utf-8, при сбое - windows-1251 (кириллица)
    for enc in ("utf-8", "cp1251"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def resolve_data_url(school: str) -> str:
    """По id школы получаем актуальный URL файла данных через check-эндпоинт."""
    check_url = f"{BASE_URL}/check/{school}.html"
    body = http_get_text(check_url).strip()
    if not re.fullmatch(r"[0-9]+_[0-9]+\.js", body):
        raise RuntimeError(f"Неожиданный ответ check-эндпоинта {check_url}: {body!r}")
    return f"{BASE_URL}/static/public/{body}"


def fetch_data(school: str) -> str:
    return http_get_text(resolve_data_url(school))


# --------------------------------------------------------------------------- #
# Извлечение NIKA из "var NIKA = {...}"
# --------------------------------------------------------------------------- #
def extract_nika(text: str) -> str:
    m = re.search(r"var\s+NIKA\s*=\s*", text)
    if not m:
        raise ValueError("Не найден 'var NIKA =' в файле данных")
    # С балансом скобок, не путая с {}, { и [ ] внутри строк
    i = m.end()
    n = len(text)
    depth = 0
    in_str = False
    esc = False
    while i < n:
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch in "{[":
                depth += 1
            elif ch in "}]":
                depth -= 1
                if depth == 0:
                    return text[m.end():i + 1]
        i += 1
    raise ValueError("Не удалось найти закрывающую скобку объекта NIKA")


def parse_nika(text: str) -> dict:
    return json.loads(extract_nika(text))


def to_map(raw):
    """Нормализует {id: имя} или [[id, имя], ...] в {id: имя}."""
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, list):
        out = {}
        for item in raw:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                out[str(item[0])] = item[1]
            elif isinstance(item, dict) and "id" in item:
                out[str(item["id"])] = item.get("name", item["id"])
            else:
                out[str(item[0])] = item[0]
        return out
    return {}


# --------------------------------------------------------------------------- #
# Утилиты
# --------------------------------------------------------------------------- #
def pad_time(s: str) -> str:
    """'8:00' -> '08:00'"""
    hh, mm = s.split(":")
    return f"{int(hh):02d}:{int(mm):02d}"


def parse_rus_date(s: str) -> date:
    d, m, y = s.split(".")
    return date(int(y), int(m), int(d))


def fmt_rus_date(d: date) -> str:
    return d.strftime("%d.%m.%Y")


# --------------------------------------------------------------------------- #
# Логика выбора дня и данных
# --------------------------------------------------------------------------- #
def next_study_day(d: date, periods, weekday_names) -> date:
    """Ближайший день >= d, входящий в какой-либо период и рабочий (пн-сб)."""
    # периоды: {"месяц": {"b": "ДД.ММ.ГГГГ", "e": "ДД.ММ.ГГГГ"}}
    ranges = []
    for per in periods.values():
        b = parse_rus_date(per["b"])
        e = parse_rus_date(per["e"])
        ranges.append((b, e))
    cur = d
    guard = 0
    while guard < 366:
        if cur.weekday() < 6:  # пн..сб
            for b, e in ranges:
                if b <= cur <= e:
                    return cur
        cur += timedelta(days=1)
        guard += 1
    return d  # ничего не нашли - вернуть исходную дату как есть


def pick_day(today: date, now: datetime, periods) -> date:
    """Если дата не задана явно: после 15:00 мск или в воскресенье -> завтра."""
    if now.hour >= 15 or now.weekday() == 6:
        target = today + timedelta(days=1)
    else:
        target = today
    return next_study_day(target, periods, None)


# --------------------------------------------------------------------------- #
# Сборка расписания класса на дату
# --------------------------------------------------------------------------- #
def lesson_key(day_1based: int, slot: int) -> str:
    """'101' — первая цифра день (1=пн), остальные — номер урока."""
    return f"{day_1based}{slot:02d}"


def build_day_schedule(nika: dict, class_id: str, day: date):
    """Возвращает список строк вида 'N. HH:MM-HH:MM | Предмет (каб. №)'."""
    classes = nika.get("CLASSES", {})
    subjects = to_map(nika.get("SUBJECTS"))
    rooms = to_map(nika.get("ROOMS"))
    times = nika.get("LESSON_TIMES", {})
    day_names = nika.get("DAY_NAMES", ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"])

    class_name = classes.get(class_id, class_id)
    month_key = f"{day.month:02d}"
    sched = nika.get("CLASS_SCHEDULE", {}).get(month_key, {}).get(class_id, {})
    exch = nika.get("CLASS_EXCHANGE", {}).get(class_id, {}).get(fmt_rus_date(day), {})

    day_1based = day.weekday() + 1  # 1=пн..6=сб; воскресенья в расписании нет

    lines = []
    for slot in sorted({int(k) % 100 for k in sched.keys()}):
        key = lesson_key(day_1based, slot)
        lesson = sched.get(key)
        if not lesson:
            continue
        t_start, t_end = times.get(str(slot), ("?", "?"))
        base_title = f"{slot}. {pad_time(t_start)}–{pad_time(t_end)}"

        # --- замена на дату ---
        repl = exch.get(str(slot))

        def as_rows(entry):
            """Раскладывает запись урока (s/t/g/r) на строки с учётом подгрупп."""
            s = entry.get("s") if isinstance(entry, dict) else None
            t = entry.get("t") if isinstance(entry, dict) else None
            r = entry.get("r") if isinstance(entry, dict) else None
            groups = entry.get("g") if isinstance(entry, dict) else None
            if isinstance(s, str) and s == "F":  # отмена
                return None
            if isinstance(s, list) and all(isinstance(x, list) for x in s):
                # редко: список списков — берём первый
                s = s[0] if s else []
                t = t[0] if t else []
                r = r[0] if r else []
            s = s if isinstance(s, list) else ([s] if s else [])
            t = t if isinstance(t, list) else ([t] if t else [])
            r = r if isinstance(r, list) else ([r] if r else [])
            rows = []
            n = max(len(s), len(t), len(r))
            for i in range(n):
                subj = subjects.get(s[i], s[i]) if i < len(s) else ""
                rm = rooms.get(r[i], r[i]) if i < len(r) else ""
                grp = ""
                if groups and n > 1:
                    grp = f" (подгр. {groups[i]})" if i < len(groups) else f" (подгр. {i + 1})"
                if not subj:  # частичная замена: для этой подгруппы занятия нет
                    subj = "(отменено)"
                rows.append((subj, rm, grp))
            return rows

        if repl is not None and isinstance(repl, dict):
            rows = as_rows(repl)
            if rows is None:
                # отменён: пропускаем или помечаем
                continue
            lines.extend(
                f"{base_title} | {subj}{grp}" + (f" (каб. {rm})" if rm else "")
                for subj, rm, grp in rows
            )
            continue

        # --- обычное расписание ---
        rows = as_rows(lesson)
        if rows is None:
            continue
        lines.extend(
            f"{base_title} | {subj}{grp}" + (f" (каб. {rm})" if rm else "")
            for subj, rm, grp in rows
        )

    return lines, class_name


def main():
    ap = argparse.ArgumentParser(description="Парсер расписания НИКА-Софт")
    ap.add_argument("--school", default=DEFAULT_SCHOOL, help="id школы (для check-эндпоинта)")
    ap.add_argument("--class", dest="class_id", default=DEFAULT_CLASS,
                    help="класс (по умолчанию 9а)")
    ap.add_argument("--date", default=None, help="дата YYYY-MM-DD (по умолчанию: авто по Москве)")
    ap.add_argument("--file", default=None, help="локальный файл данных вместо скачивания")
    ap.add_argument("--out", default="schedule.json", help="путь к выходному файлу")
    ap.add_argument("--show-cancelled", action="store_true",
                    help="помечать отменённые уроки строкой (отменён) вместо пропуска")
    args = ap.parse_args()

    # --- загрузка данных ---
    if args.file:
        with open(args.file, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        print(f"[*] Данные из локального файла: {args.file}", file=sys.stderr)
    else:
        print(f"[*] Резолв файла данных школы {args.school}...", file=sys.stderr)
        text = fetch_data(args.school)
        print(f"[*] Файл: {resolve_data_url(args.school)}", file=sys.stderr)

    nika = parse_nika(text)

    # --- класс ---
    classes = nika.get("CLASSES", {})
    class_id = args.class_id
    if class_id not in classes:
        # пользователь мог указать имя ("9а") вместо id ("036")
        for cid, cname in classes.items():
            if cname.strip().lower() == class_id.strip().lower():
                class_id = cid
                break
        else:
            sys.exit(f"Класс '{args.class_id}' не найден. Доступные: "
                     + ", ".join(f"{k}={v}" for k, v in classes.items()))
    class_name = classes[class_id]
    print(f"[*] Класс: {class_name} (id {class_id})", file=sys.stderr)

    # --- день ---
    periods = nika.get("PERIODS", {})
    if args.date:
        day = datetime.strptime(args.date, "%Y-%m-%d").date()
    else:
        now = datetime.now(_TZ)
        today = now.date()
        day = pick_day(today, now, periods)
    print(f"[*] Дата: {day.isoformat()} ({nika.get('DAY_NAMES', ['?']*7)[day.weekday()]})", file=sys.stderr)

    lines, class_name = build_day_schedule(nika, class_id, day)

    result = {
        "school": nika.get("SCHOOL_NAME", ""),
        "city": nika.get("CITY_NAME", ""),
        "class": class_name,
        "date": day.isoformat(),
        "weekday": nika.get("DAY_NAMES", ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"])[day.weekday()],
        "schedule": lines,
    }

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"[*] Сохранено: {args.out}", file=sys.stderr)


if __name__ == "__main__":
    main()

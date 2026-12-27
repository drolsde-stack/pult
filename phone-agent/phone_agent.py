#!/usr/bin/env python3
"""Агент оптимизации Android-телефона через ADB.

Режимы:
  python phone_agent.py diagnose   - только чтение, ничего не меняет; пишет отчёт report.md
  python phone_agent.py optimize   - предлагает изменения, каждое только после ответа «да»
  python phone_agent.py undo       - откатывает изменения из журнала undo.json

Нужен только Python 3.8+ и adb (Android SDK Platform-Tools от Google).
Скрипт не собирает IMEI, серийный номер, аккаунты, контакты и сообщения.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPORT = os.path.join(HERE, "report.md")
UNDO = os.path.join(HERE, "undo.json")
ADB = os.environ.get("ADB") or shutil.which("adb") or "adb"
SERIAL = None

# Разрешения, на которые стоит посмотреть ради приватности (стандартные имена Android).
SENSITIVE = {
    "android.permission.ACCESS_FINE_LOCATION": "точная геолокация",
    "android.permission.ACCESS_BACKGROUND_LOCATION": "геолокация в фоне",
    "android.permission.CAMERA": "камера",
    "android.permission.RECORD_AUDIO": "микрофон",
    "android.permission.READ_CONTACTS": "контакты",
    "android.permission.READ_SMS": "чтение SMS",
    "android.permission.READ_CALL_LOG": "журнал звонков",
    "android.permission.BODY_SENSORS": "датчики тела",
}
ANIM_KEYS = ["window_animation_scale", "transition_animation_scale", "animator_duration_scale"]


# ---------- ADB ----------
def adb(*args, check=False, timeout=120):
    cmd = [ADB] + (["-s", SERIAL] if SERIAL else []) + list(args)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace")
    except FileNotFoundError:
        sys.exit("Не найден adb. Установи Android SDK Platform-Tools (см. README.md) "
                 "или укажи путь: переменная окружения ADB.")
    except subprocess.TimeoutExpired:
        return ""
    if check and r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip())
    return r.stdout.strip()


def sh(cmd, **kw):
    return adb("shell", cmd, **kw)


def pick_device():
    global SERIAL
    out = adb("devices")
    devs = [l.split("\t") for l in out.splitlines()[1:] if "\t" in l]
    if not devs:
        sys.exit("Телефон не найден. Подключи кабель, включи «Отладка по USB» и разреши "
                 "отладку в окне на телефоне.")
    unauth = [d for d in devs if d[1] == "unauthorized"]
    ok = [d for d in devs if d[1] == "device"]
    if not ok and unauth:
        sys.exit("Телефон не разрешил отладку. Разблокируй экран и нажми «Разрешить» в окне "
                 "«Разрешить отладку по USB?», затем запусти скрипт снова.")
    if len(ok) > 1:
        print("Подключено несколько устройств:")
        for i, d in enumerate(ok, 1):
            print(f"  {i}. {d[0]}")
        n = input("Номер устройства: ").strip()
        SERIAL = ok[int(n) - 1][0] if n.isdigit() and 0 < int(n) <= len(ok) else sys.exit("Отмена.")
    else:
        SERIAL = ok[0][0]


# ---------- Сбор данных (только чтение) ----------
def prop(name):
    return sh(f"getprop {name}")


def device_info():
    i = {
        "Производитель": prop("ro.product.manufacturer"),
        "Модель": prop("ro.product.marketname") or prop("ro.product.model"),
        "Android": prop("ro.build.version.release"),
        "SDK": prop("ro.build.version.sdk"),
        "Патч безопасности": prop("ro.build.version.security_patch"),
    }
    miui = prop("ro.miui.ui.version.name")
    hyper = prop("ro.mi.os.version.name")
    inc = prop("ro.build.version.incremental")
    if hyper:
        i["HyperOS"] = f"{hyper} ({inc})"
    elif miui:
        i["MIUI"] = f"{miui} ({inc})"
    return i


def sdk():
    try:
        return int(prop("ro.build.version.sdk"))
    except ValueError:
        return 0


def storage():
    out = sh("df -k /data")
    lines = out.splitlines()
    if len(lines) < 2:
        return None
    p = lines[-1].split()
    try:
        total, used, free = int(p[1]), int(p[2]), int(p[3])
    except (ValueError, IndexError):
        return None
    return {"всего_гб": total / 1048576, "занято_гб": used / 1048576, "свободно_гб": free / 1048576}


def battery():
    out = sh("dumpsys battery")
    b = {}
    for k in ("level", "health", "temperature", "status"):
        m = re.search(rf"^\s*{k}:\s*(\S+)", out, re.M)
        if m:
            b[k] = m.group(1)
    health = {"1": "неизвестно", "2": "хорошее", "3": "перегрев", "4": "износ (dead)",
              "5": "перенапряжение", "6": "ошибка", "7": "холодно"}
    res = {}
    if "level" in b:
        res["Заряд"] = b["level"] + " %"
    if "health" in b:
        res["Состояние (по данным системы)"] = health.get(b["health"], b["health"])
    if "temperature" in b and b["temperature"].lstrip("-").isdigit():
        res["Температура"] = f"{int(b['temperature']) / 10:.1f} °C"
    cyc = sh("cat /sys/class/power_supply/battery/cycle_count 2>/dev/null")
    if cyc.isdigit():
        res["Циклов заряда"] = cyc
    return res


def memory():
    out = sh("cat /proc/meminfo")
    m = dict(re.findall(r"^(\w+):\s+(\d+)", out, re.M))
    try:
        return {"ОЗУ всего": f"{int(m['MemTotal']) / 1048576:.1f} ГБ",
                "ОЗУ доступно": f"{int(m['MemAvailable']) / 1048576:.1f} ГБ"}
    except KeyError:
        return {}


def user_apps():
    out = sh("pm list packages -3")
    return sorted(l[8:] for l in out.splitlines() if l.startswith("package:"))


def disabled_apps():
    out = sh("pm list packages -d")
    return sorted(l[8:] for l in out.splitlines() if l.startswith("package:"))


def app_sizes():
    """Размеры приложений из dumpsys diskstats (Android 8+). Возвращает {pkg: (app, data, cache)} в байтах."""
    out = sh("dumpsys diskstats")
    def arr(name):
        m = re.search(rf"{name}:\s*\[(.*?)\]", out, re.S)
        return [x.strip().strip('"') for x in m.group(1).split(",")] if m else []
    names, a, d, c = arr("Package Names"), arr("App Sizes"), arr("App Data Sizes"), arr("Cache Sizes")
    res = {}
    for i, n in enumerate(names):
        try:
            res[n] = (int(a[i]), int(d[i]), int(c[i]))
        except (IndexError, ValueError):
            pass
    return res


def granted_sensitive(pkg):
    out = sh(f"dumpsys package {pkg}")
    got = []
    for perm, label in SENSITIVE.items():
        if re.search(re.escape(perm) + r": granted=true", out):
            got.append((perm, label))
    return got


def secure_list(key):
    v = sh(f"settings get secure {key}")
    if not v or v == "null":
        return []
    return [x.split("/")[0] for x in v.split(":") if x]


def device_admins():
    out = sh("dumpsys device_policy")
    return sorted(set(re.findall(r"admin=ComponentInfo\{([^/}]+)", out)))


def anim_scales():
    return {k: sh(f"settings get global {k}") for k in ANIM_KEYS}


def bg_restricted(pkg):
    return "ignore" in sh(f"cmd appops get {pkg} RUN_ANY_IN_BACKGROUND")


def gb(x):
    return f"{x / 1e9:.2f} ГБ" if x >= 1e8 else f"{x / 1e6:.0f} МБ"


# ---------- Отчёт ----------
def collect(verbose=True):
    say = print if verbose else (lambda *a, **k: None)
    say("Собираю данные (только чтение)...")
    data = {"info": device_info(), "storage": storage(), "battery": battery(), "memory": memory()}
    apps = user_apps()
    data["apps"] = apps
    data["disabled"] = disabled_apps()
    say(f"  приложений, установленных тобой: {len(apps)}")
    data["sizes"] = app_sizes()
    say("  проверяю разрешения приложений...")
    data["perms"] = {}
    for n, p in enumerate(apps, 1):
        g = granted_sensitive(p)
        if g:
            data["perms"][p] = g
        if verbose and n % 20 == 0:
            say(f"    {n}/{len(apps)}")
    data["accessibility"] = secure_list("enabled_accessibility_services")
    data["notif"] = secure_list("enabled_notification_listeners")
    data["admins"] = device_admins()
    data["anim"] = anim_scales()
    return data


def write_report(d):
    L = ["# Отчёт о телефоне", "", f"Собран: {time.strftime('%Y-%m-%d %H:%M')}. "
         "Серийный номер, IMEI, аккаунты и личные данные не собирались.", ""]
    L += ["## Устройство"] + [f"- {k}: {v}" for k, v in d["info"].items() if v] + [""]
    s = d["storage"]
    if s:
        pct = s["свободно_гб"] / s["всего_гб"] * 100 if s["всего_гб"] else 0
        L += ["## Память (хранилище)",
              f"- Всего {s['всего_гб']:.1f} ГБ, занято {s['занято_гб']:.1f} ГБ, "
              f"свободно {s['свободно_гб']:.1f} ГБ ({pct:.0f} %)", ""]
    L += ["## Батарея"] + [f"- {k}: {v}" for k, v in d["battery"].items()] + [""]
    L += ["## ОЗУ"] + [f"- {k}: {v}" for k, v in d["memory"].items()] + [""]
    sizes = d["sizes"]
    if sizes:
        top = sorted(sizes.items(), key=lambda kv: -sum(kv[1]))[:15]
        L += ["## Самые большие приложения", "", "| Приложение | Всего | Данные | Кэш |", "|---|---|---|---|"]
        L += [f"| {p} | {gb(sum(v))} | {gb(v[1])} | {gb(v[2])} |" for p, v in top]
        total_cache = sum(v[2] for v in sizes.values())
        L += ["", f"Кэш всех приложений: {gb(total_cache)}", ""]
    L += ["## Приватность и безопасность", ""]
    L += ["### Спецвозможности (могут видеть экран и нажимать за тебя)"]
    L += [f"- {x}" for x in d["accessibility"]] or ["- нет"]
    L += ["", "### Доступ к уведомлениям (могут читать уведомления, в т.ч. коды из SMS)"]
    L += [f"- {x}" for x in d["notif"]] or ["- нет"]
    L += ["", "### Администраторы устройства"]
    L += [f"- {x}" for x in d["admins"]] or ["- нет"]
    L += ["", "### Твои приложения с чувствительными разрешениями"]
    if d["perms"]:
        L += [f"- {p}: {', '.join(l for _, l in g)}" for p, g in sorted(d["perms"].items())]
    else:
        L += ["- нет"]
    L += ["", "## Скорость", "- Масштаб анимаций: " + ", ".join(f"{k}={v}" for k, v in d["anim"].items()), ""]
    L += ["## Установленные тобой приложения", ""] + [f"- {p}" for p in d["apps"]]
    if d["disabled"]:
        L += ["", "## Отключённые приложения", ""] + [f"- {p}" for p in d["disabled"]]
    L += ["", "---", "Этот отчёт можно вставить в Claude (Пульт → «Оптимизация телефона») "
          "и попросить разобрать. Перед отправкой просмотри его сам."]
    with open(REPORT, "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")
    return REPORT


# ---------- Изменения: только с подтверждением, с журналом отката ----------
def load_undo():
    try:
        with open(UNDO, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def save_undo(entries):
    with open(UNDO, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=1)


def ask(question):
    while True:
        a = input(f"{question} [да/нет]: ").strip().lower()
        if a in ("да", "д", "y", "yes"):
            return True
        if a in ("нет", "н", "n", "no", ""):
            return False


def apply(title, do_cmds, undo_cmds, why, risk):
    """Показывает, что будет сделано, ждёт «да», выполняет и пишет откат в журнал."""
    print("\n" + "=" * 60)
    print(title)
    print(f"  Зачем: {why}")
    print(f"  Риск:  {risk}")
    print("  Команды:")
    for c in do_cmds:
        print(f"    adb shell {c}")
    if undo_cmds:
        print("  Откат (сохранится в undo.json):")
        for c in undo_cmds:
            print(f"    adb shell {c}")
    if not ask("Выполнить?"):
        print("  Пропущено.")
        return False
    for c in do_cmds:
        out = sh(c)
        if out and re.search(r"(?i)exception|error|denied|not allowed", out):
            print(f"  Не получилось: {out[:300]}")
            if "SecurityException" in out or "denied" in out.lower():
                print("  На Xiaomi для этого часто нужен ещё переключатель «Отладка по USB "
                      "(настройки безопасности)» в «Для разработчиков».")
            return False
    if undo_cmds:
        u = load_undo()
        u.append({"when": time.strftime("%Y-%m-%d %H:%M"), "title": title, "undo": undo_cmds})
        save_undo(u)
    print("  Готово.")
    return True


def choose(items, label):
    """Выбор нескольких пунктов по номерам."""
    for i, (k, desc) in enumerate(items, 1):
        print(f"  {i}. {k}  {desc}")
    s = input(f"{label} (номера через запятую, Enter = ничего): ").strip()
    res = []
    for part in re.split(r"[,\s]+", s):
        if part.isdigit() and 0 < int(part) <= len(items):
            res.append(items[int(part) - 1][0])
    return res


def optimize(d):
    print("\nРежим изменений. Ничего не меняется без твоего «да». "
          "Системные приложения не трогаются.")

    # 1. Скорость: анимации
    cur = d["anim"]
    if any(v not in ("0.5", "0.5f") for v in cur.values()):
        undo = [f"settings put global {k} {v if v not in ('', 'null') else '1.0'}" for k, v in cur.items()]
        apply("Скорость: анимации 0.5x (интерфейс кажется быстрее)",
              [f"settings put global {k} 0.5" for k in ANIM_KEYS], undo,
              "анимации короче в 2 раза; это тот же пункт, что в «Для разработчиков».",
              "низкий; на производительность железа не влияет, только на ощущение.")

    # 2. Память: кэш
    sizes = d["sizes"]
    cache = sum(v[2] for v in sizes.values()) if sizes else 0
    apply(f"Память: очистить кэш всех приложений (сейчас около {gb(cache)})" if cache
          else "Память: очистить кэш всех приложений",
          ["pm trim-caches 9999G"], [],
          "кэш — временные файлы, приложения создадут их снова.",
          "низкий; приложения первый раз откроются чуть медленнее. Отката нет и он не нужен.")

    apps = d["apps"]
    # 3. Батарея: ограничить работу в фоне
    if apps and sdk() >= 28:
        print("\nБатарея: можно запретить приложениям работать в фоне. "
              "Не выбирай мессенджеры, будильники, банки и всё, от чего ждёшь уведомлений.")
        cand = [(p, "(уже ограничено)" if bg_restricted(p) else "") for p in apps]
        cand = [c for c in cand if not c[1]]
        for p in choose(cand, "Ограничить фон"):
            apply(f"Ограничить фон: {p}",
                  [f"cmd appops set {p} RUN_ANY_IN_BACKGROUND ignore"],
                  [f"cmd appops set {p} RUN_ANY_IN_BACKGROUND allow"],
                  "приложение не будет работать, когда ты им не пользуешься.",
                  "могут перестать приходить уведомления от него.")

    # 4. Приватность: отозвать разрешения
    perms = d["perms"]
    if perms:
        print("\nПриватность: приложения с чувствительными разрешениями.")
        items = [(f"{p} → {lab}", (p, perm)) for p, g in sorted(perms.items()) for perm, lab in g]
        chosen = choose([(k, "") for k, _ in items], "Отозвать")
        lookup = dict(items)
        for k in chosen:
            p, perm = lookup[k]
            apply(f"Отозвать разрешение: {k}", [f"pm revoke {p} {perm}"], [f"pm grant {p} {perm}"],
                  "приложение потеряет этот доступ; при необходимости спросит снова.",
                  "функция, которой нужен этот доступ, перестанет работать.")

    # 5. Память/батарея: отключить ненужные приложения (обратимо, только свои)
    if apps:
        print("\nОтключить приложения, которыми не пользуешься (обратимо: данные остаются, "
              "иконка исчезает). Предлагаются только приложения, установленные тобой.")
        big = sorted(apps, key=lambda p: -sum(sizes.get(p, (0, 0, 0))))
        cand = [(p, gb(sum(sizes[p])) if p in sizes else "") for p in big]
        for p in choose(cand, "Отключить"):
            apply(f"Отключить приложение: {p}", [f"pm disable-user --user 0 {p}"],
                  [f"pm enable {p}"],
                  "не будет запускаться и тратить батарею.",
                  "пропадут его уведомления и функции до включения обратно.")

    print("\nЕсли нужно что-то вернуть: python phone_agent.py undo")
    print("Подозрительные пункты (спецвозможности, доступ к уведомлениям, администраторы) "
          "скрипт не меняет: проверь их в отчёте и разбери с Claude.")


def undo():
    entries = load_undo()
    if not entries:
        print("Журнал отката пуст.")
        return
    for i, e in enumerate(entries, 1):
        print(f"  {i}. [{e['when']}] {e['title']}")
    s = input("Что откатить? (номера через запятую, «все», Enter = ничего): ").strip().lower()
    idx = list(range(len(entries))) if s == "все" else \
        [int(x) - 1 for x in re.split(r"[,\s]+", s) if x.isdigit() and 0 < int(x) <= len(entries)]
    keep = []
    for i, e in enumerate(entries):
        if i in idx:
            print(f"Откат: {e['title']}")
            for c in e["undo"]:
                print(f"  adb shell {c}")
            if ask("Выполнить откат?"):
                for c in e["undo"]:
                    sh(c)
                print("  Готово.")
                continue
        keep.append(e)
    save_undo(keep)


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "diagnose"
    if mode not in ("diagnose", "optimize", "undo"):
        print(__doc__)
        sys.exit(1)
    pick_device()
    if mode == "undo":
        return undo()
    d = collect()
    path = write_report(d)
    print(f"\nОтчёт: {path}")
    if mode == "optimize":
        optimize(d)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nОстановлено.")

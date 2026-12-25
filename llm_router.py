# -*- coding: utf-8 -*-
r"""llm_router.py — ЕДИНЫЙ автономный AI-роутер дома (класс Г, программа №20).

Наследник stand_gateway.py (логика перенесена, оригинал — в _pre\). Вход один:
HTTP-порт из settings (11510): OpenAI-совместимый /v1/models, /v1/chat/completions;
Ollama-совместимый /api/tags, /api/chat, /api/generate, /api/version, /api/ps;
управление: /gateway/status. Файловый API — llm_router_api.py + адаптер.

МЕНЕДЖЕР ПАМЯТИ (Mutual Exclusion, одна тяжёлая модель на дом):
 - запрос к Strata -> выгрузить активную модель Ollama (keep_alive=0, сверка /api/ps),
   затем загрузить Strata (живой control-порт из [47831, 8791], ждать VRAM), BelowNormal;
 - запрос к Ollama/llama.cpp -> погасить Strata (control-порт, engine/stop или native
   unload), ждать освобождения VRAM, потом работать с Ollama/llama-server.
Новый провайдер = одна строка в settings (type: ollama|openai, cloud, auto_start).

СТОП: файл ROUTER_STOP рядом с программой или api-команда model_switch(apply) без — нет.
Запуск: python -X utf8 llm_router.py
"""
import datetime
import json
import os
import re
import psutil
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS_PATH = os.path.join(HERE, "settings", "settings.json")
STOP_FILE = os.path.join(HERE, "ROUTER_STOP")
CNW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
LOCK = threading.Lock()

# 09.12.2026 (B7): лёгкий потокобезопасный TTL-кэш для дорогих опросов.
# Витрина и /v1/models не должны каждые 4 с дёргать облачные/локальные бэкенды.
_CACHE = {}
_CACHE_LOCK = threading.Lock()

# Мягкий необязательный мост в home_log (D:\AI\tools\agent). Нет модуля — работаем локально.
try:
    _HL_PATH = r"D:\AI\tools\agent"
    if os.path.isdir(_HL_PATH) and _HL_PATH not in sys.path:
        sys.path.insert(0, _HL_PATH)
    import home_log as _HL  # noqa: E402
except ImportError:
    _HL = None
except Exception:  # noqa: BLE001
    _HL = None


def _home_level(line):
    s = str(line or "").lower()
    if any(x in s for x in ("error", "err:", "fail", "failed", "отказ", "ошиб")):
        return "ERROR"
    if any(x in s for x in ("warn", "retry", "ретра", "предупр", "timeout")):
        return "WARN"
    return "INFO"


def _home_req(self, method, path):
    try:
        rid = self.headers.get("X-Run-Id") or _HL.new_run_id()
        _HL.set_run_id(rid)
        self._home_run_id = rid
        _HL.emit("LLM", "INFO", "llm_router", "request", "%s %s" % (method, path),
                 run_id=rid, method=method, path=path)
    except Exception:  # noqa: BLE001
        pass


def _cached(key, ttl, factory):
    now = time.time()
    with _CACHE_LOCK:
        ent = _CACHE.get(key)
        if ent and now - ent[0] < ttl:
            return ent[1]
    val = factory()
    with _CACHE_LOCK:
        _CACHE[key] = (time.time(), val)
    return val

def _invalidate(*keys):
    with _CACHE_LOCK:
        for k in keys:
            _CACHE.pop(k, None)

_DLOG = os.path.join("D:", os.sep, "AI", "log")
LOG_DIR = os.path.join(_DLOG, "llm_router") if os.path.isdir(_DLOG) else os.path.join(HERE, "log")

def log(line):
    s = "[%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"), line)
    try:
        if _HL is not None:
            _HL.emit("LLM", _home_level(line), "llm_router", "log", line)
    except Exception:  # noqa: BLE001
        pass
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, "llm_router.log"), "a", encoding="utf-8") as fh:
            fh.write(s + "\n")
    except OSError as exc:
        if _HL is not None:
            _HL.emit("LLM", "ERROR", "llm_router", "log", "journal append: %s" % exc)
    try:
        print(s, flush=True)
    except Exception:  # noqa: BLE001
        pass

def load_settings():
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8-sig") as fh:
            return json.load(fh)
    except Exception as exc:  # noqa: BLE001
        log(f"settings error: {exc}")
        return {"error": str(exc)}

S = load_settings()
if "error" in S:
    log("using default settings due to error")
    S = {
        "port": 11510,
        "bind_host": "127.0.0.1",
        "providers": {},
        "default_provider": "ollama",
        "control_ports": [47831, 8791],
        "vram_wait_mib": 1600,
        "ollama_base": "http://127.0.0.1:11434",
    }
PORT = int(S.get("port", 11510))

def _auto_rotate_logs(max_days=7, max_mb=10):
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        cutoff = time.time() - max_days * 86400
        active = os.path.join(LOG_DIR, "llm_router.log")
        for name in os.listdir(LOG_DIR):
            if not name.endswith((".log", ".txt")):
                continue
            path = os.path.join(LOG_DIR, name)
            try:
                if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except OSError:
                continue
        try:
            if os.path.isfile(active) and os.path.getsize(active) > max_mb * 1024 * 1024:
                os.replace(active, os.path.join(LOG_DIR, "llm_router.old"))
        except OSError:
            pass
    except Exception:  # noqa: BLE001
        pass

STATS_PATH = os.path.join(HERE, "stats.json")

_STATS_LOCK = threading.Lock()

def _stats_update(mutator):
    """Атомарно прочитать stats.json, применить mutator(st), записать обратно."""
    with _STATS_LOCK:
        try:
            st = json.load(open(STATS_PATH, encoding="utf-8")) if os.path.isfile(STATS_PATH) else {}
        except Exception:  # noqa: BLE001
            st = {}
        mutator(st)
        try:
            # 09.12.2026 (B9): атомарная запись через temp + os.replace.
            tmp = STATS_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="") as fh:
                json.dump(st, fh, ensure_ascii=False)
            os.replace(tmp, STATS_PATH)
        except OSError as exc:
            if _HL is not None:
                _HL.emit("LLM", "ERROR", "llm_router", "stats", "stats save: %s" % exc)

def bump(event, provider=""):
    def upd(st):
        st[event] = st.get(event, 0) + 1
        # 09.12.2026 (B1): by_provider — только реальные провайдеры; события
        # (например mem_switches) имеют собственный корневой счётчик.
        if provider and event == "requests":
            bp = st.setdefault("by_provider", {})
            bp[provider] = bp.get(provider, 0) + 1
    _stats_update(upd)

def read_stats():
    try:
        return json.load(open(STATS_PATH, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}

def economy_tariff():
    """Тарифы облака ₽ за 1M токенов (ввод/вывод) для виртуальной экономии локальной работы."""
    t = S.get("economy") or {}

    def _f(key, dflt):
        try:
            return float(t.get(key, dflt))
        except (TypeError, ValueError):
            return dflt

    if "cloud_price_rub_per_1k" in t and "input_rub_per_1m" not in t:
        flat = _f("cloud_price_rub_per_1k", 0.0) * 1000.0
        return {"input_rub_per_1m": flat, "output_rub_per_1m": flat}
    return {"input_rub_per_1m": _f("input_rub_per_1m", 150.0),
            "output_rub_per_1m": _f("output_rub_per_1m", 600.0)}

def account_usage(provider, usage):
    """Учёт экономики дома по провайдерам и дням: облако — затраты/баланс; локаль — экономия (₽)."""
    if not isinstance(usage, dict):
        return
    pt = int(usage.get("prompt_tokens") or 0)
    ct = int(usage.get("completion_tokens") or 0)
    if not (pt or ct):
        return
    cloud = bool((S["providers"].get(provider) or {}).get("cloud"))
    cost = usage.get("cost_rub", usage.get("cost"))
    try:
        cost = float(cost) if cost is not None else 0.0
    except (TypeError, ValueError):
        cost = 0.0
    bal = usage.get("balance")
    rate = economy_tariff()
    day = datetime.date.today().isoformat()

    def upd(st):
        eco = st.setdefault("economy", {})
        pv = eco.setdefault("by_provider", {}).setdefault(provider, {})
        dd = pv.setdefault("days", {}).setdefault(
            day, {"cost_rub": 0.0, "prompt": 0, "completion": 0})
        dd["prompt"] += pt
        dd["completion"] += ct
        if cloud:
            dd["cost_rub"] = round(dd.get("cost_rub", 0.0) + cost, 4)
            if bal is not None:
                try:
                    pv["balance_rub"] = round(float(bal), 2)
                except (TypeError, ValueError):
                    pass
        pv["cloud"] = cloud
        eco["tariff"] = rate
        eco["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _stats_update(upd)

_PERIOD_DAYS = {"day": 1, "week": 7, "month": 30, "year": 365}

def _sum_days(days, cutoff):
    """Свернуть дневные бакеты провайдера в (cost_rub, prompt, completion) за период."""
    cost = 0.0
    pt = ct = 0
    for d, v in (days or {}).items():
        if d >= cutoff:
            cost += float(v.get("cost_rub") or 0.0)
            pt += int(v.get("prompt") or 0)
            ct += int(v.get("completion") or 0)
    return cost, pt, ct

def economy_view(provider="", period="week"):
    """Экономика дома: по выбранному провайдеру + итоги (облако/локалка) за период (₽)."""
    eco = (read_stats().get("economy") or {})
    bp = eco.get("by_provider") or {}
    providers = sorted(set(bp) | set(S.get("providers") or {}))
    if not provider:
        provider = "aitunnel" if "aitunnel" in providers else (providers[0] if providers else "")
    days = _PERIOD_DAYS.get(period, 7)
    cutoff = (datetime.date.today() - datetime.timedelta(days=days - 1)).isoformat()
    tar = economy_tariff()

    def saved_of(pt, ct):
        return round(pt * tar["input_rub_per_1m"] / 1e6
                     + ct * tar["output_rub_per_1m"] / 1e6, 6)

    pv = bp.get(provider) or {}
    pcost, ppt, pct = _sum_days(pv.get("days"), cutoff)
    pcloud = bool((S.get("providers", {}).get(provider) or {}).get("cloud"))
    tc_cost = 0.0
    tcp = tcc = tlp = tlc = 0
    tbal = None
    for name, p in bp.items():
        is_cloud = bool((S.get("providers", {}).get(name) or {}).get("cloud"))
        c, pp, cc = _sum_days(p.get("days"), cutoff)
        if is_cloud:
            tc_cost += c
            tcp += pp
            tcc += cc
            if p.get("balance_rub") is not None and (name == provider or tbal is None):
                tbal = float(p["balance_rub"])
        else:
            tlp += pp
            tlc += cc
    return {"ok": True, "provider": provider, "period": period, "days": days,
            "cloud": pcloud,
            "cost_rub": round(pcost, 4) if pcloud else 0.0,
            "saved_rub": 0.0 if pcloud else saved_of(ppt, pct),
            "balance_rub": pv.get("balance_rub"),
            "tokens": {"prompt": ppt, "completion": pct},
            "providers": providers,
            "totals": {"cloud_cost_rub": round(tc_cost, 4), "cloud_balance_rub": tbal,
                       "local_saved_rub": saved_of(tlp, tlc),
                       "cloud_tokens": {"prompt": tcp, "completion": tcc},
                       "local_tokens": {"prompt": tlp, "completion": tlc}},
            "tariff": tar,
            "updated": eco.get("updated")}

def _req(url, body=None, timeout=30, headers=None, method=None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    hdr = {"Content-Type": "application/json"}
    if headers:
        hdr.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdr, method=method)
    return urllib.request.urlopen(req, timeout=timeout)

def _json_get(url, timeout=10, headers=None):
    with _req(url, timeout=timeout, headers=headers) as r:
        return json.loads(r.read().decode("utf-8"))

def alive(url, timeout=1):
    try:
        return _json_get(url, timeout=timeout) is not None
    except Exception:  # noqa: BLE001
        return False

def _latest_instance():
    """Свежий дескриптор native-instance из native-instances\\*.json (или None)."""
    d = os.path.expandvars(str(S.get("native_instances_dir", "")))
    try:
        files = sorted(os.listdir(d), key=lambda f: os.path.getmtime(os.path.join(d, f)))
        if files:
            with open(os.path.join(d, files[-1]), "r", encoding="utf-8") as fh:
                return json.load(fh)
    except Exception:  # noqa: BLE001
        pass
    return None

def strata_key():
    """Вечный ключ Strata: из native-instance JSON, env — override."""
    key = str((_latest_instance() or {}).get("api_key") or "")
    if key:
        return key
    return str(S.get("key") or "") or os.environ.get("STRATA_GATEWAY_KEY", "")

def strata_instance():
    """host:port модельного сервера из свежего native-instances JSON (или None)."""
    inst = _latest_instance() or {}
    try:
        port = int(inst.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    host = str(inst.get("host") or "127.0.0.1")
    return (host, port) if port else None

def strata_server_info():
    """Статус модельного сервера Strata для витрины: host:port из native-instances и живость."""
    inst = strata_instance()
    if not inst:
        return {"host": None, "port": None, "alive": False}
    host, port = inst
    return {"host": host, "port": port, "alive": strata_alive()}

def auth():
    return {"Authorization": "Bearer %s" % strata_key()}

def live_control_port():
    """Живой control-порт Strata из списка [47831, 8791] по порядку."""
    for p in S.get("control_ports", [47831, 8791]):
        if alive("http://127.0.0.1:%d/api/native" % p, timeout=2):
            return p
    return None

def vram_used_mib():
    try:
        p = subprocess.run(["nvidia-smi", "--query-gpu=memory.used",
                            "--format=csv,noheader,nounits"], capture_output=True,
                           text=True, timeout=10, creationflags=CNW)
        return int(p.stdout.strip().splitlines()[0])
    except Exception:  # noqa: BLE001
        return -1

def wait_vram(deadline_s=60):
    limit = int(S.get("vram_wait_mib", 1600))
    t0 = time.time()
    while time.time() - t0 < deadline_s:
        used = vram_used_mib()
        if used < 0 or used <= limit:
            return used
        time.sleep(3)
    return vram_used_mib()

def ollama_active_model():
    """TTL-кэш 5 с: на пути Strata-запроса не дёргаем /api/ps каждый раз."""
    return _cached("ollama_active", 5.0, _ollama_active_uncached)

def _ollama_active_uncached():
    try:
        data = _json_get(S["ollama_base"] + "/api/ps", timeout=5)
        models = data.get("models") or []
        if models:
            return models[0].get("name") or models[0].get("model")
    except Exception:  # noqa: BLE001
        pass
    return None

def evict_ollama():
    """Выгрузить активную модель Ollama: keep_alive=0 (закон: Ollama живёт только по keep_alive)."""
    active = ollama_active_model()
    if not active:
        return None
    try:
        _req(S["ollama_base"] + "/api/generate",
            {"model": active, "prompt": "", "keep_alive": 0}, timeout=20)
        log("evict_ollama: %s -> keep_alive=0" % active)
        _invalidate("ollama_active")
        return active
    except Exception as exc:  # noqa: BLE001
        log("evict_ollama: %s" % exc)
        return None

def default_strata_cmd():
    """Путь к штатному лаунчеру Strata Terminal (bin\\strata.cmd)."""
    local = os.environ.get("LOCALAPPDATA") or os.path.expandvars("%LOCALAPPDATA%")
    return os.path.join(local, "Programs", "Strata", "control", "bin", "strata.cmd")

def strata_base():
    return ((S.get("providers") or {}).get("strata") or {}).get("base") or ""

def strata_alive():
    """Живой ли модельный сервер Strata (с учётом Bearer-ключа)."""
    base = strata_base()
    if not base:
        return False
    try:
        _json_get(base + "/v1/models", timeout=2, headers=provider_headers("strata"))
        return True
    except Exception:  # noqa: BLE001
        return False

def strata_server_up():
    """Убедиться, что Strata поднята: пинг → иначе автозапуск → ожидание порта."""
    if strata_alive() or live_control_port():
        return True
    if not start_server("strata"):
        return False
    base = strata_base()
    wait = int(S.get("strata_boot_wait", 600))
    t0 = time.time()
    while time.time() - t0 < wait:
        if strata_alive() or live_control_port():
            log("strata_server_up: поднялась за %d с" % int(time.time() - t0))
            return True
        time.sleep(3)
    log("strata_server_up: не поднялась за %d с" % wait)
    return False

def _profile_valid(profile):
    """True, если профиль Strata проходит `profile validate` (rc == 0)."""
    cmd = S.get("strata_cmd") or default_strata_cmd()
    try:
        r = subprocess.run(["cmd", "/c", cmd, "profile", "validate", profile],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30, creationflags=CNW)
        return r.returncode == 0
    except Exception as exc:  # noqa: BLE001
        log("profile validate %s: %s" % (profile, exc))
        return False

def _repair_profile(profile, config):
    """Перепривязать профиль Strata к рабочему run-конфигу (`profile use-config --from-config`)."""
    cmd = S.get("strata_cmd") or default_strata_cmd()
    try:
        r = subprocess.run(["cmd", "/c", cmd, "profile", "use-config", profile,
                            "--from-config", config],
                           stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=60, creationflags=CNW)
        log("profile use-config %s <- %s: rc=%s" % (profile, config, r.returncode))
        return r.returncode == 0
    except Exception as exc:  # noqa: BLE001
        log("profile use-config %s: %s" % (profile, exc))
        return False

def _drain_pipe(stream):
    """Читать и закрывать пайп в фоне, чтобы дочерний процесс не блокировался на записи."""
    def run():
        try:
            for _ in iter(lambda: stream.read(4096), b""):
                pass
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass
    threading.Thread(target=run, daemon=True).start()

def _strata_profile_model(profile):
    """Имя модели из сохранённого профиля Strata (plan.model_name)."""
    cmd = S.get("strata_cmd") or default_strata_cmd()
    if not cmd or not os.path.isfile(cmd):
        return ""
    try:
        r = subprocess.run(["cmd", "/c", cmd, "profile", "show", profile,
                            "--output", "json"],
                           stdin=subprocess.DEVNULL, capture_output=True,
                           creationflags=CNW, timeout=30)
        j = json.loads((r.stdout or b"{}").decode("utf-8", "replace"))
        model = str((j.get("plan") or {}).get("model_name") or j.get("model_name") or "")
        if not model:
            src = str((j.get("profile") or {}).get("source_config") or "")
            if src and os.path.isfile(src):
                with open(src, "r", encoding="utf-8") as fh:
                    model = str(json.load(fh).get("model_name") or "")
        return model
    except Exception as exc:  # noqa: BLE001
        log("_strata_profile_model %s: %s" % (profile, exc))
        return ""

def _port_pid(port):
    try:
        for c in psutil.net_connections(kind="tcp"):
            if c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port and c.pid:
                return c.pid
    except Exception as exc:  # noqa: BLE001
        log("_port_pid %d: %s" % (port, exc))
    return None

def _runtime_profile_from_pid(pid):
    try:
        txt = " ".join(psutil.Process(pid).cmdline())
        m = re.search(r"runtime[\\/](.+?)-[0-9a-f]{8,}\.ready\.json", txt)
        return m.group(1) if m else ""
    except Exception:  # noqa: BLE001
        return ""

def _stop_strata_cli():
    """Остановить CLI-runtime, который занимает 18500 и не виден host-приложению."""
    cmd = S.get("strata_cmd") or default_strata_cmd()
    try:
        subprocess.run(["cmd", "/c", cmd, "launch", "--stop"], stdin=subprocess.DEVNULL,
                       capture_output=True, creationflags=CNW, timeout=60)
    except Exception as exc:  # noqa: BLE001
        log("_stop_strata_cli launch: %s" % exc)
    pid = _port_pid(18500)
    if pid:
        prof = _runtime_profile_from_pid(pid)
        if prof:
            try:
                subprocess.run(["cmd", "/c", cmd, "runtime", "stop", "--profile", prof],
                               stdin=subprocess.DEVNULL, capture_output=True,
                               creationflags=CNW, timeout=90)
                log("_stop_strata_cli: runtime stop %s" % prof)
            except Exception as exc:  # noqa: BLE001
                log("_stop_strata_cli stop %s: %s" % (prof, exc))
        time.sleep(3)
        pid = _port_pid(18500)
        if pid:
            try:
                proc = psutil.Process(pid)
                for ch in proc.children(recursive=True):
                    ch.terminate()
                proc.terminate()
                proc.wait(timeout=10)
                log("_stop_strata_cli: terminated pid %d" % pid)
            except Exception as exc:  # noqa: BLE001
                log("_stop_strata_cli terminate: %s" % exc)
    for _ in range(10):
        if not _port_pid(18500):
            return True
        time.sleep(1)
    return False

def _start_strata_app():
    if live_control_port():
        return True
    exe = os.path.expandvars(str(S.get("strata_app") or
        r"%LOCALAPPDATA%\Programs\Strata\strata-desktop.exe"))
    if not os.path.isfile(exe):
        log("_start_strata_app: нет %s" % exe)
        return False
    try:
        subprocess.Popen([exe], creationflags=CNW)
        log("_start_strata_app: запущен")
    except Exception as exc:  # noqa: BLE001
        log("_start_strata_app: %s" % exc)
        return False
    for _ in range(45):
        if live_control_port():
            log("_start_strata_app: host поднялся")
            return True
        time.sleep(1)
    return False

def start_server(provider):
    """Тихий запуск сервера с управлением приоритетом."""
    try:
        if provider == "ollama":
            subprocess.Popen(["ollama", "serve"], creationflags=CNW)
            log("server_start: ollama")
            return True
        elif provider == "strata":
            cmd = S.get("strata_cmd") or default_strata_cmd()
            profile = S.get("strata_profile") or "app-1"
            if not cmd or not os.path.isfile(cmd):
                log("server_start: strata launcher not found: %s" % cmd)
                return False
            fallback = S.get("strata_fallback_config")
            if fallback and not _profile_valid(profile):
                fallback = os.path.expandvars(str(fallback))
                log("server_start: профиль %s невалиден, автовосстановление из %s" % (profile, fallback))
                _repair_profile(profile, fallback)
            if not live_control_port() and not strata_alive():
                _start_strata_app()
            if live_control_port():
                tgt = _strata_profile_model(profile)
                if tgt and ensure_strata_loaded(tgt):
                    log("server_start: strata поднята через host, модель %s" % tgt)
                    return True
            if strata_alive():
                base = strata_base().rstrip("/")
                try:
                    _req(base + "/load", body={},
                         headers={**provider_headers("strata"), "Origin": base},
                         timeout=180)
                    log("server_start: strata уже отвечает, модель догружена (/load)")
                except Exception as exc:  # noqa: BLE001
                    log("server_start strata /load: %s" % exc)
                return True
            log("server_start cmd: %s runtime start --profile %s" % (cmd, profile))
            p = subprocess.Popen(["cmd", "/c", cmd, "runtime", "start", "--profile", profile],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, creationflags=CNW)
            time.sleep(1.5)
            if p.poll() is not None:
                err = (p.stderr.read() or p.stdout.read() or b"").decode("utf-8", "replace").strip()[:300]
                p.stdout.close()
                p.stderr.close()
                log("server_start strata failed rc=%s: %s" % (p.returncode, err))
                if "live managed runtime" in err or "already has a live" in err:
                    log("server_start strata: runtime уже живой — перезапуск профиля %s" % profile)
                    wait_s = int(S.get("strata_boot_wait", 600))
                    try:
                        subprocess.run(["cmd", "/c", cmd, "runtime", "stop", "--profile", profile],
                                       stdin=subprocess.DEVNULL, capture_output=True,
                                       creationflags=CNW, timeout=90)
                        time.sleep(2)
                        r = subprocess.run(
                            ["cmd", "/c", cmd, "runtime", "start", "--profile", profile,
                             "--wait", str(wait_s)],
                            stdin=subprocess.DEVNULL, capture_output=True,
                            creationflags=CNW, timeout=wait_s + 30)
                        if r.returncode == 0:
                            log("server_start: strata runtime restarted --profile %s" % profile)
                            return True
                        e2 = (r.stderr or r.stdout or b"").decode("utf-8", "replace").strip()[:300]
                        log("server_start strata restart failed rc=%s: %s" % (r.returncode, e2))
                    except Exception as exc:  # noqa: BLE001
                        log("server_start strata restart error: %s" % exc)
                return False
            _drain_pipe(p.stdout)
            _drain_pipe(p.stderr)
            log("server_start: strata runtime start --profile %s" % profile)
            return True
        elif provider == "llamacpp":
            path = r"D:\AI\llamacpp\llama-server.exe"
            if os.path.exists(path):
                subprocess.Popen([path, "--port", "8080"], creationflags=CNW)
                log("server_start: llama.cpp")
                return True
        return False
    except Exception as e:
        log(f"server_start error ({provider}): {e}")
        return False

def stop_server(provider):
    """Остановка процесса сервера."""
    try:
        if provider == "ollama":
            subprocess.run(["taskkill", "/F", "/IM", "ollama.exe"], creationflags=CNW)
            log("server_stop: ollama")
            return True
        elif provider == "strata":
            port = live_control_port()
            if port:
                base = "http://127.0.0.1:%d" % port
                try:
                    st = _json_get(base + "/api/native", headers=auth())
                    insts = st.get("instances") or []
                    for i in insts:
                        _req(base + "/api/native/instances/%s/unload" % i.get("id"),
                             body={}, headers=auth(), timeout=30)
                    if insts:
                        log("server_stop: strata unloaded %d instance(s) via host %d"
                            % (len(insts), port))
                        return True
                    _req(base + "/api/engine/stop", method="POST")
                    log(f"server_stop: strata via port {port}")
                    return True
                except Exception as exc:  # noqa: BLE001
                    log("server_stop strata host: %s" % exc)
            base = strata_base()
            if base:
                try:
                    _req(base.rstrip("/") + "/unload", body={},
                         headers={**provider_headers("strata"), "Origin": base.rstrip("/")},
                         timeout=30)
                    log(f"server_stop: strata unloaded via {base}")
                    return True
                except Exception as exc:  # noqa: BLE001
                    log("server_stop strata /unload: %s" % exc)
            subprocess.run(["taskkill", "/F", "/IM", "strata.exe"], creationflags=CNW)
            log("server_stop: strata (taskkill)")
            return True
        elif provider == "llamacpp":
            subprocess.run(["taskkill", "/F", "/IM", "llama-server.exe"], creationflags=CNW)
            log("server_stop: llama.cpp")
            return True
        return False
    except Exception as e:
        log(f"server_stop error ({provider}): {e}")
        return False

def get_loaded_models():
    """Имена загруженных моделей в формате «provider:model» (совпадает с models_list()).
    Локальные провайдеры: Ollama — /api/ps, прочие — /v1/models (с ключом провайдера)."""
    loaded = []
    for name, cfg in (S.get("providers") or {}).items():
        if cfg.get("cloud"):
            continue
        base = cfg.get("base")
        if not base:
            continue
        if cfg.get("type") == "ollama":
            path, rows_key = "/api/ps", "models"
        else:
            path, rows_key = "/v1/models", "data"
        try:
            data = _json_get(base + path, timeout=2, headers=provider_headers(name))
        except Exception:  # noqa: BLE001
            continue
        for m in data.get(rows_key) or []:
            mm = m.get("name") or m.get("model") or m.get("id")
            if mm:
                loaded.append("%s:%s" % (name, mm))
    return loaded

def _get_engine_name(provider):
    return {"ollama": "ollama", "strata": "strata", "llamacpp": "llama-server"}.get(provider, "")


def unload_model(model_name):
    """Выгрузить конкретную модель из памяти."""
    try:
        provider_name, clean = route_provider(model_name)
        if not provider_name:
            for name, cfg in S.get("providers", {}).items():
                if model_name.startswith(f"{name}:") or (name == S.get("default_provider") and ":" not in model_name):
                    provider_name = name
                    clean = model_name
                    break
        if not provider_name:
            return False

        if provider_name == "ollama":
            return evict_ollama() is not None
        elif provider_name == "strata":
            port = live_control_port()
            if port:
                base = f"http://127.0.0.1:{port}"
                st = _json_get(base + "/api/native", headers=auth())
                insts = st.get("instances") or []
                hit = [i for i in insts if str(i.get("model")) == str(clean)] or insts
                for i in hit:
                    _req(base + "/api/native/instances/%s/unload" % i.get("id"),
                         body={}, headers=auth(), timeout=30)
                log(f"unload_model: {clean} via host ({len(hit)} instance(s))")
                return True
            base2 = strata_base().rstrip("/")
            if base2:
                _req(base2 + "/unload", body={},
                     headers={**provider_headers("strata"), "Origin": base2}, timeout=60)
                log(f"unload_model: {clean} via {base2}/unload")
                return True
            return False
        elif provider_name == "llamacpp":
            subprocess.run(["taskkill", "/F", "/IM", "llama-server.exe"], creationflags=CNW)
            log(f"unload_model: {model_name} via llama.cpp kill")
            return True
        return False
    except Exception as e:
        log(f"unload_model error ({model_name}): {e}")
        return False


def ram_stats():
    """RAM нативно (ctypes), без внешнего powershell."""
    import ctypes
    class GMS(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_uint32), ("dwMemoryLoad", ctypes.c_uint32),
                    ("ullTotalPhys", ctypes.c_uint64), ("ullAvailPhys", ctypes.c_uint64),
                    ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
                    ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64),
                    ("ullAvailExtendedVirtual", ctypes.c_uint64)]
    try:
        g = GMS()
        g.dwLength = ctypes.sizeof(GMS)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(g)):
            return {"total_mb": g.ullTotalPhys // 1048576, "avail_mb": g.ullAvailPhys // 1048576,
                    "load_pct": g.dwMemoryLoad}
    except Exception:  # noqa: BLE001
        pass
    return {"total_mb": -1, "avail_mb": -1, "load_pct": -1}

_FT_BASE = [None]

def cpu_pct():
    """CPU нативно: delta GetSystemTimes между опросами (1-й опрос — -1)."""
    import ctypes
    class FT(ctypes.Structure):
        _fields_ = [("lo", ctypes.c_uint32), ("hi", ctypes.c_uint32)]
    def snap():
        i, u, k = FT(), FT(), FT()
        if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(i), ctypes.byref(u),
                                                      ctypes.byref(k)):
            return None
        return [int(x.hi) << 32 | int(x.lo) for x in (i, u, k)]
    cur = snap()
    if cur is None:
        return -1
    prev = _FT_BASE[0]
    _FT_BASE[0] = cur
    if prev is None:
        return -1
    di, du, dk = cur[0] - prev[0], cur[1] - prev[1], cur[2] - prev[2]
    total = di + du + dk
    return int(round(100.0 * (du + dk) / total)) if total > 0 else -1

def engine_processes():
    """Движки через tasklist (CNW — окно не мелькает) + PriorityClass нативно.
    Показываем только движки: strata/rustingstrata/ollama/llama-server;
    UI (strata-desktop/-vision) и control (pythonw) не показываем."""
    import csv
    import ctypes
    from ctypes import wintypes
    PRIO = {0x10: "BelowNormal", 0x20: "Normal", 0x40: "AboveNormal",
            0x80: "High", 0x100: "Idle", 0x200: "Realtime", 0x4000: "Background"}
    ENGINES = {"strata.exe", "rustingstrata.exe", "ollama.exe", "llama-server.exe"}
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetPriorityClass.argtypes = [wintypes.HANDLE]
    kernel32.GetPriorityClass.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    try:
        p = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True,
                           timeout=10, creationflags=CNW)
        stdout = p.stdout.decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return []
    out = []
    for row in csv.reader(stdout.splitlines()):
        if not row:
            continue
        name = row[0].strip().lower()
        if name in ENGINES:
            try:
                pid = int(row[1])
            except ValueError:
                continue
            prio = "—"
            h = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if h:
                prio = PRIO.get(int(kernel32.GetPriorityClass(h)), "—")
                kernel32.CloseHandle(h)
            out.append({"Id": pid, "ProcessName": name[:-4], "Priority": prio})
    return out

HW_CACHE = {}
HW_TTL = 10

def _hw_cache_get(key):
    hit = HW_CACHE.get(key)
    if hit and time.time() - hit[0] < HW_TTL:
        return hit[1]
    return None

def _hw_cache_put(key, val):
    HW_CACHE[key] = (time.time(), val)
    return val

def _inst_key(name):
    m = re.search(r"luid_[^_]+_[^_]+_phys_\d+", str(name or ""))
    return m.group(0) if m else str(name or "")

def _mib(value):
    try:
        num = int(value)
    except (TypeError, ValueError):
        return None
    return num // 1048576 if num > 262144 else num

def _pdh_gpu_names():
    import ctypes
    try:
        pdh = ctypes.WinDLL("pdh.dll")
    except Exception:  # noqa: BLE001
        return None
    pdh.PdhOpenQuery.restype = ctypes.c_long
    pdh.PdhAddEnglishCounterW.restype = ctypes.c_long
    pdh.PdhCollectQueryData.restype = ctypes.c_long
    pdh.PdhGetFormattedCounterArrayW.restype = ctypes.c_long
    q = ctypes.c_void_p(0)
    if pdh.PdhOpenQuery(None, None, ctypes.byref(q)) != 0:
        return None
    c = ctypes.c_void_p(0)
    if pdh.PdhAddEnglishCounterW(q, r"\GPU Engine(*)\Utilization Percentage", 0,
                                 ctypes.byref(c)) != 0:
        pdh.PdhCloseQuery(q)
        return None
    pdh.PdhCollectQueryData(q)
    time.sleep(1)
    if pdh.PdhCollectQueryData(q) != 0:
        pdh.PdhCloseQuery(q)
        return None
    size = ctypes.c_uint32(0)
    pdh.PdhGetFormattedCounterArrayW(c, 0x10, ctypes.byref(size), None)
    if not size.value:
        pdh.PdhCloseQuery(q)
        return None
    buf = (ctypes.c_char * size.value)()
    if pdh.PdhGetFormattedCounterArrayW(c, 0x10, ctypes.byref(size), buf) != 0:
        pdh.PdhCloseQuery(q)
        return None
    out = {}
    i = 0
    while i + 12 <= size.value:
        item = int.from_bytes(bytes(buf[i:i + 4]), "little")
        if item < 12:
            break
        raw = bytes(buf[i:i + item])
        inst = raw[4:item - 12].decode("utf-16-le", "replace")
        val = int.from_bytes(raw[item - 8:item], "signed")
        key = _inst_key(inst)
        out[key] = max(out.get(key, 0), val)
        i += item
    pdh.PdhCloseQuery(q)
    return out or None

def _ps_json(cmd, timeout=12):
    if not shutil.which("powershell"):
        return None
    try:
        p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                            "-ExecutionPolicy", "Bypass", "-Command", cmd],
                           capture_output=True, text=True, timeout=timeout,
                           creationflags=CNW)
    except Exception:  # noqa: BLE001
        return None
    txt = (p.stdout or "").strip()
    if not txt:
        return None
    try:
        obj = json.loads(txt)
    except Exception:  # noqa: BLE001
        return None
    return obj if isinstance(obj, list) else [obj]

def _wmi_gpu_pct():
    rows = _ps_json("try { Get-CimInstance -Namespace root/cimv2 -ClassName "
                    "Win32_PerfFormattedData_GPUPerformanceCounters_GPUEngine "
                    "| Select-Object Name,UtilizationPercentage | ConvertTo-Json -Compress "
                    "} catch { }")
    out = {}
    for r in rows or []:
        nm = r.get("Name") or r.get("name")
        try:
            pct = int(r.get("UtilizationPercentage", r.get("utilizationpercentage", 0)))
        except (TypeError, ValueError):
            continue
        if pct >= 0:
            out[_inst_key(nm)] = max(out.get(_inst_key(nm), 0), pct)
    return out or None

def _wmi_gpu_mem():
    rows = _ps_json("try { Get-CimInstance -Namespace root/cimv2 -ClassName "
                    "Win32_PerfFormattedData_GPUPerformanceCounters_GPUAdapterMemory "
                    "| Select-Object Name,DedicatedUsage,SharedUsage | ConvertTo-Json -Compress "
                    "} catch { }")
    out = {}
    for r in rows or []:
        nm = r.get("Name") or r.get("name")
        try:
            used = int(r.get("DedicatedUsage", 0) or 0)
        except (TypeError, ValueError):
            continue
        out[_inst_key(nm)] = _mib(used)
    return out or None

def _nvidia_totals():
    if not shutil.which("nvidia-smi"):
        return []
    out = _run(["nvidia-smi", "--query-gpu=memory.total",
                "--format=csv,noheader,nounits"])
    vals = []
    for line in (out or "").splitlines():
        try:
            vals.append(int(line))
        except ValueError:
            pass
    return vals

def _run(cmd, timeout=12):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           creationflags=CNW)
    except Exception:  # noqa: BLE001
        return None
    out = (p.stdout or "").strip()
    return out or None

def _nvidia_gpu_temp():
    if not shutil.which("nvidia-smi"):
        return None
    out = _run(["nvidia-smi", "--query-gpu=temperature.gpu",
                "--format=csv,noheader,nounits"])
    try:
        return int(out.splitlines()[0])
    except (IndexError, ValueError):
        return None

def _wmi_temps(namespace, cls):
    rows = _ps_json("try { Get-CimInstance -Namespace %s -ClassName %s | "
                    "Select-Object Name,SensorType,Value | ConvertTo-Json -Compress "
                    "} catch { }" % (namespace, cls))
    cpu = gpu = None
    for r in rows or []:
        st = str(r.get("SensorType", r.get("sensortype", "") or "")).lower()
        if st != "temperature":
            continue
        try:
            val = float(r.get("Value", r.get("value")))
        except (TypeError, ValueError):
            continue
        nm = str(r.get("Name", r.get("name", "") or "").lower())
        if "cpu" in nm:
            cpu = val if cpu is None else max(cpu, val)
        elif "gpu" in nm:
            gpu = val if gpu is None else max(gpu, val)
    return cpu, gpu

def _thermal_zone_temp():
    rows = _ps_json("try { Get-CimInstance -Namespace root/WMI -ClassName "
                    "MSAcpi_ThermalZoneTemperature | Select-Object CurrentTemperature "
                    "| ConvertTo-Json -Compress } catch { }")
    best = None
    for r in rows or []:
        try:
            c = float(r.get("CurrentTemperature", r.get("currenttemperature"))) / 10.0 - 273.15
        except (TypeError, ValueError):
            continue
        best = c if best is None else max(best, c)
    return best

def _rocm_temp():
    if not shutil.which("rocm-smi"):
        return None
    out = _run(["rocm-smi", "--showtemp"])
    m = re.search(r"(\d+(?:\.\d+)?)", out or "")
    return float(m.group(1)) if m else None

def _video_controllers():
    rows = _ps_json("try { Get-CimInstance -ClassName Win32_VideoController | "
                    "Select-Object Name,AdapterRAM | ConvertTo-Json -Compress } catch { }")
    out = []
    for i, r in enumerate(rows or []):
        nm = str(r.get("Name", r.get("name", "") or "").strip())
        try:
            ram = int(r.get("AdapterRAM", r.get("adapterram")) or 0)
        except (TypeError, ValueError):
            ram = 0
        if not nm or ram <= 0:
            continue
        out.append({"phys": i, "name": nm, "total_mib": _mib(ram)})
    return out

def _phys_index(key):
    m = re.search(r"phys_(\d+)", str(key or ""))
    return int(m.group(1)) if m else None

def _lhm_device_temps(namespace):
    hw = _ps_json("try { Get-CimInstance -Namespace %s -ClassName Hardware | "
                  "Select-Object Identifier,Name | ConvertTo-Json -Compress } catch { }" % namespace)
    id2name = {}
    for r in hw or []:
        id2name[str(r.get("Identifier", r.get("identifier", "")))] = str(
            r.get("Name", r.get("name", "") or "").strip())
    rows = _ps_json("try { Get-CimInstance -Namespace %s -ClassName Sensor | "
                    "Select-Object Name,SensorType,Value,Parent | ConvertTo-Json -Compress } catch { }" % namespace)
    out = {}
    for r in rows or []:
        if str(r.get("SensorType", r.get("sensortype", "") or "")).lower() != "temperature":
            continue
        try:
            val = float(r.get("Value", r.get("value")))
        except (TypeError, ValueError):
            continue
        dev = id2name.get(str(r.get("Parent", r.get("parent", ""))), "")
        if not dev:
            continue
        out[dev] = max(out.get(dev, 0), val)
    return out

def _gpu_name_temps():
    out = {}
    if shutil.which("nvidia-smi"):
        res = _run(["nvidia-smi", "--query-gpu=name,temperature.gpu",
                    "--format=csv,noheader,nounits"])
        for line in (res or "").splitlines():
            parts = [x.strip() for x in line.split(",")]
            if len(parts) >= 2:
                try:
                    out[parts[0]] = float(parts[1])
                except ValueError:
                    pass
    return out

def _gpu_name_totals():
    out = {}
    if shutil.which("nvidia-smi"):
        res = _run(["nvidia-smi", "--query-gpu=name,memory.total",
                    "--format=csv,noheader,nounits"])
        for line in (res or "").splitlines():
            parts = [x.strip() for x in line.split(",")]
            if len(parts) >= 2:
                try:
                    out[parts[0]] = int(parts[1])
                except ValueError:
                    pass
    return out

def gpu_pct_max(mapping):
    return max(mapping.values()) if mapping else None

def hw_stats(cmd=None):
    cached = _hw_cache_get("hw")
    if cached is None:
        sources = {}
        pct_map = None
        pct_src = None
        for lvl in ("pdh", "wmi"):
            with LOCK:
                pct_map = _pdh_gpu_names() if lvl == "pdh" else _wmi_gpu_pct()
            if pct_map:
                pct_src = lvl
                break
        if not pct_map and shutil.which("nvidia-smi"):
            out = _run(["nvidia-smi", "--query-gpu=utilization.gpu",
                        "--format=csv,noheader,nounits"])
            try:
                pct_map = {"nvidia-smi": int(out.splitlines()[0])}
                pct_src = "nvidia-smi"
            except (AttributeError, IndexError, ValueError):
                pass
        if not pct_map and shutil.which("rocm-smi"):
            out = _run(["rocm-smi", "--showuse"])
            m = re.search(r"(\d+(?:\.\d+)?)", out or "")
            if m:
                pct_map = {"rocm-smi": float(m.group(1))}
                pct_src = "rocm-smi"
        mem_map = _wmi_gpu_mem()
        mem_src = "wmi" if mem_map else None
        total_map = {}
        if not mem_map and shutil.which("nvidia-smi"):
            out = _run(["nvidia-smi", "--query-gpu=memory.used,memory.total",
                        "--format=csv,noheader,nounits"])
            try:
                used, total = [int(x) for x in out.splitlines()[0].split(",")]
                mem_map = {"nvidia-smi": used}
                total_map = {"nvidia-smi": total}
                mem_src = "nvidia-smi"
            except (AttributeError, IndexError, ValueError):
                pass
        names = sorted(set(pct_map or {}) | set(mem_map or {}))
        controllers = _video_controllers()
        by_phys = {c["phys"]: c for c in controllers}
        lhm_t = _lhm_device_temps("root/LibreHardwareMonitor") or _lhm_device_temps("root/OpenHardwareMonitor")
        nv_t = _gpu_name_temps()
        nv_tot = _gpu_name_totals()
        totals = _nvidia_totals()
        agg = {}
        for n in names:
            ctrl = by_phys.get(_phys_index(n))
            disp = ctrl["name"] if ctrl else n
            total_mib = nv_tot.get(disp)
            if total_mib is None:
                total_mib = total_map.get(n)
            if total_mib is None:
                total_mib = ctrl["total_mib"] if ctrl else None
            if total_mib is None and len(names) == 1 and totals:
                total_mib = totals[0]
            if not total_mib and n not in ("nvidia-smi", "rocm-smi"):
                continue
            temp = nv_t.get(disp)
            if temp is None:
                low = disp.lower()
                for key, val in lhm_t.items():
                    if low in key.lower() or key.lower() in low:
                        temp = val
                        break
            row = agg.get(disp)
            if row is None:
                agg[disp] = {"name": disp, "pct": (pct_map or {}).get(n),
                             "vram_used_mib": (mem_map or {}).get(n),
                             "vram_total_mib": total_mib,
                             "temp_c": round(temp, 1) if temp is not None else None}
            else:
                pct = (pct_map or {}).get(n)
                if row["pct"] is None or (pct is not None and pct > row["pct"]):
                    row["pct"] = pct
                used = (mem_map or {}).get(n)
                if used is not None and (row["vram_used_mib"] is None or used > row["vram_used_mib"]):
                    row["vram_used_mib"] = used
                if row["vram_total_mib"] is None:
                    row["vram_total_mib"] = total_mib
                if row["temp_c"] is None and temp is not None:
                    row["temp_c"] = round(temp, 1)
        adapters = list(agg.values())
        temp_cpu = temp_gpu = None
        temp_src = None
        for ns, cls in (("root/LibreHardwareMonitor", "Sensor"),
                        ("root/OpenHardwareMonitor", "Sensor")):
            cpu, gpu = _wmi_temps(ns, cls)
            if cpu is not None or gpu is not None:
                temp_cpu, temp_gpu = cpu, gpu
                temp_src = ns
                break
        if temp_cpu is None:
            tz = _thermal_zone_temp()
            if tz is not None:
                temp_cpu = tz
                temp_src = "root/WMI" if temp_src is None else temp_src + "+WMI"
        if temp_gpu is None:
            nv = _nvidia_gpu_temp()
            if nv is not None:
                temp_gpu = nv
                temp_src = ("nvidia-smi" if temp_src is None
                            else temp_src + "+nvidia-smi")
            else:
                rc = _rocm_temp()
                if rc is not None:
                    temp_gpu = rc
                    temp_src = ("rocm-smi" if temp_src is None
                                else temp_src + "+rocm-smi")
        for a in adapters:
            if a["name"] in ("nvidia-smi", "rocm-smi") and temp_gpu is not None:
                a["temp_c"] = round(temp_gpu, 1)
        hw = {"ok": True,
              "vram_used_mib": (sum(mem_map.values()) if mem_map
                                 else vram_used_mib()),
              "vram_total_mib": (sum(total_map.values()) if total_map
                                 else (totals[0] if totals else None)),
              "ram": ram_stats(), "cpu_pct": cpu_pct(),
              "processes": engine_processes(), "control_port": live_control_port(),
              "strata_server": strata_server_info(),
              "gpu_pct": gpu_pct_max(pct_map), "gpu_pct_source": pct_src,
              "adapters": adapters, "temp_cpu_c": (round(temp_cpu, 1)
              if temp_cpu is not None else None),
              "temp_gpu_c": (round(temp_gpu, 1) if temp_gpu is not None else None),
              "temp_source": temp_src,
              "hw_sources": {"gpu_pct": pct_src, "vram": mem_src,
                             "temp_cpu": temp_src, "temp_gpu": temp_src}}
        cached = _hw_cache_put("hw", hw)
    return cached

STRATA_ENGINES = ("strata", "rustingstrata")

def kill_strata_engines():
    """Адресно завершить процессы движка Strata по конкретному PID (.clinerules §4.5)."""
    killed = []
    for pr in engine_processes():
        if str(pr.get("ProcessName", "")).lower() not in STRATA_ENGINES:
            continue
        pid = pr.get("Id")
        try:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=15, creationflags=CNW)
            killed.append("%s(%s)" % (pid, pr.get("ProcessName")))
        except Exception as exc:  # noqa: BLE001
            log("kill_strata_engines %s: %s" % (pid, exc))
    return killed

def _unload_model_server():
    """Штатно выгрузить модель: POST /unload (при неудаче /v1/unload) на модельный сервер
    по host:port из свежего native-instances JSON."""
    inst = strata_instance()
    if not inst:
        return False
    base = "http://%s:%d" % inst
    for path in ("/unload", "/v1/unload"):
        try:
            _req(base + path, body={}, headers=auth())
            return True
        except Exception as exc:  # noqa: BLE001
            log("stop_strata: %s%s: %s" % (base, path, exc))
    return False

def _vram_settled(deadline_s=15):
    """Ждать, пока занятая VRAM опустится до нормы (<=4 ГБ): True — если освободилась."""
    t0 = time.time()
    while time.time() - t0 < deadline_s:
        if vram_used_mib() <= 4096:
            return True
        time.sleep(2)
    return vram_used_mib() <= 4096

def stop_strata():
    """Освободить память Strata каскадом (UI/control не трогаем):
    1) штатный POST /unload (при неудаче /v1/unload) на порт модельного сервера из
       свежего native-instances\\*.json;
    2) штатный control-хост live_control_port(): engine/stop или native unload;
    3) если VRAM всё ещё занята — адресная остановка движка strata по PID."""
    if _unload_model_server():
        log("stop_strata: /unload модельного сервера")
        if _vram_settled(15):
            return wait_vram()
    p = live_control_port()
    if p:
        base = "http://127.0.0.1:%d" % p
        try:
            _req(base + "/api/engine/stop", body={}, headers=auth())
            log("stop_strata: engine/stop on %d" % p)
        except Exception:  # noqa: BLE001
            try:
                st = _json_get(base + "/api/native", headers=auth())
                for i in st.get("instances") or []:
                    try:
                        _req(base + "/api/native/instances/%s/unload" % i.get("id"),
                             body={}, headers=auth())
                    except Exception:  # noqa: BLE001
                        pass
                log("stop_strata: native unload on %d" % p)
            except Exception as exc:  # noqa: BLE001
                log("stop_strata: control-хост %d: %s" % (p, exc))
        if _vram_settled(6):
            return wait_vram()
    else:
        log("stop_strata: control-порт недоступен")
    killed = kill_strata_engines()
    if killed:
        log("stop_strata: kill движка: %s" % ",".join(killed))
        return wait_vram(deadline_s=15) >= 0
    return wait_vram()

def low_prio():
    script = S.get("low_prio_script")
    if not script:
        return
    try:
        subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                        "-File", script], timeout=15, creationflags=CNW)
    except Exception as exc:  # noqa: BLE001
        log("low_prio: %s" % exc)

def wait_port(url, seconds=60):
    t0 = time.time()
    while time.time() - t0 < seconds:
        if alive(url, timeout=1):
            return True
        time.sleep(2)
    return False

def start_backend(provider):
    """Автоподъём Ollama при простое; llama-server — по настройке auto_start."""
    cfg = S["providers"].get(provider) or {}
    if cfg.get("cloud"):
        return True
    base = cfg.get("base", "")
    if alive(base + "/api/version") or alive(base + "/v1/models"):
        return True
    exe = "ollama" if provider == "ollama" else cfg.get("exe", "")
    if not exe or not (provider == "ollama" or cfg.get("auto_start")):
        return False
    import shutil
    exe = shutil.which(exe) or exe
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        subprocess.Popen([exe, "serve" if provider == "ollama" else ""],
                         cwd=cfg.get("cwd") or None, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags)
    except Exception as exc:  # noqa: BLE001
        log("start_backend %s: %s" % (provider, exc))
        return False
    return wait_port(base + ("/api/version" if cfg.get("type") == "ollama" else "/v1/models"))

def ensure_memory(provider):
    """Mutual Exclusion: одна тяжёлая модель в памяти (64 ГБ RAM + 16 ГБ VRAM)."""
    cfg = S.get("providers", {}).get(provider) or {}
    if cfg.get("cloud") or not cfg.get("enabled", True):
        return
    with LOCK:
        if provider == "strata":
            if evict_ollama():
                bump("mem_switches", "ollama->strata")
        elif live_control_port():
            if stop_strata():
                bump("mem_switches", "strata->%s" % provider)

def ensure_strata_loaded(model):
    p = live_control_port()
    if not p:
        if strata_alive() or _port_pid(18500):
            _stop_strata_cli()
        if _start_strata_app():
            p = live_control_port()
        if not p:
            log("ensure_strata_loaded: host недоступен, свитч невозможен")
            return True
    base = "http://127.0.0.1:%d" % p
    st = _json_get(base + "/api/native", headers=auth())
    installed = (st.get("installed") or {}).get("models") or []
    target = model
    for m in installed:
        if str(model).strip() in (str(m.get("model")), str(m.get("model_name"))):
            target = str(m.get("model"))
            break
    insts = st.get("instances") or []
    loaded = next((i.get("model") for i in insts if i.get("status") == "ready"), None)
    if loaded and str(loaded).strip() == target.strip():
        return True
    for i in insts:
        try:
            _req(base + "/api/native/instances/%s/unload" % i.get("id"),
                 body={}, headers=auth())
        except Exception:  # noqa: BLE001
            pass
    wait_vram()
    state = None
    try:
        jid = None
        for _ in range(30):
            st = _json_get(base + "/api/native", headers=auth())
            if any(x.get("state") == "running" for x in (st.get("jobs") or [])):
                time.sleep(2)
                continue
            try:
                with _req(base + "/api/native/operations",
                          body={"kind": "load", "args": {"model": target}},
                          headers=auth(), timeout=30) as jr:
                    jid = (json.loads(jr.read().decode("utf-8")) or {}).get("id")
                break
            except Exception as exc:  # noqa: BLE001
                if getattr(exc, "code", None) == 409 or "409" in str(exc):
                    time.sleep(2)
                    continue
                raise
        deadline = time.time() + int(S.get("strata_load_wait", 900))
        while jid and time.time() < deadline:
            st = _json_get(base + "/api/native", headers=auth())
            j = next((x for x in (st.get("jobs") or []) if x.get("id") == jid), None)
            if j and j.get("state") in ("done", "error", "cancelled"):
                state = j.get("state")
                log("load %s: %s" % (target, state))
                break
            time.sleep(2)
    except Exception as exc:  # noqa: BLE001
        log("ensure_strata_loaded: %s" % exc)
        state = "error"
    _sync_kilo_key()
    low_prio()
    return state != "error"

def _sync_kilo_key():
    key = strata_key()
    p = os.path.expandvars(str(S.get("kilo_jsonc", "")))
    if not key or not p:
        return
    try:
        with open(p, "r", encoding="utf-8") as fh:
            txt = fh.read()
        new, n = re.subn(r'("apiKey"\s*:\s*")[^"]*(")', r"\g<1>%s\g<2>" % key, txt, count=1)
        if n and new != txt:
            with open(p + ".bak", "w", encoding="utf-8") as fh:
                fh.write(txt)
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(new)
            log("kilo.jsonc key synced")
    except Exception as exc:  # noqa: BLE001
        log("sync_kilo_key: %s" % exc)

def route_provider(model):
    """Вернуть (provider, clean_model) или (None, model), если маршрута нет.
    09.12.2026 (K1/K2/B6): никакого молчаливого слива неизвестных моделей в
    default_provider — честная ошибка лучше чужого 503/404 от strata."""
    providers = S.get("providers", {})
    if isinstance(model, str) and ":" in model:
        pre, rest = model.split(":", 1)
        if pre in providers and providers[pre].get("enabled", True):
            return pre, rest
    p = (S.get("model_routing") or {}).get(str(model or ""))
    if p in providers and providers[p].get("enabled", True):
        return p, model
    return None, model

def kilo_auth_key(auth_id="1"):
    """Ключ облачного провайдера из хранилища Kilo (~/.local/share/kilo/auth.json)."""
    path = os.path.expandvars(str(S.get("kilo_auth")
                                   or "%USERPROFILE%\\.local\\share\\kilo\\auth.json"))
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return str((json.load(fh).get(str(auth_id)) or {}).get("key") or "")
    except Exception:  # noqa: BLE001
        return ""

def provider_headers(name):
    cfg = S["providers"].get(name) or {}
    key = str(cfg.get("key") or "") or (os.environ.get(cfg.get("key_env", ""), ""))
    if name == "strata":
        key = key or strata_key()
    elif cfg.get("key_source") == "kilo_auth":
        key = key or kilo_auth_key(cfg.get("auth_id") or "1")
    return {"Authorization": "Bearer %s" % key} if key else {}

def models_list():
    """TTL-кэш 6 с вокруг живого опроса провайдеров (B7)."""
    return _cached("models", 6.0, _models_list_uncached)

def _models_list_uncached():
    """Реальные модели провайдеров. Недоступный провайдер просто не даёт моделей —
    фейковых записей «(недоступен)» не создаём (доступность видна в
    /gateway/status: providers[].available и в карточке «Провайдеры» слева)."""
    models = []
    for name, cfg in (S.get("providers") or {}).items():
        cloud = bool(cfg.get("cloud"))
        try:
            if cfg.get("type") == "ollama":
                data = _json_get(cfg["base"] + "/api/tags", timeout=5)
                for m in data.get("models") or []:
                    models.append({"name": "%s:%s" % (name, m.get("name")),
                                   "provider": name, "model": m.get("name"), "cloud": cloud})
            else:
                data = _json_get(cfg["base"] + "/v1/models", timeout=5,
                                 headers=provider_headers(name))
                for m in data.get("data") or []:
                    models.append({"name": "%s:%s" % (name, m.get("id")),
                                   "provider": name, "model": m.get("id"), "cloud": cloud})
        except Exception:  # noqa: BLE001
            continue
    try:
        p = live_control_port()
        if p and (S.get("providers") or {}).get("strata", {}).get("enabled", True):
            st = _json_get("http://127.0.0.1:%d/api/native" % p, timeout=5, headers=auth())
            have = {str(m.get("name")) for m in models if m.get("provider") == "strata"}
            for im in (st.get("installed") or {}).get("models") or []:
                mid = str(im.get("model") or "")
                mname = str(im.get("model_name") or mid)
                if mid and ("strata:" + mname) not in have:
                    models.append({"name": "strata:" + mname, "provider": "strata",
                                   "model": mname, "cloud": False})
    except Exception:  # noqa: BLE001
        pass
    return models





def _provider_alive(name, cfg):
    url = cfg["base"] + ("/api/version" if cfg.get("type") == "ollama" else "/v1/models")
    try:
        _json_get(url, timeout=2, headers=provider_headers(name))
        return True
    except Exception:  # noqa: BLE001
        return False

def router_status():
    """TTL-кэш 5 с: hw/loaded-опросы дорогие (WMI/ps), UI зовёт их часто (B7)."""
    return _cached("status", 5.0, _router_status_uncached)

def _router_status_uncached():
    procs = engine_processes()
    loaded = get_loaded_models()
    return {
        "program": "llm_router", 
        "version": S.get("version"), 
        "port": PORT,
        "default": S.get("default_provider"),
        "control_port": live_control_port(),
        "vram_used_mib": vram_used_mib(),
        "ollama_active": ollama_active_model(),
        "loaded_models": loaded,
        "providers": [
            {
                "name": n, 
                "type": c.get("type"), 
                "base": c.get("base"),
                "cloud": bool(c.get("cloud")),
                "available": bool(c.get("cloud") or _provider_alive(n, c)),
                "running": any(p["ProcessName"] == _get_engine_name(n) for p in procs)
            }
            for n, c in (S.get("providers") or {}).items()
        ]
    }

def to_openai(body):
    opts = body.get("options") or {}
    msgs = body.get("messages")
    if msgs is None and body.get("prompt") is not None:
        msgs = [{"role": "user", "content": body["prompt"]}]
    o = {"model": body.get("model"), "messages": msgs or [],
         "stream": bool(body.get("stream"))}
    for src, dst in (("temperature", "temperature"), ("top_p", "top_p"),
                     ("num_predict", "max_tokens"), ("seed", "seed")):
        if src in opts:
            o[dst] = opts[src]
    for k in ("tools", "tool_choice", "functions", "function_call",
              "parallel_tool_calls", "response_format", "max_tokens",
              "temperature", "top_p", "stop", "presence_penalty",
              "frequency_penalty", "seed", "user"):
        if k in body:
            o[k] = body[k]
    return o

ASYNC_CMDS = {"model_switch", "memory_free"}
UI_TASKS = {}


def _selftest_port_up():
    import socket
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=2):
            return True
    except OSError:
        return False

def _selftest_http(path, method="GET", body=None, timeout=5):
    try:
        url = "http://127.0.0.1:%d%s" % (PORT, path)
        if method == "GET":
            _json_get(url, timeout=timeout)
        else:
            _req(url, body or {}, timeout=timeout)
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:150]

def _selftest_provider(name, cfg):
    """Наличие бинарника/пути и живой базы для провайдера."""
    if not cfg.get("enabled", True):
        return True, "disabled"
    if cfg.get("cloud"):
        return True, "cloud"
    base = cfg.get("base") or ""
    if name == "ollama":
        exe = shutil.which("ollama")
        return bool(exe) or alive(base + "/api/version", 2), "exe=%s" % exe
    if name == "strata":
        cmd = S.get("strata_cmd") or default_strata_cmd()
        return os.path.isfile(cmd), "launcher=%s profile=%s" % (
            os.path.isfile(cmd), S.get("strata_profile") or "app-1")
    if cfg.get("exe"):
        exe = cfg.get("exe") or ""
        return bool(shutil.which(exe) or os.path.isfile(exe)), "exe=%s" % exe
    return bool(base), base

def run_self_test(mode="fast"):
    """Самодиагностика роутера: fast (сухо, без VRAM) / full (живой, с apply)."""
    mode = (mode or "fast").lower()
    checks = []

    def add(name, ok, detail=""):
        checks.append({"name": name, "ok": bool(ok),
                       "level": "green" if ok else "red",
                       "detail": str(detail)[:300]})

    add("порт %d" % PORT, _selftest_port_up(), "bind=%s" % S.get("bind_host"))
    for ep in ("/gateway/status", "/v1/models", "/api/tags", "/ui/hw"):
        ok, d = _selftest_http(ep, timeout=15)
        add("HTTP %s" % ep, ok, d)
    try:
        v = vram_used_mib()
        add("датчик VRAM", v is not None, "%s MiB" % v)
    except Exception as exc:  # noqa: BLE001
        add("датчик VRAM", False, str(exc)[:150])
    try:
        r, c = ram_stats(), cpu_pct()
        add("датчики RAM/CPU", r is not None and c is not None, "ram=%s cpu=%s" % (r, c))
    except Exception as exc:  # noqa: BLE001
        add("датчики RAM/CPU", False, str(exc)[:150])
    for name, cfg in (S.get("providers") or {}).items():
        ok, d = _selftest_provider(name, cfg)
        add("провайдер %s" % name, ok, d)
    inst_dir = os.path.expandvars(str(S.get("native_instances_dir", "")))
    try:
        newest = max((os.path.getmtime(os.path.join(inst_dir, f))
                      for f in os.listdir(inst_dir)), default=0)
    except OSError:
        newest = 0
    add("ключ Strata", bool(strata_key()),
        "свежий=%s" % (time.strftime("%H:%M:%S", time.localtime(newest)) if newest else "нет"))
    add("лог-каталог", os.path.isdir(LOG_DIR), LOG_DIR)
    api_in, api_out = os.path.join(HERE, "api", "in"), os.path.join(HERE, "api", "out")
    add("ротор api/in|out", os.path.isdir(api_in) and os.path.isdir(api_out), "in|out")
    try:
        dry = to_openai({"model": "self_test", "messages": [],
                         "tools": [{"type": "function",
                                    "function": {"name": "self_test"}}],
                         "tool_choice": "auto"})
        add("tools dry: tools", "tools" in dry,
            "ok" if "tools" in dry else "потеряны")
        add("tools dry: tool_choice", "tool_choice" in dry,
            dry.get("tool_choice", "потерян"))
    except Exception as exc:  # noqa: BLE001
        add("tools dry: tools", False, str(exc)[:150])
        add("tools dry: tool_choice", False, str(exc)[:150])
    fname = "selftest_%d.json" % int(time.time() * 1000)
    try:
        with open(os.path.join(api_in, fname), "w", encoding="utf-8") as fh:
            json.dump({"cmd": "schema"}, fh)
        add("file API write", True, fname)
    except Exception as exc:  # noqa: BLE001
        add("file API write", False, str(exc)[:150])
    got = None
    for _ in range(25):
        p = os.path.join(api_out, fname)
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as fh:
                    got = json.load(fh)
            except Exception:  # noqa: BLE001
                got = None
            break
        time.sleep(0.2)
    add("file API read", got is not None,
        fname if got is not None else "нет ответа")
    add("file API ok", bool(got and got.get("ok")),
        json.dumps(got, ensure_ascii=False)[:200] if got else "пусто")
    kp = os.path.expandvars(str(S.get("kilo_jsonc", "")))
    try:
        with open(kp, encoding="utf-8") as fh:
            ktxt = fh.read()
    except Exception:  # noqa: BLE001
        ktxt = ""
    add("kilo.jsonc baseURL 11510", "http://127.0.0.1:11510/v1" in ktxt,
        kp or "путь не задан")
    add("kilo.jsonc model 3/qwen3.8", "3/qwen3.8-flash-next-iq2_xs" in ktxt,
        "model 3/qwen3.8" if "3/qwen3.8-flash-next-iq2_xs" in ktxt else "не найден")

    if mode == "full":
        testers = [n for n, c in (S.get("providers") or {}).items()
                   if not c.get("cloud") and c.get("enabled", True)]
        name = "strata" if "strata" in testers else (testers[0] if testers else S.get("default_provider"))
        cfg = (S.get("providers") or {}).get(name) or {}
        base = cfg.get("base") or ""
        model = ""
        for m in models_list():
            if m.get("provider") == name and m.get("model"):
                mm = str(m.get("model"))
                if "embed" not in mm.lower():
                    model = mm
                    break
        if not model and name == "strata":
            model = "qwen3.8-flash-next-iq2_xs"
        v0 = vram_used_mib()
        try:
            started = start_backend(name) if name == "ollama" else start_server(name)
        except Exception as exc:  # noqa: BLE001
            started = False
            add("full server_start %s" % name, False, str(exc)[:150])
        else:
            add("full server_start %s" % name, bool(started), "")
        if base:
            up = False
            for _ in range(30):
                try:
                    _json_get(base + ("/api/version" if cfg.get("type") == "ollama"
                                      else "/v1/models"), timeout=2,
                              headers=provider_headers(name))
                    up = True
                    break
                except Exception:  # noqa: BLE001
                    time.sleep(1)
            add("full port %s" % name, up, base)
        try:
            if name == "strata":
                switched = ensure_strata_loaded(model)
            else:
                ensure_memory(name)
                switched = True
        except Exception as exc:  # noqa: BLE001
            switched = False
            add("full model_switch %s" % model, False, str(exc)[:150])
        else:
            add("full model_switch %s" % model, bool(switched), model)
        low_prio()
        target = {"strata": "strata", "ollama": "ollama", "llamacpp": "llama-server"}.get(name, name)
        prio = "—"
        for _ in range(5):
            procs = engine_processes()
            prio = next((p.get("Priority") for p in procs if p.get("ProcessName") == target), "—")
            if prio != "—":
                break
            time.sleep(1)
        add("full приоритет BelowNormal", prio in ("BelowNormal", "Background", "Idle"),
            "%s=%s" % (target, prio))
        probe_ok = False
        probe_detail = ""
        try:
            if cfg.get("type") == "ollama":
                url = base + "/api/chat"
                body = {"model": model, "stream": False,
                        "messages": [{"role": "user", "content": "ping"}],
                        "options": {"num_predict": 8}}
            else:
                url = base + "/v1/chat/completions"
                body = {"model": model, "max_tokens": 8,
                        "messages": [{"role": "user", "content": "ping"}]}
            resp = _req(url, body, timeout=30, headers=provider_headers(name))
            data = json.loads(resp.read().decode("utf-8"))
            probe_ok = bool(data)
            probe_detail = "ok"
        except Exception as exc:  # noqa: BLE001
            probe_detail = str(exc)[:150]
        add("full probe_chat %s" % model, probe_ok, probe_detail)
        tools_http = False
        tools_finish = False
        tools_calls = False
        tools_name = False
        tools_detail = ""
        try:
            tb = {"model": model,
                  "messages": [{"role": "user",
                                "content": "Use the get_time tool to get the current time. Call it now."}],
                  "tools": [{"type": "function",
                             "function": {"name": "get_time", "description": "Get current time"}}],
                  "tool_choice": "auto", "max_tokens": 64, "temperature": 0}
            resp = _req("http://127.0.0.1:%d/v1/chat/completions" % PORT, tb, timeout=60)
            data = json.loads(resp.read().decode("utf-8"))
            tools_http = True
            ch = (data.get("choices") or [{}])[0]
            tools_finish = ch.get("finish_reason") == "tool_calls"
            tc = ((ch.get("message") or {}).get("tool_calls") or [])
            tools_calls = bool(tc)
            tools_name = bool(tc) and (tc[0].get("function") or {}).get("name") == "get_time"
            tools_detail = json.dumps(data, ensure_ascii=False)[:200]
        except Exception as exc:  # noqa: BLE001
            tools_detail = str(exc)[:150]
        add("tools live: HTTP", tools_http, "" if tools_http else tools_detail)
        add("tools live: finish_reason", tools_finish, "" if tools_finish else tools_detail)
        add("tools live: tool_calls", tools_calls, "" if tools_calls else tools_detail)
        add("tools live: function", tools_name, "" if tools_name else tools_detail)
        v_loaded = vram_used_mib()
        stopped_by_unload = False
        skip_stop = name == "strata" and not S.get("self_test_stop_strata")
        if skip_stop:
            add("full model_unload %s" % model, True,
                "пропущено: защита Strata (fault-lock)")
        else:
            try:
                unloaded = unload_model(model)
            except Exception as exc:  # noqa: BLE001
                unloaded = False
                add("full model_unload %s" % model, False, str(exc)[:150])
            else:
                if not unloaded and name == "strata" and not live_control_port():
                    stopped_by_unload = bool(stop_server(name))
                    add("full model_unload %s" % model, stopped_by_unload,
                        "через server_stop (control-порт недоступен)")
                else:
                    add("full model_unload %s" % model, bool(unloaded), model)
        if skip_stop:
            add("full VRAM освобождена", True,
                "пропущено: Strata не останавливалась")
        else:
            vram_ok = False
            for _ in range(20):
                time.sleep(1)
                v = vram_used_mib()
                if v < 0 or v <= max(0, v_loaded - 500):
                    vram_ok = True
                    break
            add("full VRAM освобождена", vram_ok,
                "loaded=%s after=%s MiB" % (v_loaded, vram_used_mib()))
        if skip_stop:
            stopped = False
            add("full server_stop %s" % name, True,
                "пропущено: защита Strata (fault-lock)")
        else:
            try:
                stopped = True if stopped_by_unload else stop_server(name)
            except Exception as exc:  # noqa: BLE001
                stopped = False
                add("full server_stop %s" % name, False, str(exc)[:150])
            else:
                add("full server_stop %s" % name, bool(stopped),
                    "уже остановлен (unload)" if stopped_by_unload else name)
        if name == "strata" and stopped:
            try:
                start_server("strata")
            except Exception:  # noqa: BLE001
                pass

    return {"ok": all(c["ok"] for c in checks), "mode": mode,
            "passed": sum(1 for c in checks if c["ok"]), "total": len(checks),
            "checks": checks}


def _restart_router():
    import sys
    time.sleep(0.5)
    try:
        os.chdir(HERE)
        os.execv(sys.executable, [sys.executable, "-X", "utf8",
                                  os.path.join(HERE, "llm_router.py")])
    except Exception as exc:  # noqa: BLE001
        log("restart: %s" % exc)
        os._exit(1)


def ui_dispatch(cmd):
    """HTTP-мост к реестру команд адаптера (тот же закон писаря: write только с apply)."""
    import llm_router_api_adapter as ad
    api = ad.build_api()
    name = str(cmd.get("cmd") or "")
    if name == "cmd_status":
        t = UI_TASKS.get(str(cmd.get("task") or ""))
        return {"ok": bool(t), "task": cmd.get("task"),
                "status": (t or {}).get("status", "error"), "result": (t or {}).get("result")}
    entry = api.commands.get(name)
    if entry is None:
        return {"ok": False, "error": "unknown cmd", "known": sorted(api.commands)}
    handler, read = entry
    if not read and cmd.get("apply") is not True:
        return {"ok": False, "dry_run": True, "error": "write-команда: нужен apply: true"}
    if name in ASYNC_CMDS:
        return _ui_async(name, handler, cmd)
    try:
        res = handler(cmd)
    except Exception as exc:  # noqa: BLE001
        res = {"ok": False, "error": str(exc)[:200]}
    return res if isinstance(res, dict) and "ok" in res else {"ok": True, "result": res}


def _ui_async(name, handler, cmd):
    """Долгая write-команда: сразу «Выполняется…», работа в потоке, прогресс в живом логе."""
    task = "%s-%s" % (name, datetime.datetime.now().strftime("%H%M%S%f"))
    UI_TASKS[task] = {"cmd": name, "status": "Выполняется…"}
    done = threading.Event()

    def monitor():
        while not done.wait(3):
            try:
                log("async %s: выполняется, VRAM %s MiB (task %s)" % (name, vram_used_mib(), task))
            except Exception:  # noqa: BLE001
                log("async %s: выполняется… (task %s)" % (name, task))

    def worker():
        log("async %s: Выполняется… (task %s)" % (name, task))
        t0 = time.time()
        try:
            res = handler(cmd)
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "error": str(exc)[:200]}
        UI_TASKS[task] = {"cmd": name, "status": "done", "result": res,
                          "seconds": round(time.time() - t0, 1)}
        done.set()
        log("async %s: завершено за %.1f с (task %s) → %s" % (
            name, time.time() - t0, task, json.dumps(res, ensure_ascii=False)[:200]))

    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=monitor, daemon=True).start()
    return {"ok": True, "async": True, "task": task, "status": "Выполняется…"}


def _key(cfg, name):
    return provider_headers(name).get("Authorization")

def _account_stream(provider, resp):
    """Проксировать поток и учесть usage СТРОГО ОДИН РАЗ (B4): последний чанк с
    usage (SSE include_usage) или финальный Ollama done+eval_count. Учёт — в
    finally, поэтому закрытие генератора на середине не даёт двойного счёта."""
    last = None
    try:
        for raw in resp:
            yield raw
            try:
                line = raw.decode("utf-8", "replace").strip()
            except Exception:  # noqa: BLE001
                continue
            if not line:
                continue
            if line.startswith("data:"):
                line = line[5:].strip()
                if not line or line == "[DONE]":
                    continue
            try:
                obj = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(obj, dict):
                continue
            u = obj.get("usage")
            if isinstance(u, dict) and (u.get("prompt_tokens") or u.get("completion_tokens")):
                last = u
            elif obj.get("done") and (obj.get("eval_count") or obj.get("prompt_eval_count")):
                last = {"prompt_tokens": obj.get("prompt_eval_count") or 0,
                        "completion_tokens": obj.get("eval_count") or 0}
    finally:
        if last:
            try:
                account_usage(provider, last)
            except Exception:  # noqa: BLE001
                pass
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass

def _sse_to_ndjson(provider, resp, model):
    """OpenAI SSE -> Ollama NDJSON; usage учитывается один раз (B3)."""
    last = None
    try:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            try:
                d = json.loads(payload)
            except Exception:  # noqa: BLE001
                continue
            u = d.get("usage")
            if isinstance(u, dict) and (u.get("prompt_tokens") or u.get("completion_tokens")):
                last = u
            delta = ((d.get("choices") or [{}])[0]).get("delta") or {}
            c = delta.get("content") or ""
            th = delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thinking") or ""
            if c or th:
                msg = {"role": "assistant", "content": c}
                if th:
                    msg["thinking"] = th
                yield (json.dumps({"model": model, "message": msg, "done": False},
                                  ensure_ascii=False) + "\n").encode("utf-8")
        yield (json.dumps({"model": model, "message": {"role": "assistant", "content": ""},
                           "done": True, "done_reason": "stop"}, ensure_ascii=False)
               + "\n").encode("utf-8")
    finally:
        if last:
            try:
                account_usage(provider, last)
            except Exception:  # noqa: BLE001
                pass
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass

def _ollama_to_sse(provider, resp, model):
    """Ollama NDJSON -> OpenAI SSE для stream=true клиента OpenAI (B2)."""
    last = None
    try:
        for raw in resp:
            try:
                line = raw.decode("utf-8", "replace").strip()
            except Exception:  # noqa: BLE001
                continue
            if not line:
                continue
            try:
                d = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(d, dict):
                continue
            if d.get("done") and (d.get("eval_count") or d.get("prompt_eval_count")):
                last = {"prompt_tokens": d.get("prompt_eval_count") or 0,
                        "completion_tokens": d.get("eval_count") or 0}
            msg = d.get("message") or {}
            c = msg.get("content") or d.get("response") or ""
            th = msg.get("thinking") or ""
            if c or th:
                delta = {"content": c}
                if th:
                    delta["reasoning_content"] = th
                chunk = {"id": "chatcmpl-router", "object": "chat.completion.chunk",
                         "model": model,
                         "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
                yield ("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode("utf-8")
            if d.get("done"):
                chunk = {"id": "chatcmpl-router", "object": "chat.completion.chunk",
                         "model": model,
                         "choices": [{"index": 0, "delta": {},
                                      "finish_reason": d.get("done_reason") or "stop"}]}
                yield ("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode("utf-8")
                yield b"data: [DONE]\n\n"
                break
    finally:
        if last:
            try:
                account_usage(provider, last)
            except Exception:  # noqa: BLE001
                pass
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass

def handle_chat(body, client_fmt):
    """client_fmt: 'openai' (/v1/chat/completions) или 'ollama' (/api/chat, /api/generate)."""
    provider, clean = route_provider(body.get("model"))
    if not provider:
        msg = "модель не маршрутизирована: %s" % (body.get("model") or "")
        return 404, "application/json; charset=utf-8", [json.dumps(
            {"error": msg}, ensure_ascii=False).encode("utf-8")]
    cfg = S["providers"].get(provider) or {}
    base = cfg.get("base", "")
    bump("requests", provider)
    ensure_memory(provider)
    if provider == "strata":
        if not strata_server_up():
            msg = "strata не поднята: запустите %s (profile %s)" % (
                S.get("strata_cmd") or default_strata_cmd(),
                S.get("strata_profile") or "app-1")
            return 503, "application/json; charset=utf-8", [json.dumps(
                {"error": msg}, ensure_ascii=False).encode("utf-8")]
        ensure_strata_loaded(clean)
    elif not cfg.get("cloud"):
        if not start_backend(provider):
            return 503, "application/json; charset=utf-8", [json.dumps(
                {"error": "%s не поднят" % provider}, ensure_ascii=False).encode("utf-8")]
    o = to_openai({**body, "model": clean})
    hdr = dict(provider_headers(provider))
    stream = bool(body.get("stream"))
    if cfg.get("type") == "ollama":
        ep = "/api/chat" if client_fmt == "ollama" or o.get("messages") else "/api/generate"
        r = _req(base + ep, {**o, "stream": stream}, headers=hdr)
        if stream:
            if client_fmt == "ollama":
                return 200, "application/x-ndjson; charset=utf-8", _account_stream(provider, r)
            # B2: OpenAI-клиент + stream на Ollama-бэкенде — NDJSON->SSE, без r.read().
            return 200, "text/event-stream; charset=utf-8", _ollama_to_sse(provider, r, o["model"])
        data = json.loads(r.read().decode("utf-8"))
        account_usage(provider, {"prompt_tokens": data.get("prompt_eval_count") or 0,
                                 "completion_tokens": data.get("eval_count") or 0})
        if client_fmt == "openai":
            return 200, "application/json; charset=utf-8", [json.dumps(
                {"model": o["model"], "choices": [{"message": {"role": "assistant",
                 "content": (data.get("message") or {}).get("content") or ""},
                 "finish_reason": data.get("done_reason") or "stop"}],
                 "usage": {"prompt_tokens": data.get("prompt_eval_count") or 0,
                           "completion_tokens": data.get("eval_count") or 0}},
                ensure_ascii=False).encode("utf-8")]
        return 200, "application/json; charset=utf-8", [json.dumps(
            data, ensure_ascii=False).encode("utf-8")]
    if stream:
        so = o.get("stream_options") or {}
        so["include_usage"] = True
        o["stream_options"] = so
    resp = _req(base + "/v1/chat/completions", o, headers=hdr)
    if stream:
        if client_fmt == "openai":
            return 200, "text/event-stream; charset=utf-8", _account_stream(provider, resp)
        return 200, "application/x-ndjson; charset=utf-8", _sse_to_ndjson(provider, resp, o["model"])
    data = json.loads(resp.read().decode("utf-8"))
    account_usage(provider, data.get("usage") or {})
    if client_fmt == "openai":
        return 200, "application/json; charset=utf-8", [json.dumps(
            data, ensure_ascii=False).encode("utf-8")]
    ch = (data.get("choices") or [{}])[0]
    u = data.get("usage") or {}
    return 200, "application/json; charset=utf-8", [json.dumps(
        {"model": o["model"],
         "message": {"role": "assistant",
                     "content": (ch.get("message") or {}).get("content") or ""},
         "done": True, "done_reason": ch.get("finish_reason") or "stop",
         "prompt_eval_count": u.get("prompt_tokens") or 0,
         "eval_count": u.get("completion_tokens") or 0},
        ensure_ascii=False).encode("utf-8")]

class Router(BaseHTTPRequestHandler):
    # 09.12.2026: снять Nagle/delayed-ACK — мелкие SSE-чанки уходят сразу.
    disable_nagle_algorithm = True

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        global S
        S = load_settings()
        path = self.path.split("?")[0].rstrip("/")
        _home_req(self, "GET", path)
        if path in ("/api/tags", "/v1/models", "/models"):
            m = models_list()
            self._json({"models": m,
                        "data": [{"id": x.get("name"), "object": "model"} for x in m]})
        elif path == "/api/version":
            self._json({"version": "llm_router/" + str(S.get("version", "V1.0"))})
        elif path == "/gateway/status":
            self._json(router_status())
        elif path == "/api/ps":
            try:
                self._json(_json_get(S["ollama_base"] + "/api/ps", timeout=5))
            except Exception as exc:  # noqa: BLE001
                self._json({"error": str(exc)[:150]}, 503)
        elif path == "/ui/hw":
            self._json(ui_dispatch({"cmd": "hw_stats"}))
        elif path == "/ui/logs":
            q = self.path.split("?", 1)[1] if "?" in self.path else ""
            lines_n, flt = 50, ""
            for kv in q.split("&"):
                if kv.startswith("lines="):
                    lines_n = min(int(kv[6:]), 200)
                elif kv.startswith("filter="):
                    flt = kv[7:].replace("%20", " ")
            try:
                with open(os.path.join(LOG_DIR, "llm_router.log"), "r", encoding="utf-8") as fh:
                    rows = fh.read().splitlines()
            except OSError:
                rows = []
            if flt:
                rows = [r for r in rows if flt.lower() in r.lower()]
            self._json({"ok": True, "log": rows[-lines_n:]})
        elif path == "/api/self_test":
            q = self.path.split("?", 1)[1] if "?" in self.path else ""
            mode = "fast"
            for kv in q.split("&"):
                if kv.startswith("mode="):
                    mode = kv[5:] or "fast"
            self._json(run_self_test(mode))
        elif path in ("", "/"):
            html = os.path.join(HERE, "ui", "index.html")
            if os.path.isfile(html):
                try:
                    with open(html, "rb") as fh:
                        page = fh.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Content-Length", str(len(page)))
                    self.end_headers()
                    self.wfile.write(page)
                except OSError as exc:  # noqa: BLE001
                    self._json({"error": "ui: %s" % exc}, 500)
                return
            self._json({"ok": True, "program": "llm_router",
                        "default": S.get("default_provider"),
                        "providers": list(S.get("providers") or {})})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):  # noqa: N802
        global S
        S = load_settings()
        path = self.path.split("?")[0].rstrip("/")
        _home_req(self, "POST", path)
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads((self.rfile.read(n) or b"").decode("utf-8")) or {}
        except Exception:  # noqa: BLE001
            body = {}
        if os.path.isfile(STOP_FILE):
            self._json({"error": "ROUTER_STOP: роутер остановлен"}, 503)
            return
        if path == "/ui/cmd":
            log("POST /ui/cmd cmd=%s" % body.get("cmd"))
            self._json(ui_dispatch(body))
            return
        if path == "/api/self_test":
            mode = str(body.get("mode") or "fast")
            if mode == "full" and body.get("apply") is not True:
                self._json({"ok": False, "dry_run": True,
                            "error": "self_test full: нужен apply: true"})
                return
            log("POST /api/self_test mode=%s" % mode)
            self._json(run_self_test(mode))
            return
        if path == "/api/restart":
            log("POST /api/restart")
            self._json({"ok": True, "restart": True})
            threading.Timer(0.5, _restart_router).start()
            return
        if path == "/api/embeddings":
            try:
                resp = _req(S["ollama_base"] + "/api/embeddings", body, timeout=60)
                self._json(json.loads(resp.read().decode("utf-8")))
            except Exception as exc:  # noqa: BLE001
                self._json({"error": "embeddings: %s" % str(exc)[:150]}, 503)
            return
        fmt = "openai" if path == "/v1/chat/completions" else "ollama"
        if path not in ("/v1/chat/completions", "/api/chat", "/api/generate"):
            self._json({"error": "unknown endpoint"}, 404)
            return
        log("POST %s model=%s" % (path, body.get("model")))
        try:
            code, ctype, chunks = handle_chat(body, fmt)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:200]
            except Exception:  # noqa: BLE001
                pass
            bump("errors")
            log("upstream %s: %s" % (exc.code, detail))
            self._json({"error": {"code": exc.code, "detail": detail}}, exc.code)
            return
        except Exception as exc:  # noqa: BLE001
            bump("errors")
            log("router error: %s" % exc)
            self._json({"error": str(exc)[:200]}, 500)
            return
        # B5: заголовки ушли — ошибку стрима не превращаем во второй JSON-ответ.
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            for ch in chunks:
                self.wfile.write(ch)
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            if _HL is not None:
                _HL.emit("LLM", "WARN", "llm_router", "response", "stream write closed: %s" % exc)
        finally:
            _close = getattr(chunks, "close", None)
            if _close:
                try:
                    _close()
                except Exception:  # noqa: BLE001
                    pass

    def log_message(self, fmt, *args):  # noqa: A003
        return

def main():
    if os.path.isfile(STOP_FILE):
        os.remove(STOP_FILE)
    bind_host = S.get("bind_host", "0.0.0.0")
    srv = None
    for _ in range(30):
        try:
            srv = ThreadingHTTPServer((bind_host, PORT), Router)
            break
        except OSError as exc:
            log("bind %s:%d: %s" % (bind_host, PORT, exc))
            time.sleep(1)
    if srv is None:
        return
    log("LLM_ROUTER LISTEN %s:%d default=%s providers=%s"
        % (bind_host, PORT, S.get("default_provider"), ",".join(S.get("providers") or {})))
    _auto_rotate_logs()
    try:
        import llm_router_api_adapter as ad
        ad.build_api().start()
        log("file API started in-process (api\\in|out)")
    except Exception as exc:  # noqa: BLE001
        log("file API start failed: %s" % exc)

    def rotator():
        while not os.path.isfile(STOP_FILE):
            time.sleep(86400)
            _auto_rotate_logs()
    threading.Thread(target=rotator, daemon=True).start()

    def stopper():
        while True:
            if os.path.isfile(STOP_FILE):
                log("LLM_ROUTER STOP по файлу ROUTER_STOP")
                srv.shutdown()
                break
            time.sleep(2)
    threading.Thread(target=stopper, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("LLM_ROUTER STOP (KeyboardInterrupt)")
    finally:
        srv.server_close()

if __name__ == "__main__":
    main()


# -*- coding: utf-8 -*-
r"""llm_router_api_adapter.py — тонкий адаптер файлового API llm_router.

Команды (класс Г, без окна): A: schema(каркас), status, models_list, log_tail;
B/E: provider_add, provider_edit, model_switch, memory_free — write, только с
"apply": true (защита каркаса), запись настроек с бэкапом pre_<метка> и
сохранением стиля исходного файла (newline='', indent, финальный \n если был).

Запуск (батник-сервер): python -X utf8 llm_router_api_adapter.py
"""
import json
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from llm_router_api import FileApi  # noqa: E402  (адаптер импортирует каркас)
import llm_router as engine  # noqa: E402

# Мягкий необязательный мост в home_log (D:\AI\tools\agent). Нет модуля — работаем локально.
try:
    _HL_PATH = r"D:\AI\tools\agent"
    if os.path.isdir(_HL_PATH) and _HL_PATH not in sys.path:
        sys.path.insert(0, _HL_PATH)
    import home_log as _HL  # noqa: E402
except ImportError:
    _HL = None

def reload_settings(api):
    try:
        engine.S = json.load(open(api.settings_path, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        engine.S = engine.load_settings()

_SEQ = 0
_SAVE_LOCK = threading.Lock()

def backup_settings(api):
    global _SEQ
    d = os.path.dirname(api.settings_path)
    stamp = time.strftime("%Y%m%d_%H%M%S") + "_%02d" % _SEQ
    _SEQ += 1
    try:
        with open(api.settings_path, "rb") as fh:
            raw = fh.read()
        with open(os.path.join(d, "settings.json.pre_%s" % stamp), "wb") as fh:
            fh.write(raw)
        return stamp
    except OSError as exc:
        if _HL is not None:
            _HL.emit("LLM", "ERROR", "llm_router", "settings", "backup settings: %s" % exc)
        return None

def save_settings(api, data):
    """Запись с сохранением стиля: newline='', indent как в исходнике, финальный \n только если был."""
    try:
        with open(api.settings_path, "rb") as fh:
            raw = fh.read()
    except OSError:
        raw = b""
    indent = 2
    for probe in (1, 4):
        if b"\n" + b" " * probe + b'"' in raw[:400]:
            indent = probe
            break
    tail_nl = raw[-1:] == b"\n"
    txt = json.dumps(data, ensure_ascii=False, indent=indent)
    if tail_nl:
        txt += "\n"
    # 09.12.2026 (B9): атомарная запись temp + os.replace под локом процесса.
    with _SAVE_LOCK:
        tmp = api.settings_path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            fh.write(txt)
        os.replace(tmp, api.settings_path)

def h_status(cmd):
    return {"ok": True, "status": engine.router_status()}

def h_models_list(cmd):
    return {"ok": True, "models": engine.models_list()}

def h_probe_models(cmd):
    """Опрос произвольного base URL: /api/tags (ollama) или /v1/models (openai)."""
    base = str(cmd.get("base") or "").rstrip("/")
    if not base:
        return {"ok": False, "error": "нужен base URL"}
    typ = str(cmd.get("type") or "openai")
    path = "/api/tags" if typ == "ollama" else "/v1/models"
    headers = {"Authorization": "Bearer %s" % cmd.get("key")} if cmd.get("key") else None
    try:
        data = engine._json_get(base + path, timeout=10, headers=headers)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "probe: %s" % str(exc)[:150], "url": base + path}
    raw = (data.get("models") or data.get("data")) if isinstance(data, dict) else None
    names = []
    for m in raw or []:
        name = m if isinstance(m, str) else (m.get("name") or m.get("id") if isinstance(m, dict) else "")
        if name:
            names.append(str(name))
    return {"ok": True, "base": base, "type": typ, "url": base + path, "models": names}

def h_log_tail(cmd):
    n = int(cmd.get("lines") or 20)
    try:
        with open(API.journal, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        lines = []
    flt = str(cmd.get("filter") or "")
    if flt:
        lines = [l for l in lines if flt in l]
    return {"ok": True, "journal": lines[-n:]}

def h_provider_add(cmd):
    data = json.load(open(API.settings_path, encoding="utf-8"))
    name = str(cmd.get("name") or "")
    if not name:
        return {"ok": False, "error": "нужен name провайдера"}
    if cmd.get("type", "openai") not in ("ollama", "openai"):
        return {"ok": False, "error": "type должен быть ollama|openai"}
    if name in data.get("providers", {}):
        return {"ok": False, "error": "провайдер уже есть: %s" % name}
    stamp = backup_settings(API)
    data.setdefault("providers", {})[name] = {
        "type": cmd.get("type", "openai"),
        "base": str(cmd.get("base") or ""),
        "key": str(cmd.get("key") or ""),
        "key_env": str(cmd.get("key_env") or ""),
        "auto_start": bool(cmd.get("auto_start")),
        "cloud": bool(cmd.get("cloud")),
    }
    save_settings(API, data)
    reload_settings(API)
    engine._invalidate("models", "status")
    return {"ok": True, "added": name, "backup": stamp}

def h_provider_edit(cmd):
    data = json.load(open(API.settings_path, encoding="utf-8"))
    name = str(cmd.get("name") or "")
    p = (data.get("providers") or {}).get(name)
    if p is None:
        return {"ok": False, "error": "нет провайдера: %s" % name}
    stamp = backup_settings(API)
    for k in ("type", "base", "key", "key_env", "auto_start", "cloud"):
        if k in cmd:
            p[k] = cmd[k]
    save_settings(API, data)
    reload_settings(API)
    engine._invalidate("models", "status")
    return {"ok": True, "edited": name, "backup": stamp}

def h_model_switch(cmd):
    data = json.load(open(API.settings_path, encoding="utf-8"))
    provider = str(cmd.get("provider") or "")
    if provider not in (data.get("providers") or {}):
        return {"ok": False, "error": "нет провайдера: %s" % provider}
    stamp = backup_settings(API)
    data["default_provider"] = provider
    model = str(cmd.get("model") or "")
    if model:
        data.setdefault("model_routing", {})[model] = provider
    save_settings(API, data)
    reload_settings(API)
    engine._invalidate("ollama_active", "models", "status")
    loaded = None
    if cmd.get("apply"):
        clean = model.split(":", 1)[1] if model.startswith(provider + ":") else model
        try:
            if provider == "strata":
                loaded = engine.ensure_strata_loaded(clean)
            elif not (data.get("providers") or {}).get(provider, {}).get("cloud"):
                engine.ensure_memory(provider)
                loaded = True
            else:
                loaded = True
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": "switch: %s" % str(exc)[:150]}
        engine._invalidate("ollama_active", "models", "status")
    return {"ok": bool(loaded) if cmd.get("apply") else True, "default": provider,
            "model": model, "routing": data.get("model_routing"), "backup": stamp}

def h_memory_free(cmd):
    target = str(cmd.get("target") or "")
    data = json.load(open(API.settings_path, encoding="utf-8"))
    cfg = (data.get("providers") or {}).get(target)
    if cfg is None:
        return {"ok": False, "error": "нет провайдера: %s" % target}
    if cfg.get("cloud"):
        return {"ok": False, "error": "cloud-провайдер памяти не занимает"}
    if target == "strata":
        stopped = engine.stop_strata()
        action = "strata engine/stop" if stopped else "strata не был жив"
    else:
        evicted = engine.evict_ollama()
        action = "ollama evict keep_alive=0" if evicted else "ollama ничего не держит"
    engine._invalidate("ollama_active", "status")
    return {"ok": True, "action": action, "vram_used_mib": engine.vram_used_mib(),
            "control_port": engine.live_control_port()}

_SECRET_KEYS = {"key", "api_key", "token", "secret", "password", "kilo_auth"}


def _mask_secrets(obj):
    """09.12.2026 (B8): не отдавать секреты через settings_get."""
    if isinstance(obj, dict):
        return {k: ("***" if str(k).lower() in _SECRET_KEYS else _mask_secrets(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask_secrets(x) for x in obj]
    return obj


def h_settings_get(cmd):
    return {"ok": True, "settings": _mask_secrets(
        json.load(open(API.settings_path, encoding="utf-8")))}

def h_settings_set(cmd):
    data = json.load(open(API.settings_path, encoding="utf-8"))
    kv = cmd.get("values")
    if not isinstance(kv, dict):
        return {"ok": False, "error": "values должен быть объектом {ключ: значение}"}
    stamp = backup_settings(API)
    data.update(kv)
    save_settings(API, data)
    reload_settings(API)
    return {"ok": True, "changed": sorted(kv), "backup": stamp}

def h_route_add(cmd):
    data = json.load(open(API.settings_path, encoding="utf-8"))
    model, provider = str(cmd.get("model") or ""), str(cmd.get("provider") or "")
    if provider not in (data.get("providers") or {}):
        return {"ok": False, "error": "нет провайдера: %s" % provider}
    stamp = backup_settings(API)
    data.setdefault("model_routing", {})[model] = provider
    save_settings(API, data)
    reload_settings(API)
    return {"ok": True, "route": {model: provider}, "backup": stamp}

def h_route_edit(cmd):
    data = json.load(open(API.settings_path, encoding="utf-8"))
    model = str(cmd.get("model") or "")
    r = data.get("model_routing") or {}
    if model not in r:
        return {"ok": False, "error": "нет маршрута: %s" % model}
    provider = str(cmd.get("provider") or "")
    if provider not in (data.get("providers") or {}):
        return {"ok": False, "error": "нет провайдера: %s" % provider}
    stamp = backup_settings(API)
    r[model] = provider
    save_settings(API, data)
    reload_settings(API)
    return {"ok": True, "route": {model: provider}, "backup": stamp}

def h_route_delete(cmd):
    data = json.load(open(API.settings_path, encoding="utf-8"))
    model = str(cmd.get("model") or "")
    r = data.get("model_routing") or {}
    if model not in r:
        return {"ok": False, "error": "нет маршрута: %s" % model}
    stamp = backup_settings(API)
    del r[model]
    save_settings(API, data)
    reload_settings(API)
    return {"ok": True, "deleted": model, "backup": stamp}

def h_provider_delete(cmd):
    data = json.load(open(API.settings_path, encoding="utf-8"))
    name = str(cmd.get("name") or "")
    if name not in (data.get("providers") or {}):
        return {"ok": False, "error": "нет провайдера: %s" % name}
    stamp = backup_settings(API)
    del data["providers"][name]
    for m, p in list((data.get("model_routing") or {}).items()):
        if p == name:
            del data["model_routing"][m]
    save_settings(API, data)
    reload_settings(API)
    engine._invalidate("models", "status")
    return {"ok": True, "deleted": name, "backup": stamp}

def h_provider_toggle(cmd):
    data = json.load(open(API.settings_path, encoding="utf-8"))
    name = str(cmd.get("name") or "")
    p = (data.get("providers") or {}).get(name)
    if p is None:
        return {"ok": False, "error": "нет провайдера: %s" % name}
    stamp = backup_settings(API)
    p["enabled"] = bool(cmd.get("enabled", not p.get("enabled", True)))
    save_settings(API, data)
    reload_settings(API)
    engine._invalidate("models", "status")
    return {"ok": True, "name": name, "enabled": p["enabled"], "backup": stamp}

def h_config_backup(cmd):
    return {"ok": True, "backup": backup_settings(API)}

def h_config_restore(cmd):
    d = os.path.dirname(API.settings_path)
    names = sorted(f for f in os.listdir(d) if f.startswith("settings.json.pre_"))
    if not names:
        return {"ok": False, "error": "нет бэкапов настроек"}
    src = cmd.get("backup") or names[-1]
    if src not in names:
        return {"ok": False, "error": "нет бэкапа: %s" % src, "known": names[-5:]}
    data = json.load(open(os.path.join(d, src), encoding="utf-8"))
    save_settings(API, data)
    reload_settings(API)
    engine._invalidate("ollama_active", "models", "status")
    return {"ok": True, "restored_from": src}

def h_health_check(cmd):
    data = json.load(open(API.settings_path, encoding="utf-8"))
    res = []
    for name, cfg in (data.get("providers") or {}).items():
        probe = cfg.get("base", "") + ("/api/version" if cfg.get("type") == "ollama"
                                       else "/v1/models")
        t0 = time.time()
        ok = False
        try:
            engine._req(probe, timeout=3, headers=engine.provider_headers(name))
            ok = True
        except Exception:  # noqa: BLE001
            pass
        key_ok = bool(cfg.get("key")) or bool(os.environ.get(cfg.get("key_env", "")))
        if name == "strata":
            key_ok = key_ok or bool(engine.strata_key())
        res.append({"provider": name, "ok": ok,
                    "latency_ms": int((time.time() - t0) * 1000), "key_ok": key_ok})
    return {"ok": True, "health": res}

def h_hw_stats(cmd):
    return engine.hw_stats(cmd)

def h_probe_chat(cmd):
    """Микро-запрос 'ping' БЕЗ загрузки моделей (правило Волны 2): только живой бэкенд."""
    data = json.load(open(API.settings_path, encoding="utf-8"))
    provider = str(cmd.get("provider") or data.get("default_provider") or "")
    cfg = (data.get("providers") or {}).get(provider)
    if cfg is None:
        return {"ok": False, "error": "нет провайдера: %s" % provider}
    model = str(cmd.get("model") or "") or "ping"
    body = {"model": model, "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 8}
    t0 = time.time()
    try:
        resp = engine._req(cfg["base"] + "/v1/chat/completions", body, timeout=20,
                           headers=engine.provider_headers(provider))
        j = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "probe_chat: %s" % str(exc)[:150]}
    usage = j.get("usage") or {}
    secs = max(time.time() - t0, 0.001)
    tok = int(usage.get("completion_tokens") or 0)
    return {"ok": True, "provider": provider, "model": model, "toks": tok,
            "seconds": round(secs, 3), "tok_per_s": round(tok / secs, 1)}


def h_server_control(cmd):
    provider = str(cmd.get("provider") or "")
    action = str(cmd.get("action") or "")
    if action == "server_start":
        ok = engine.start_server(provider)
        return {"ok": ok, "action": "server_start", "provider": provider}
    elif action == "server_stop":
        ok = engine.stop_server(provider)
        return {"ok": ok, "action": "server_stop", "provider": provider}
    return {"ok": False, "error": "неизвестное действие: %s" % action}

def h_log_list(cmd):
    try:
        files = [{"file": f, "bytes": os.path.getsize(os.path.join(engine.LOG_DIR, f))}
                 for f in sorted(os.listdir(engine.LOG_DIR))]
    except OSError as exc:
        return {"ok": False, "error": str(exc)[:150]}
    return {"ok": True, "log_dir": engine.LOG_DIR, "files": files}

def h_log_clean(cmd):
    days = float(cmd.get("days") or 7)
    now = time.time()
    removed = []
    try:
        for f in os.listdir(engine.LOG_DIR):
            p = os.path.join(engine.LOG_DIR, f)
            if now - os.path.getmtime(p) > days * 86400:
                os.remove(p)
                removed.append(f)
    except OSError as exc:
        return {"ok": False, "error": str(exc)[:150]}
    return {"ok": True, "removed": removed}

def h_stats_get(cmd):
    return {"ok": True, "stats": engine.read_stats()}

def h_economy(cmd):
    """Экономика провайдера за период (day/week/month/year): затраты/баланс или экономия."""
    return engine.economy_view(str(cmd.get("provider") or ""), str(cmd.get("period") or "week"))

def h_model_unload(cmd):
    model = str(cmd.get("model") or "")
    if not model:
        return {"ok": False, "error": "нужна модель"}
    ok = engine.unload_model(model)
    return {"ok": ok, "action": "unload_model", "model": model}

def h_self_test(cmd):
    mode = str(cmd.get("mode") or "fast")
    if mode == "full" and cmd.get("apply") is not True:
        return {"ok": False, "dry_run": True,
                "error": "self_test full: нужен apply: true (живой тест с загрузкой VRAM)"}
    return engine.run_self_test(mode)

_SINGLETON = None


def build_api():
    global API, _SINGLETON
    if _SINGLETON is not None:
        return _SINGLETON
    api = FileApi()
    API = _SINGLETON = api
    api.register("status", h_status, read=True)
    api.register("models_list", h_models_list, read=True)
    api.register("log_tail", h_log_tail, read=True)
    api.register("log_list", h_log_list, read=True)
    api.register("log_clean", h_log_clean, read=False)
    api.register("settings_get", h_settings_get, read=True)
    api.register("health_check", h_health_check, read=True)
    api.register("hw_stats", h_hw_stats, read=True)
    api.register("probe_models", h_probe_models, read=True)
    api.register("stats_get", h_stats_get, read=True)
    api.register("economy", h_economy, read=True)
    api.register("self_test", h_self_test, read=True)
    api.register("provider_add", h_provider_add, read=False)
    api.register("provider_edit", h_provider_edit, read=False)
    api.register("provider_delete", h_provider_delete, read=False)
    api.register("provider_toggle", h_provider_toggle, read=False)
    api.register("model_switch", h_model_switch, read=False)
    api.register("route_add", h_route_add, read=False)
    api.register("route_edit", h_route_edit, read=False)
    api.register("route_delete", h_route_delete, read=False)
    api.register("settings_set", h_settings_set, read=False)
    api.register("config_backup", h_config_backup, read=False)
    api.register("config_restore", h_config_restore, read=False)
    api.register("memory_free", h_memory_free, read=False)
    api.register("probe_chat", h_probe_chat, read=False)
    api.register("model_unload", h_model_unload, read=False)
    api.register("server_control", h_server_control, read=False)
    return api

API = build_api()

if __name__ == "__main__":
    t = API.start()
    if t is False:
        print("[llm_router_api] поллер уже запущен (PID %s), второй поллер не поднимается"
              % API.lock_holder, flush=True)
        sys.exit(2)
    print("[llm_router_api] сервер файлового API: %s (%d команд)"
          % (API.in_dir, len(API.commands)), flush=True)
    try:
        t.join()
    except KeyboardInterrupt:
        API.stop()
        print("[llm_router_api] STOP", flush=True)

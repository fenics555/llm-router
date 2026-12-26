# -*- coding: utf-8 -*-
r"""llm_router_api.py — СВОЙ каркас файлового API программы llm_router (класс Г/B, окна нет).

ЗАКОН ПИСАРЯ: файлы API чистит сам каркас: in — удаляется после обработки +
_purge_stale_in(600); out — ротор keep_out=200; журнал не трогаем. Клиент не отвечает.
Турбо-poll 0.02, адаптивный рост простоя до idle_max=0.5. Write-команды — только с
"apply": true. Атомарная запись: tmp + os.replace. Кольцевого импорта нет: каркас НЕ
импортирует адаптер; адаптер импортирует каркас. Пути — относительно файла.

Служебная команда каркаса: schema. Остальные регистрирует адаптер.
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))

# Мягкий необязательный мост в home_log (D:\AI\tools\agent). Нет модуля — работаем локально.
try:
    _HL_PATH = r"D:\AI\tools\agent"
    if os.path.isdir(_HL_PATH) and _HL_PATH not in sys.path:
        sys.path.insert(0, _HL_PATH)
    import home_log as _HL  # noqa: E402
except ImportError:
    _HL = None


class FileApi:
    def __init__(self, base_dir=None, settings_path=None):
        self.base = base_dir or HERE
        self.in_dir = os.path.join(self.base, "api", "in")
        self.out_dir = os.path.join(self.base, "api", "out")
        self.settings_path = settings_path or os.path.join(self.base, "settings",
                                                          "settings.json")
        self.journal = os.path.join(self.out_dir, "_api_journal.log")
        self.poll = 0.02
        self.idle_max = 0.5
        self.keep_out = 200
        self.commands = {}
        self.lock_path = os.path.join(os.path.dirname(self.in_dir), ".poller.lock")
        self.lock_holder = None
        self._stop = False
        self._thread = None
        os.makedirs(self.in_dir, exist_ok=True)
        os.makedirs(self.out_dir, exist_ok=True)
        os.makedirs(os.path.dirname(self.settings_path), exist_ok=True)

    def register(self, cmd, handler, read=True):
        self.commands[cmd] = (handler, read)

    def schema(self):
        return {"ok": True, "program": "llm_router", "commands":
                [{"cmd": "schema", "read": True}] +
                [{"cmd": k, "read": r} for k, (h, r) in self.commands.items()]}

    def clean_api(self):
        for d in (self.in_dir, self.out_dir):
            for f in os.listdir(d):
                if f.endswith(".json"):
                    try:
                        os.remove(os.path.join(d, f))
                    except OSError:
                        pass

    def log(self, line):
        try:
            with open(self.journal, "a", encoding="utf-8") as fh:
                fh.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), line))
        except OSError as exc:
            if _HL is not None:
                _HL.emit("LLM", "ERROR", "llm_router", "journal", "journal write: %s" % exc)

    def _answer(self, fname, obj):
        tmp = os.path.join(self.out_dir, fname + ".tmp")
        try:
            with open(tmp, "w", encoding="utf-8", newline="") as fh:
                json.dump(obj, fh, ensure_ascii=False)
            os.replace(tmp, os.path.join(self.out_dir, fname))
        except OSError as exc:
            self.log("answer %s: %s" % (fname, exc))

    def _unlink(self, fname):
        try:
            os.remove(os.path.join(self.in_dir, fname))
        except OSError:
            pass

    def _purge_stale_in(self, max_age=600):
        now = time.time()
        for f in os.listdir(self.in_dir):
            p = os.path.join(self.in_dir, f)
            try:
                if now - os.path.getmtime(p) > max_age:
                    os.remove(p)
            except OSError:
                pass

    def _rotate_out(self):
        files = [f for f in os.listdir(self.out_dir) if f.endswith(".json")]
        if len(files) <= self.keep_out:
            return
        files.sort(key=lambda f: os.path.getmtime(os.path.join(self.out_dir, f)))
        for f in files[:len(files) - self.keep_out]:
            try:
                os.remove(os.path.join(self.out_dir, f))
            except OSError:
                pass

    def poll_once(self):
        processed = 0
        for fname in sorted(os.listdir(self.in_dir)):
            if not fname.endswith(".json"):
                continue
            try:
                with open(os.path.join(self.in_dir, fname), "r", encoding="utf-8") as fh:
                    cmd = json.load(fh)
            except Exception as exc:  # noqa: BLE001
                self.log("битый JSON: %s: %s" % (fname, exc))
                self._unlink(fname)
                processed += 1
                continue
            name = str(cmd.get("cmd") or "")
            if name == "schema":
                self._answer(fname, self.schema())
                self._unlink(fname)
                processed += 1
                continue
            entry = self.commands.get(name)
            if entry is None:
                self._answer(fname, {"ok": False, "error": "unknown cmd",
                                     "known": sorted(self.commands)})
                self._unlink(fname)
                processed += 1
                continue
            handler, read = entry
            if not read and cmd.get("apply") is not True:
                self._answer(fname, {"ok": False, "dry_run": True,
                                     "error": "write-команда: нужен флаг apply: true"})
                self.log("%s без apply -> отказ (защита каркаса)" % name)
                self._unlink(fname)
                processed += 1
                continue
            try:
                res = handler(cmd)
            except Exception as exc:  # noqa: BLE001
                res = {"ok": False, "error": str(exc)[:200]}
            if not isinstance(res, dict) or "ok" not in res:
                res = {"ok": True, "result": res}
            self._answer(fname, res)
            self.log("%s -> ok" % name)
            self._unlink(fname)
            processed += 1
        self._purge_stale_in(600)
        self._rotate_out()
        return processed

    def _loop(self):
        idle = self.poll
        while not self._stop:
            n = self.poll_once()
            idle = self.poll if n else min(self.idle_max, idle * 2)
            time.sleep(idle)

    def _pid_alive(self, pid):
        try:
            os.kill(int(pid), 0)
            return True
        except (OSError, ValueError):
            return False

    def _read_lock(self):
        try:
            with open(self.lock_path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:  # noqa: BLE001
            return None

    def _write_lock(self):
        rec = {"pid": os.getpid(), "started": time.strftime("%Y-%m-%d %H:%M:%S")}
        try:
            fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False))
            return rec
        except FileExistsError as exc:
            if _HL is not None:
                _HL.emit("LLM", "WARN", "llm_router", "lock", "lock held: %s" % exc)
            return None
        except OSError as exc:
            if _HL is not None:
                _HL.emit("LLM", "ERROR", "llm_router", "lock", "lock write: %s" % exc)
            return None

    def _force_lock(self):
        rec = {"pid": os.getpid(), "started": time.strftime("%Y-%m-%d %H:%M:%S")}
        try:
            with open(self.lock_path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False))
            return rec
        except OSError as exc:
            if _HL is not None:
                _HL.emit("LLM", "ERROR", "llm_router", "lock", "force lock write: %s" % exc)
            return None

    def start(self):
        import threading
        rec = self._read_lock()
        pid = int(rec.get("pid") or 0) if rec else 0
        if pid and pid != os.getpid() and self._pid_alive(pid):
            self.lock_holder = pid
            self.log("poller lock жив (PID %s) -> отказ старта поллера" % pid)
            return False
        if pid == os.getpid():
            self.lock_holder = pid
        else:
            rec = self._write_lock()
            if rec is None:
                rec = self._read_lock()
                pid = int(rec.get("pid") or 0) if rec else 0
                if pid and pid != os.getpid() and self._pid_alive(pid):
                    self.lock_holder = pid
                    return False
                rec = self._force_lock()
                if rec is None:
                    return False
            self.lock_holder = os.getpid()
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._stop = False
        t = threading.Thread(target=self._loop, daemon=True)
        t.start()
        self._thread = t
        return t

    def stop(self):
        self._stop = True
        rec = self._read_lock()
        if rec is not None and int(rec.get("pid") or 0) == os.getpid():
            try:
                os.remove(self.lock_path)
            except OSError:
                pass
        self.lock_holder = None

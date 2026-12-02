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
import time

HERE = os.path.dirname(os.path.abspath(__file__))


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
        except OSError:
            pass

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
                self.log("битый JSON: %s" % fname)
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
        while True:
            n = self.poll_once()
            idle = self.poll if n else min(self.idle_max, idle * 2)
            time.sleep(idle)

    def start(self):
        import threading
        t = threading.Thread(target=self._loop, daemon=True)
        t.start()
        return t

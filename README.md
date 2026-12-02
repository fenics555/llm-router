# llm_router — единый автономный AI-роутер дома (класс Г, программа №20)

**Обновлено:** 02.12.2026 · Полный каталог: `agent\dev\PROGRAM_REGISTRY.md`
Наследник `AGENT_SETTINGS\checks\stand_gateway.py` (логика перенесена; оригинал — в `_pre\`).

## 🔌 API: УПРАВЛЕНИЕ БЕЗ ВСПОМОГАТЕЛЬНЫХ СКРИПТОВ (V1.0, 02.12.2026)

Есть. ИИ (или внешний вызов) кладёт JSON-команду в `api\in\<имя>.json` — программа исполняет её
своим методом и кладёт ответ в `api\out\<имя>.json`. **Внешних скриптов-обёрток нет.**

- **Каркас:** `llm_router_api.py` — транспорт `in|out`, поток, реестр команд, `schema`, ротор `out`
  (keep_out=200), `_purge_stale_in(600)`, турбо-poll 0.02 (закон писаря — чистит каркас сам).
- **Адаптер:** `llm_router_api_adapter.py` — 22 команды:
  read: `status`, `models_list`, `log_list`, `log_tail` (фильтр), `settings_get`, `health_check`
  (пинг+latency+ключи), `hw_stats` (VRAM/RAM/CPU%/процессы движков с PriorityClass), `stats_get`
  (счётчики запросов, переключений памяти, ошибок);
  write (только `"apply": true`, автобэкап `settings.json.pre_<метка>`): `provider_add`,
  `provider_edit`, `provider_delete`, `provider_toggle`, `model_switch`, `route_add`, `route_edit`,
  `route_delete`, `settings_set`, `config_backup`, `config_restore`, `memory_free`, `probe_chat`
  (микро-`ping` с замером tok/s, без загрузки моделей в VRAM), `log_clean` (старше `days`).
- **Вход:** `llm_router_api.bat` (батник-сервер, окна нет).
- **Безопасность:** read свободно; write — только с флагом `"apply": true`; настройки — только
  через реестр программы, с бэкапом `settings.json.pre_<метка>` перед записью.
- **Пример:** `{"cmd": "model_switch", "provider": "strata", "apply": true}` → `{"ok": true, ...}`.

## ДВИЖОК (для ИИ и скриптов)
Запуск: `python -X utf8 llm_router.py` → слушает `127.0.0.1:11510` (порт из `settings\settings.json`).
- Ollama-совместимый вход: `/api/chat`, `/api/generate`, `/api/tags`, `/api/version`, `/api/ps`.
- OpenAI-совместимый вход: `/v1/models`, `/v1/chat/completions`.
- Управление: `/gateway/status`, `/` (корень). Стоп: файл `ROUTER_STOP` рядом с программой.

## МЕНЕДЖЕР ПАМЯТИ (Mutual Exclusion: одна тяжёлая модель на дом)
- Запрос к Strata: выгрузка активной модели Ollama (`keep_alive=0`, сверка `/api/ps`) → загрузка
  Strata через живой control-порт из `[47831, 8791]` (перебор, `engine/stop` или native unload,
  ожидание VRAM ≤ `vram_wait_mib`) → `BelowNormal` (`strata_low_prio.ps1`).
- Запрос к Ollama/llama.cpp: гашение Strata через живой control-порт, ожидание освобождения VRAM.
- Облачные провайдеры (OpenAI-совместимые, напр. DeepSeek) памяти не занимают.

## ПРОВАЙДЕРЫ (динамический реестр в `settings\settings.json`)
`ollama` (11434, автоподъём при простое), `strata` (18500, авточтение ключа из native-instance,
sync `kilo.jsonc`), `llamacpp` (`D:\AI\llamacpp\`, llama-server), `deepseek` (cloud).
Маршрутизация: префикс `provider:model` или таблица `model_routing`, дефолт — `default_provider`.

## ПЕРЕНОС
Папка копируется целиком (движок + bat + README + settings). Жёсткий путь дома — только для
лога (`D:\AI\log\llm_router\`, fallback `log\` рядом). Проверка автономности:
`python -c "import tool_contract as t; print(t.problems(r'<папка>'))"` → 0 ошибок.
`.gitignore`: `api/in/`, `api/out/`, `__pycache__/`, `_pre/`.

## НАЗНАЧЕНИЕ
Единая точка входа LLM для CreoAgent, Kilo Code, Cline и субагентов (строго 1 локальная
генерация за ход). CREOSON/Creo не требует. Отдельный GitHub-репозиторий — по решению владельца
(Волна 2).

STATUS: PASSED (проба PROBE_LR_LIVE OK 12/12, 02.12.2026)

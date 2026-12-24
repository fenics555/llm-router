# llm_router — единый автономный AI-роутер дома (класс Г, программа №20)

Единная точка входа LLM для CreoAgent, Kilo Code, Cline и субагентов: HTTP-порт
**11510** (Ollama- и OpenAI-совместимый) + файловый API `api\in|out` + менеджер памяти
«одна тяжёлая модель на дом». Наследник `stand_gateway.py` (логика перенесена, оригинал — `_pre\`).
GitHub: `github.com/fenics555/llm-router` (приватный). В контуре автосинка дома:
`GIT_SYNC_SETTINGS_ALL.bat` + `git_sync.py` + задача планировщика `router-sync`.

## 🔌 API: УПРАВЛЕНИЕ БЕЗ ВСПОМОГАТЕЛЬНЫХ СКРИПТОВ (V1.0, 02.12.2026)

Есть. ИИ (или внешний вызов) кладёт JSON-команду в `api\in\<имя>.json` — программа исполняет её
своим методом и кладёт ответ в `api\out\<имя>.json`. **Внешних скриптов-обёрток нет.**

- **Каркас:** `llm_router_api.py` — транспорт `in|out`, поток, реестр команд, `schema`, ротор `out`
  (keep_out=200), `_purge_stale_in(600)`, турбо-poll 0.02 (закон писаря — чистит каркас сам).
- **Адаптер:** `llm_router_api_adapter.py` — команды + `schema` (полный справочник ниже).
- **Один процесс:** файловый транспорт `api\in|out` поднимается фоновым потоком прямо в `main()`
  (`build_api().start()`); отдельный `llm_router_api.bat` не нужен (оставлен как опция).
- **Самодиагностика (`self_test`, 03.12.2026):** `fast` — сухой чек-лист за ~2 с без VRAM (порт `11510`,
  HTTP-ручки `/gateway/status`, `/v1/models`, `/api/tags`, `/ui/hw`, датчики CPU/GPU/VRAM/RAM, бинарники и пути
  всех провайдеров, свежий ключ Strata по `mtime`, лог-каталог, ротор `api\in|out`); `full` — живой тест
  (`apply:true`): подъём и ожидание каждого не-облачного провайдера + VRAM. HTTP-ручка: `GET /api/self_test?mode=fast`
   (или `POST /api/self_test {"mode":"full","apply":true}`). В витрине `11510` — панель «Самодиагностика» с чек-листом
   зелёных/красных. Облачные провайдеры и провайдеры с `enabled:false` красный не дают (учитываются как cloud/disabled).
- **Витрина управляет железом:** у каждого провайдера (Ollama/llama.cpp/Strata) — индикатор красный/зелёный и кнопка
  «Запустить/Остановить» (`server_control`); у каждой модели — «Загрузить/Выгрузить» (`model_switch`/`model_unload`).
- **Безопасность:** read свободно; write — только с флагом `"apply": true`; настройки — только
  через реестр программы, с бэкапом `settings.json.pre_<метка>` перед записью.

---

## СОДЕРЖАНИЕ
- [Архитектура](#архитектура)
- [Возможности](#возможности)
- [Быстрый старт](#быстрый-старт)
- [HTTP-примеры](#http-примеры)
- [Справочник 23 команд API](#справочник-23-команд-api-apininout)
- [Перенос](#перенос)

## АРХИТЕКТУРА

```
Клиенты (CreoAgent, Kilo Code, Cline, субагенты)
        │  Ollama-API (/api/chat, /api/generate, /api/tags, /api/embeddings)
        │  OpenAI-API (/v1/chat/completions, /v1/models)
        ▼
   llm_router :11510  ── файловый API api\in|out (в том же процессе роутера)
        │ маршрут: префикс "provider:model" → таблица model_routing → default_provider
        ▼
   ┌────────────┬────────────┬────────────┬────────────┐
 Ollama 11434  Strata 18500  llama.cpp    Cloud        │
 (автоподъём)  (ключ из      8081         (DeepSeek и │
              native-instance)             др.)        │
        └── Mutual Exclusion: одна тяжёлая модель в памяти ──┘
          control-порты Strata: [47831, 8791] — живой определяется перебором
```

## ВОЗМОЖНОСТИ
| Что | Как |
|---|---|
| Менеджер памяти (Mutual Exclusion, 64 ГБ RAM + 16 ГБ VRAM) | Запрос к Strata: выгрузка Ollama (`keep_alive=0`, сверка `/api/ps`) → загрузка Strata; запрос к Ollama/llama.cpp: каскад гашения Strata — штатный `POST /unload` (fallback `/v1/unload`) на модельный сервер из `native-instances\*.json` → control-хост `live_control_port()` (`engine/stop`/native unload) → при зависании адресный `kill` процессов движка strata по PID |
| Авточтение ключа Strata | из свежего `native-instances\*.json`, синхронизация `apiKey` в `kilo.jsonc` |
| Автоприоритет | `BelowNormal` через `strata_low_prio.ps1` после загрузки Strata |
| Динамический реестр провайдеров | `settings\settings.json` (Ollama, Strata, llama.cpp, облачные OpenAI-совместимые), новый провайдер = одна строка |
| Статистика | `stats.json`: запросы, переключения памяти, ошибки, по провайдерам |
| Лог | `D:\AI\tmp\log\llm_router\` (fallback `log\` рядом) |
| Авто-ротация логов | при старте и раз в 24 ч: удал `.log`/`.txt` старше 7 дней; активный лог >10 МБ → `.old` (перезапись предыдущего) |

## БЫСТРЫЙ СТАРТ
1. `copy settings.example.json settings\settings.json` (фактический `settings.json` в git не идёт).
2. `python -X utf8 llm_router.py` → слушает 11510. Стоп: файл `ROUTER_STOP` рядом.
3. Файловый API `api\in|out` поднимается сам в процессе роутера (отдельный `llm_router_api.bat` — необязателен).
4. Клиенты: `llm_url = http://127.0.0.1:11510` (CreoAgent: настройка `llm_url`, фолбэк на 11434 при недоступности роутера).

## HTTP-ПРИМЕРЫ
```bash
# OpenAI-клиент
curl http://127.0.0.1:11510/v1/chat/completions -H "Content-Type: application/json" \
  -d '{"model":"strata:qwen3.8-flash-next-iq2_xs","messages":[{"role":"user","content":"ping"}]}'
# Ollama-клиент
curl http://127.0.0.1:11510/api/chat -H "Content-Type: application/json" \
  -d '{"model":"gemma4:26b","messages":[{"role":"user","content":"ping"}],"stream":true}'
```

## СПРАВОЧНИК 23 КОМАНД API (`api\in|out`)
Формат: `{"cmd":"<имя>", ...поля}` → `{"ok":true, ...}`. Write-команды — только с `"apply":true`
(без него — честный отказ `dry_run`), с автобэкапом `settings.json.pre_<метка>`.

| # | Команда | Чтение/запись | Поля | Пример |
|---|---|---|---|---|
| 1 | `schema` | read | — | `{"cmd":"schema"}` |
| 2 | `status` | read | — | `{"cmd":"status"}` |
| 3 | `models_list` | read | — | `{"cmd":"models_list"}` |
| 4 | `log_list` | read | — | `{"cmd":"log_list"}` |
| 5 | `log_tail` | read | `lines`, `filter` | `{"cmd":"log_tail","lines":20,"filter":"stop_strata"}` |
| 6 | `settings_get` | read | — | `{"cmd":"settings_get"}` |
| 7 | `health_check` | read | — | пинг всех провайдеров + latency + ключи |
| 8 | `hw_stats` | read | — | VRAM (nvidia-smi), RAM, CPU%, процессы движков с PriorityClass |
| 9 | `stats_get` | read | — | счётчики запросов/переключений/ошибок |
| 10 | `settings_set` | write | `values` | `{"cmd":"settings_set","values":{"vram_wait_mib":1200},"apply":true}` |
| 11 | `provider_add` | write | `name`,`type`,`base`,`key`/`key_env`,`auto_start`,`cloud` | `{"cmd":"provider_add","name":"deepseek2","type":"openai","base":"https://api...","apply":true}` |
| 12 | `provider_edit` | write | `name` + поля | `{"cmd":"provider_edit","name":"strata","base":"http://127.0.0.1:18500","apply":true}` |
| 13 | `provider_delete` | write | `name` | чистит и маршруты этого провайдера |
| 14 | `provider_toggle` | write | `name`,`enabled` | `{"cmd":"provider_toggle","name":"llamacpp","enabled":false,"apply":true}` |
| 15 | `model_switch` | write | `provider`,`model`(опц.) | `{"cmd":"model_switch","provider":"strata","apply":true}` |
| 16 | `route_add` | write | `model`,`provider` | `{"cmd":"route_add","model":"gemma4:26b","provider":"ollama","apply":true}` |
| 17 | `route_edit` | write | `model`,`provider` | маршрут должен существовать |
| 18 | `route_delete` | write | `model` | — |
| 19 | `config_backup` | write | — | `{"cmd":"config_backup","apply":true}` |
| 20 | `config_restore` | write | `backup`(или самый старый) | `{"cmd":"config_restore","backup":"settings.json.pre_20261202_204521_00","apply":true}` |
| 21 | `memory_free` | write | `target` (ollama\|strata) | `{"cmd":"memory_free","target":"strata","apply":true}` |
| 22 | `probe_chat` | write | `provider`,`model` | микро-`ping` с замером tok/s, БЕЗ загрузки моделей |
| 23 | `log_clean` | write | `days` (7) | уборка старых логов |
| 24 | `self_test` | read (`full` — только с `apply:true`) | `mode` (fast\|full) | `{"cmd":"self_test","mode":"fast"}` |

## ПЕРЕНОС
Папка копируется целиком (движок + bat + README + пример настроек). Жёсткий путь дома — только для
лога (`D:\AI\tmp\log\llm_router\`, fallback `log\` рядом). Проверка автономности:
`python -c "import tool_contract as t; print(t.problems(r'<папка>'))"` → 0 ошибок.
Секреты: `settings\settings.json` и `stats.json` в git не идут (`.gitignore`), носится
`settings.example.json` без ключей.

## СТАТУС
STATUS: PASSED (пробы PROBE_LR_LIVE 12/12, PROBE_LR_LIVE2 15/15, 02.12.2026; `py_compile` OK;
`tool_contract` — 0 ошибок; контур автосинка: задача `router-sync`)


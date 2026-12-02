@echo off
rem llm_router_api.bat — вход файлового API программы llm_router (батник-сервер, класс B/G).
rem Клиент кладёт JSON-команду в api\in\<имя>.json, ответ — в api\out\<имя>.json.
cd /d "%~dp0"
python -X utf8 llm_router_api_adapter.py

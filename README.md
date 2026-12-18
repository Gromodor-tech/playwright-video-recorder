# Playwright Video Recorder & Link Service

Репозиторий для автоматизации браузера, записи видео и сервиса раздачи/трекинга просмотров (задачи 5 и 6).

## Архитектура и стек
- **Контейнеры (`docker-compose.yml`):**
  - `db` — PostgreSQL 16
  - `web` — Apache + `mod_wsgi` + Flask (`web_service.py`)
  - `worker` — фоновый воркер (`worker.py`)
- **Схема БД:** `schema.sql`
- **Зависимости:** `requirements.txt`, `requirements-dev.txt`

## Конфигурация и безопасность
1. Скопируйте шаблон окружения в локальный `.env` (например, из `.env.example` или `_.env.example`).
2. Заполните параметры подключения к БД и переменные ссылок:
   - `VIDEO_LINK_SECRET` — секрет для подписи/валидации ссылок
   - `VIDEO_BASE_URL` — базовый URL сервиса (по умолчанию `http://localhost:8000`)
3. Корпоративный `DEEPSEEK_API_KEY` хранится только локально в `.env` (ротация/перевыпуск на стороне компании).
4. Файл `.env`, кэш браузера (`.chrome-profile/`), отладочные папки и локальные артефакты исключены через `.gitignore`.

## Task 5 — запись видео ввода адреса (QWFV)
- Основной скрипт: `capture_address_video.py`, клиент загрузки: `video_client.py`.
- Юнит-тесты: `tests/test_address_entry.py`.
- Подробная инструкция по расширению и запуску: [README_address_video.md](README_address_video.md).
- Локальные `.webm` и промежуточные выгрузки в коммиты не включаются.

## Task 6 — раздача видеоссылок и трекинг прогресса
### Запуск
```bash
docker compose up -d --build
docker compose ps
```

### Эндпоинты
- `GET /watch?id=<token>` — валидация токена (`400` без `id`, `404` при невалидном токене), отображение плеера и ссылки на демо-магазин.
- `POST /watch_progress` — идемпотентный учёт просмотра с порогом `5s` и сохранением максимума через `GREATEST`.

### Генерация ссылок
Скрипт `make_video_links.py` идемпотентен: без `--force` не перезаписывает уже выданные токены.

```bash
python make_video_links.py --base-url http://localhost:8000
```

### Быстрая проверка
- Проверить статусы контейнеров: `docker compose ps`
- Проверить ответы `/watch` (без `id` -> `400`, битый токен -> `404`)
- Повторно запустить `make_video_links.py --base-url http://localhost:8000` и убедиться в отсутствии лишних обновлений
# Video Recorder & Link Service

Стек поднимается через Docker Compose (db, web на Apache + mod_wsgi + Flask, worker).

## Конфигурация
- Скопируйте .env.example (или _.env.example) в .env и заполните переменные окружения.
- Корпоративный DEEPSEEK_API_KEY хранится только локально в .env.

## Task 5 (запись видео с QWFV)
- Подробная инструкция: [README_address_video.md](README_address_video.md).

## Task 6 (раздача ссылок и трекинг)
- Эндпоинты /watch и /watch_progress, генерация ссылок через make_video_links.py.

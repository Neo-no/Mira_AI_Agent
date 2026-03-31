# Мира

![Мира](assets/images/mira.jpg)

«Мира» — русскоязычный ИИ-ассистент с двумя интерфейсами: консольным и Telegram. Проект устроен как агент-оркестратор: модель отвечает в строгом JSON-формате, а все внешние действия выполняются через Python-инструменты.

## Функции

- Календарь Google:
  - просмотр событий за период;
  - создание событий;
  - удаление событий;
  - поиск свободного окна;
  - проверка занятости интервала.
- Gmail:
  - просмотр входящих и непрочитанных писем;
  - чтение письма;
  - ответ на письмо;
  - отправка нового письма;
  - пометка письма как прочитанного.
- Новости:
  - топ-новости;
  - новости по запросу.
- Веб-поиск:
  - поиск ссылок и кратких сниппетов через Tavily.
- Карты:
  - геокодирование адреса;
  - генерация ссылок на Google Maps, Яндекс Карты и OpenStreetMap.
- Погода:
  - текущая погода;
  - прогноз на несколько дней.
- Валюты:
  - конвертация валют по актуальному курсу.
- Время:
  - текущее время по часовым поясам IANA.
- Telegram-интерфейс:
  - текстовый чат;
  - голосовые ответы;
  - распознавание голосовых сообщений.

## Примеры запросов

- «Что у меня завтра в календаре?»
- «Создай встречу завтра в 15:00, тема: созвон по проекту»
- «Найди свободное окно на 60 минут на этой неделе»
- «Покажи 5 непрочитанных писем»
- «Ответь последнему письму: спасибо, подтверждаю»
- «Какая погода в Казани на завтра?»
- «Сконвертируй 100 USD в EUR»
- «Покажи новости про искусственный интеллект»
- «Построй ссылку на карту для Тверской 7»

## Структура проекта

```text
project/
├─ assets/                # изображения и статические медиа
├─ config/                # публичные шаблоны конфигурации
├─ data/                  # история диалогов и runtime-данные
├─ docs/                  # заметки по архитектуре и материалы для презентации
├─ scripts/               # точки входа для запуска
├─ src/mira/              # основной код приложения
│  ├─ agent.py            # ядро ConsoleAgent
│  ├─ audio.py            # TTS/STT
│  ├─ telegram_bot.py     # Telegram-обвязка
│  └─ tools/              # интеграции и инструменты
└─ .local/                # локальные секреты, токены и крупные runtime-файлы
```

## Как это работает

Основная логика находится в [src/mira/agent.py](src/mira/agent.py). Поток такой:

1. пользователь пишет сообщение в консоль или Telegram;
2. агент формирует контекст и отправляет запрос в LLM;
3. модель обязана вернуть либо `tool_call`, либо `final`;
4. если нужен инструмент, агент вызывает Python-адаптер и передаёт результат обратно модели;
5. модель формирует финальный ответ пользователю.

Это уменьшает число «галлюцинаций» в операционных сценариях: календарь, почта, погода, поиск и карты не выдумываются моделью, а берутся из реальных сервисов.

## Установка

Установить зависимости:

```bash
pip install -e .
```

Создать локальный файл конфигурации:

```bash
cp config/credentials.example.json .local/credentials.json
```

Для PowerShell:

```powershell
Copy-Item config\credentials.example.json .local\credentials.json
```

После этого заполнить `.local/credentials.json` своими ключами.

## Google OAuth

Файл клиента Google нужно положить сюда:

```text
.local/google/google_client_secret.json
```

OAuth-токены для Calendar и Gmail будут созданы автоматически в этой же папке при первом успешном входе.

## Запуск

Консольная версия:

```bash
python scripts/run_console.py
```

Telegram-бот:

```bash
python scripts/run_telegram.py
```

## Конфигурация

Публичный шаблон лежит в [config/credentials.example.json](config/credentials.example.json).

Основные параметры:

- `api_key` — ключ провайдера LLM;
- `api_base` — OpenAI-совместимый endpoint;
- `llm_model` — имя модели;
- `weather_api_key` — ключ OpenWeatherMap;
- `currency_api_key` — ключ сервиса валют;
- `tavily_api_key` — ключ Tavily;
- `google_calendar_id` — календарь по умолчанию;
- `telegram_bot_token` — токен Telegram-бота.

## Какие ключи и файлы нужны

Файл конфигурации:

```text
.local/credentials.json
```

Обязательные поля:

- `api_key` — ключ провайдера LLM;
- `api_base` — OpenAI-совместимый URL провайдера;
- `llm_model` — имя модели;
- `telegram_bot_token` — токен Telegram-бота, если нужен Telegram-режим.

Нужны для отдельных функций:

- `weather_api_key` — для погоды через OpenWeatherMap;
- `currency_api_key` — для курсов валют;
- `tavily_api_key` — для веб-поиска.

Нужны для Google-интеграций:

- файл `.local/google/google_client_secret.json` — OAuth client из Google Cloud;
- автоматически создаваемые токены:
  - `.local/google/token.json` — Google Calendar;
  - `.local/google/token_gmail.json` — Gmail readonly;
  - `.local/google/token_gmail_modify.json` — Gmail modify;
  - `.local/google/token_gmail_send.json` — Gmail send.

## Что без чего работает

- Без `telegram_bot_token` будет работать консольная версия.
- Без `weather_api_key` не будет работать погода.
- Без `currency_api_key` не будет работать конвертация валют.
- Без `tavily_api_key` не будет работать веб-поиск.
- Без Google OAuth файлов не будут работать Calendar и Gmail.
- Если нет `.local/models/silero_model.pt`, модель TTS попытается скачаться автоматически при первом использовании.

## Основные технологии

- Python 3.10+
- OpenAI Python SDK
- Smolagents
- Google Calendar API / Gmail API
- pyTelegramBotAPI
- Tavily API
- OpenWeatherMap
- timeapi.io
- Silero TTS

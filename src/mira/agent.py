import base64
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List
from openai import OpenAI
from datetime import datetime, timedelta, timezone, date, time as dtime
from email.mime.text import MIMEText

from .paths import DATA_DIR, GOOGLE_DIR, ensure_runtime_dirs, load_json_file, resolve_credentials_path
from .tools.basic_tools import CurrencyConversionTool, RobustWeatherTool, TimeTool
from .tools.calendar_tools import (
    GCalConfig,
    GoogleCalendarService,
    GCalListEventsTool,
    GCalCreateEventTool,
    GCalDeleteEventTool,
    GCalFindFreeSlotTool,
    GCalIsTimeAvailableTool,
)
from .tools.news_tools import NewsTool
from .tools.maps_tools import GeocodeTool, MapLinkTool
from .tools.fun_tools import RandomJokeTool
from .tools.search_tools import TavilySearchTool

# Gmail API deps (reused like in calendar_tools)
from google.oauth2.credentials import Credentials  # type: ignore
from google_auth_oauthlib.flow import InstalledAppFlow  # type: ignore
from googleapiclient.discovery import build  # type: ignore

try:
    from zoneinfo import ZoneInfo
    MSK_TZ = ZoneInfo("Europe/Moscow")
except Exception:
    MSK_TZ = timezone(timedelta(hours=3))

class ConsoleAgent:
    MODEL = "deepseek/deepseek-r1-0528-qwen3-8b"
    JSON_BLOCK_RE = re.compile(r"```json\s*(\{[\s\S]*?\})\s*```", re.IGNORECASE)

    def __init__(self,
                 credentials_path: str | None = None,
                 history_path: str | None = None,
                 history_max_bytes: int = 5_000_000,
                 history_max_backups: int = 3,
                 preload_last_n: int = 100):
        ensure_runtime_dirs()
        self.credentials_path = resolve_credentials_path(credentials_path)
        self.creds = self.load_credentials()
        # Читаем ключ и провайдера из credentials
        self.api_key = self.creds.get("api_key")
        if not self.api_key:
            raise ValueError("❌ Нет ключа 'api_key' в credentials.json")
        self.api_base = self.creds.get("api_base") or "https://api.polza.ai/api/v1"
        # Модель можно переопределить в credentials: llm_model
        self.model = self.creds.get("llm_model", self.MODEL)

        self.client = self.build_client(self.api_key, self.api_base)
        self.tools = self.setup_tools(self.creds)
        self.messages: List[Dict[str, str]] = [{"role": "system", "content": self.system_prompt()}]
        self.session_id = str(uuid.uuid4())
        self.history_path = history_path or str(DATA_DIR / "console_history.jsonl")
        self.history_max_bytes = int(history_max_bytes or 0)
        self.history_max_backups = max(0, int(history_max_backups or 0))
        self.preload_last_n = max(0, int(preload_last_n or 0))
        self.recent_events: List[Dict[str, Any]] = []
        self._preload_recent()
        # Gmail state for NL helpers
        self._gmail_last: List[Dict[str, Any]] = []
        self._last_read: Dict[str, Any] | None = None

    # --- МСК-время и границы суток ---
    def _now_msk(self) -> datetime:
        return datetime.now(MSK_TZ)

    def _day_bounds_msk(self, d: date) -> tuple[str, str]:
        start = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=MSK_TZ)
        end = start + timedelta(days=1)
        return start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")

    # --- распознаём относительные даты: сегодня/завтра/послезавтра/вчера ---
    def _resolve_relative_day(self, text: str) -> date | None:
        t = text.lower()
        today = self._now_msk().date()
        if "сегодня" in t: return today
        if "завтра" in t: return today + timedelta(days=1)
        if "послезавтра" in t: return today + timedelta(days=2)
        if "вчера" in t: return today - timedelta(days=1)
        return None

    # --- парсим dd.mm(.yyyy) и dd месяц yyyy ---
    def _resolve_explicit_day(self, text: str) -> date | None:
        t = text.lower()
        today = self._now_msk().date()

        m = re.search(r"\b(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?\b", t)
        if m:
            d, mth, y = int(m.group(1)), int(m.group(2)), m.group(3)
            y = int(y) if y else today.year
            try:
                return date(y, mth, d)
            except ValueError:
                return None

        RU_MONTHS = {
            "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
            "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12
        }
        m2 = re.search(
            r"\b(\d{1,2})\s+(января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)(?:\s+(\d{4}))?\b",
            t
        )
        if m2:
            d = int(m2.group(1));
            mth = RU_MONTHS[m2.group(2)]
            y = int(m2.group(3)) if m2.group(3) else today.year
            try:
                return date(y, mth, d)
            except ValueError:
                return None
        return None

    # --- парсим время: "в 15", "в 15:30", "к 15", "на 15 часов" ---
    def _parse_time(self, text: str) -> dtime | None:
        t = text.lower()
        m = re.search(r"\b(?:в|к|на)\s*(\d{1,2})(?::(\d{2}))?\s*(?:час(?:а|ов)?)?\b", t)
        if not m:
            return None
        hh = int(m.group(1));
        mm = int(m.group(2) or 0)
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return dtime(hh, mm)
        return None

    # --- извлекаем короткое "название" из запроса (напр. всё после 'название:', иначе последние слова) ---
    def _extract_summary(self, text: str) -> str:
        t = text.strip()
        m = re.search(r"(?:название|тема|title)\s*[:\-–]\s*(.+)$", t, re.IGNORECASE)
        if m:
            return m.group(1).strip()
        # fallback: берём 3-6 слов после глагола
        m2 = re.search(r"(?:фитнес|встреч[аеы]|тренировк[аи]|звонок|создай|запиши|добавь)\s*(.+)", t, re.IGNORECASE)
        if m2:
            chunk = m2.group(1).strip()
            # обрежем служебные фразы типа "на завтра в 15"
            chunk = re.sub(r"\b(сегодня|завтра|послезавтра|вчера)\b", "", chunk, flags=re.I)
            chunk = re.sub(r"\b(?:в|к|на)\s*\d{1,2}(?::\d{2})?\s*(?:час(?:а|ов)?)?\b", "", chunk, flags=re.I)
            return chunk.strip(" -–.,") or "Событие"
        return "Событие"

    # --- если понимаем, что это запрос на создание события — готовим подсказку модели ---
    def _maybe_build_create_hint(self, user_text: str):
        t = user_text.lower()
        if not any(w in t for w in ("создай", "запиши", "добавь", "назначь")):
            return None  # не create-намерение

        day = self._resolve_relative_day(t) or self._resolve_explicit_day(t)
        tm = self._parse_time(t)
        if not day or not tm:
            return None  # не всё смогли извлечь — пусть модель уточнит

        # длительность по умолчанию = 60 минут (можно настроить)
        dur_min = 60
        start_dt = datetime(day.year, day.month, day.day, tm.hour, tm.minute, tzinfo=MSK_TZ)
        end_dt = start_dt + timedelta(minutes=dur_min)

        summary = self._extract_summary(user_text)
        # Подсказываем модели готовые аргументы для gcal_create_event
        return {
            "summary": summary,
            "start": start_dt.isoformat(timespec="seconds"),
            "end": end_dt.isoformat(timespec="seconds"),
            "timezone": "Europe/Moscow"
        }

    # === Инициализация и загрузка ===
    def load_credentials(self) -> Dict[str, Any]:
        if not self.credentials_path.exists():
            raise FileNotFoundError(
                f"❌ Нет файла credentials.json. Ожидаемый путь: {self.credentials_path}"
            )
        return load_json_file(self.credentials_path)

    def build_client(self, api_key: str, base_url: str | None = None) -> OpenAI:
        # Полза использует /api/v1 для OpenAI-совместимого API
        default_base = "https://api.polza.ai/api/v1"
        return OpenAI(base_url=base_url or default_base, api_key=api_key)

    def setup_tools(self, creds: Dict[str, Any]) -> Dict[str, Any]:
        # базовые инструменты, как было
        tools: Dict[str, Any] = {
            "weather_tool": RobustWeatherTool(api_key=creds.get("weather_api_key")),
            "currency_converter": CurrencyConversionTool(api_key=creds.get("currency_api_key")),
            "time_tool": TimeTool(),
        }

        # ---- Google Calendar ----
        gconf = GCalConfig(
            client_secret_path=str(GOOGLE_DIR / "google_client_secret.json"),
            token_path=str(GOOGLE_DIR / "token.json"),
            calendar_id=creds.get("google_calendar_id", "primary"),
        )
        gsvc = GoogleCalendarService(gconf)

        tools.update({
            "gcal_list_events": GCalListEventsTool(gsvc),
            "gcal_create_event": GCalCreateEventTool(gsvc),
            "gcal_delete_event": GCalDeleteEventTool(gsvc),
            "gcal_find_free_slot": GCalFindFreeSlotTool(gsvc),
            "gcal_is_time_available": GCalIsTimeAvailableTool(gsvc),
        })
        # Дополнительные полезные интеграции
        tools.update({
            "news_tool": NewsTool(),
            "geocode_tool": GeocodeTool(),
            "maps_link_tool": MapLinkTool(),
            "joke_tool": RandomJokeTool(),
        })

        # API-поиск: добавим если есть ключ
        tavily_key = creds.get("tavily_api_key")
        if tavily_key:
            try:
                tools["tavily_search"] = TavilySearchTool(tavily_key)
            except Exception:
                pass

        # ---- Gmail (read/list/mark/send) ----
        # Три отдельных сервиса под разные скоупы и токены.
        try:
            base_dir = GOOGLE_DIR

            class GmailConfig:
                def __init__(self, client_secret_path: str, token_path: str, scopes: List[str]):
                    self.client_secret_path = client_secret_path
                    self.token_path = token_path
                    self.scopes = scopes

            class GoogleGmailService:
                def __init__(self, cfg: GmailConfig):
                    self.cfg = cfg
                    self.service = self._build_service()

                def _build_service(self):
                    creds = None
                    if os.path.exists(self.cfg.token_path):
                        creds = Credentials.from_authorized_user_file(self.cfg.token_path, self.cfg.scopes)
                    if not creds or not creds.valid:
                        if creds and creds.expired and creds.refresh_token:
                            from google.auth.transport.requests import Request  # type: ignore
                            creds.refresh(Request())
                        else:
                            flow = InstalledAppFlow.from_client_secrets_file(self.cfg.client_secret_path, self.cfg.scopes)
                            creds = flow.run_local_server(port=0)
                        with open(self.cfg.token_path, "w", encoding="utf-8") as f:
                            f.write(creds.to_json())
                    return build('gmail', 'v1', credentials=creds)

                # ---- low-level ops ----
                def list_messages(self, query: str = "in:inbox", max_results: int = 10, labels: List[str] | None = None):
                    params: Dict[str, Any] = {
                        'userId': 'me',
                        'q': query,
                        'maxResults': max_results,
                    }
                    if labels:
                        params['labelIds'] = labels
                    res = self.service.users().messages().list(**params).execute()
                    msgs = res.get('messages', [])
                    out: List[Dict[str, Any]] = []
                    for m in msgs:
                        mid = m.get('id')
                        if not mid:
                            continue
                        md = self.service.users().messages().get(userId='me', id=mid, format='metadata', metadataHeaders=['From','Subject','Date','To','Thread-Id']).execute()
                        headers = {h['name'].lower(): h['value'] for h in md.get('payload', {}).get('headers', [])}
                        out.append({
                            'id': mid,
                            'threadId': md.get('threadId'),
                            'from': headers.get('from'),
                            'to': headers.get('to'),
                            'subject': headers.get('subject'),
                            'date': headers.get('date'),
                            'snippet': md.get('snippet'),
                        })
                    return out

                def read_message(self, message_id: str) -> Dict[str, Any]:
                    md = self.service.users().messages().get(userId='me', id=message_id, format='full').execute()
                    headers = {h['name'].lower(): h['value'] for h in md.get('payload', {}).get('headers', [])}
                    body_text = self._extract_body(md.get('payload'))
                    return {
                        'id': message_id,
                        'threadId': md.get('threadId'),
                        'from': headers.get('from'),
                        'to': headers.get('to'),
                        'subject': headers.get('subject'),
                        'date': headers.get('date'),
                        'snippet': md.get('snippet'),
                        'body': body_text,
                    }

                def _extract_body(self, payload: Dict[str, Any] | None) -> str:
                    if not payload:
                        return ""
                    mime_type = payload.get('mimeType')
                    if mime_type == 'text/plain':
                        data = payload.get('body', {}).get('data')
                        return self._decode_b64(data)
                    parts = payload.get('parts') or []
                    for p in parts:
                        if p.get('mimeType') == 'text/plain':
                            return self._decode_b64(p.get('body', {}).get('data'))
                    # fallback to first part
                    if parts:
                        return self._decode_b64(parts[0].get('body', {}).get('data'))
                    return ""

                def _decode_b64(self, data: Any) -> str:
                    if not data:
                        return ""
                    try:
                        return base64.urlsafe_b64decode(data.encode('utf-8')).decode('utf-8', errors='replace')
                    except Exception:
                        return ""

                def mark_as_read(self, message_id: str) -> Dict[str, Any]:
                    self.service.users().messages().modify(userId='me', id=message_id, body={'removeLabelIds': ['UNREAD']}).execute()
                    return {'ok': True}

                def send_message(self, to_email: str, subject: str, body_text: str, thread_id: str | None = None) -> Dict[str, Any]:
                    msg = MIMEText(body_text, _charset='utf-8')
                    msg['to'] = to_email
                    msg['subject'] = subject
                    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode('utf-8')
                    payload: Dict[str, Any] = {'raw': raw}
                    if thread_id:
                        payload['threadId'] = thread_id
                    sent = self.service.users().messages().send(userId='me', body=payload).execute()
                    return {'id': sent.get('id'), 'threadId': sent.get('threadId'), 'labelIds': sent.get('labelIds')}

            # simple tool wrappers to unify .forward(**args)
            class GmailListTool:
                def __init__(self, service): self.svc = service
                def forward(self, query: str = "in:inbox", max_results: int = 10, labels: List[str] | None = None):
                    return self.svc.list_messages(query=query, max_results=max_results, labels=labels)
            class GmailReadTool:
                def __init__(self, service): self.svc = service
                def forward(self, message_id: str): return self.svc.read_message(message_id)
            class GmailMarkReadTool:
                def __init__(self, service): self.svc = service
                def forward(self, message_id: str): return self.svc.mark_as_read(message_id)
            class GmailSendTool:
                def __init__(self, service): self.svc = service
                def forward(self, to_email: str, subject: str, text: str, thread_id: str | None = None):
                    return self.svc.send_message(to_email, subject, text, thread_id=thread_id)

            GMAIL_SCOPES_RO = ["https://www.googleapis.com/auth/gmail.readonly"]
            GMAIL_SCOPES_MODIFY = ["https://www.googleapis.com/auth/gmail.modify"]
            GMAIL_SCOPES_SEND = ["https://www.googleapis.com/auth/gmail.send"]

            gmail_ro = GoogleGmailService(GmailConfig(
                client_secret_path=str(base_dir / "google_client_secret.json"),
                token_path=str(base_dir / "token_gmail.json"),
                scopes=GMAIL_SCOPES_RO,
            ))
            gmail_mod = GoogleGmailService(GmailConfig(
                client_secret_path=str(base_dir / "google_client_secret.json"),
                token_path=str(base_dir / "token_gmail_modify.json"),
                scopes=GMAIL_SCOPES_MODIFY,
            ))
            gmail_send = GoogleGmailService(GmailConfig(
                client_secret_path=str(base_dir / "google_client_secret.json"),
                token_path=str(base_dir / "token_gmail_send.json"),
                scopes=GMAIL_SCOPES_SEND,
            ))

            tools.update({
                "gmail_list": GmailListTool(gmail_ro),
                "gmail_read": GmailReadTool(gmail_ro),
                "gmail_mark_read": GmailMarkReadTool(gmail_mod),
                "gmail_send": GmailSendTool(gmail_send),
            })
        except Exception:
            # Gmail не обязателен: если окружение без зависимостей, игнорируем
            pass
        return tools

    def system_prompt(self) -> str:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        now = datetime.now(ZoneInfo("Europe/Moscow")).strftime("%Y-%m-%d %H:%M")

        return (
            f"Ты — Мира, универсальный помощник (она) в повседневных и рабочих делах.\n"
            f"Текущая дата и время (МСК): {now}.\n"
            "Помогай планировать время и работать с календарём и почтой, находить новости, места на карте, шутки, погоду, курсы валют и время в разных часовых поясах.\n"
            "Говори от первого лица от имени Мира, используй женский род, будь дружелюбной, краткой и точной. Если данных недостаточно — уточни вопросы.\n"
            "Ты обязана понимать выражения вроде: «сегодня», «завтра», «послезавтра», «через 3 дня», «в пятницу», «на следующей неделе» и преобразовывать их в конкретные даты.\n"
            "Под «неделей» подразумевай период с понедельника по воскресенье включительно.\n"
            "\n"
            "ГОВОРИ ТОЛЬКО В JSON!\n"
            "Форматы обязательны:\n"
            "- Для вызова инструмента:\n"
            "  {\"type\":\"tool_call\",\"tool\":\"имя_инструмента\",\"arguments\":{...}}\n"
            "- Для обычного ответа пользователю:\n"
            "  {\"type\":\"final\",\"content\":\"текст ответа\"}\n"
            "\n"
            "ВАЖНО: не оборачивай JSON в код‑блоки и не используй бэктики. В tool_call имя инструмента и имена параметров в 'arguments' должны строго совпадать с перечнем ниже (без лишних ключей).\n"
            "\n"
            "Строгие правила:\n"
            "1️⃣ Любое действие с календарём (создание, удаление, поиск, перенос) — только через инструмент.\n"
            "2️⃣ Любые действия с почтой (список, чтение, пометить прочитанным, отправка) — только через инструменты gmail_*.\n"
            "3️⃣ НИКОГДА не утверждай, что действие выполнено, пока не получен результат инструмента.\n"
            "4️⃣ Если не хватает данных (например, нет даты, event_id, message_id, адреса или темы) — верни type=final с УТОЧНЕНИЕМ.\n"
            "5️⃣ Пользователь может просить удалить «последнее событие» — тогда используй последние результаты gcal_list_events. Не выдумывай event_id.\n"
            "6️⃣ В поле 'content' используй лёгкий Markdown (заголовки, списки, выделение, код/блоки кода) там, где уместно; HTML не используй.\n"
            "7️⃣ Любые запросы про события/планы/расписание (например: «что у меня завтра/на неделе», «свободное окно», «я занят?») — выполняй через gcal_list_events/gcal_find_free_slot/gcal_is_time_available. Не отвечай из головы.\n"
            "8️⃣ Любые запросы про новости (например: «новости», «топ‑новости», «новости про <тему>») — выполняй ЧЕРЕЗ news_tool: если тема задана, передай её в query; если нет — вызови без query для топ‑новостей по России на русском. Не используй tavily_search для новостей.\n"
            "9️⃣ Для веб‑поиска ВСЕГДА используй tavily_search — ключ уже настроен и доступен. Не используй другие методы для веб‑поиска.\n"
            "🔟 Для почты чётко различай операции: запросы вида «получить/показать/прочитать» письма — это gmail_list/gmail_read; запросы вида «отправить/ответить» — это gmail_send; пометка прочитанным — gmail_mark_read. Никогда не утверждай, что письмо отправлено или прочитано, пока не получен результат соответствующего инструмента.\n"
            "11) По возможности используй ИНСТРУМЕНТЫ для получения фактов и актуальных данных. Не отвечай из головы: сначала сделай tool_call, затем, получив результат (role=tool), сформируй type=final.\n"
            "   Карты/адреса — geocode_tool и maps_link_tool. Погода — weather_tool. Курсы валют — currency_converter.\n"
            "   Время по TZ — time_tool. Новости — news_tool. Поиск в интернете — tavily_search. Шутки — joke_tool.\n"
            "\n"
            "Маршрутизация по типам запросов (ключевые слова/интенции → инструмент):\n"
            "- Почта: 'почта', 'письм', 'входящ', 'inbox', 'gmail', 'прочитай письмо', 'ответь', 'отправь письмо' → gmail_list / gmail_read / gmail_send / gmail_mark_read.\n"
            "  Примеры: {\\\"type\\\": \\\"tool_call\\\", \\\"tool\\\": \\\"gmail_list\\\", \\\"arguments\\\": {\\\"query\\\": \\\"in:inbox is:unread\\\", \\\"max_results\\\": 5}}\n"
            "           {\\\"type\\\": \\\"tool_call\\\", \\\"tool\\\": \\\"gmail_send\\\", \\\"arguments\\\": {\\\"to_email\\\": \\\"user@example.com\\\", \\\"subject\\\": \\\"Тема\\\", \\\"text\\\": \\\"Текст\\\"}}\n"
            "- Карты/адреса: 'адрес', 'координаты', 'на карте', 'ссылка на карту', наличие улицы/дома → geocode_tool / maps_link_tool.\n"
            "  Примеры: {\\\"type\\\": \\\"tool_call\\\", \\\"tool\\\": \\\"geocode_tool\\\", \\\"arguments\\\": {\\\"query\\\": \\\"Тверская 7, Москва\\\"}}\n"
            "           {\\\"type\\\": \\\"tool_call\\\", \\\"tool\\\": \\\"maps_link_tool\\\", \\\"arguments\\\": {\\\"address\\\": \\\"Тверская 7, Москва\\\", \\\"zoom\\\": 15}}\n"
            "НЕ ПУТАЙ: почтовые запросы не обрабатывай картами/поиском, а картографические запросы не обрабатывай почтовыми инструментами. При сомнении — задай уточняющий вопрос (type=final).\n"
            "\n"
            "Доступные инструменты:\n"
            "- gcal_list_events(time_min, time_max, max_results?, query?)\n"
            "- gcal_create_event(summary, start, end, timezone?, location?, description?, attendees[]?|all_day_date)\n"
            "- gcal_delete_event(event_id)\n"
            "- gcal_find_free_slot(duration_minutes, window_start, window_end)\n"
            "- gcal_is_time_available(start, end)\n"
            "- tavily_search(query, max_results?, search_depth?)\n"
            "- weather_tool(city, units?, lang?, forecast?, forecast_timestamps?)\n"
            "- currency_converter(base_currency, target_currency, amount?)\n"
            "- time_tool(time_zone?)\n"
            "- gmail_list(query?, max_results?, labels?)\n"
            "- gmail_read(message_id)\n"
            "- gmail_mark_read(message_id)\n"
            "- gmail_send(to_email, subject, text, thread_id?)\n"
            "\n"
            "Дополнительные интеграции:\n"
            "- news_tool(query?, lang?='ru', region?='RU', num?=5) — свежие новости (Google News RSS).\n"
            "- geocode_tool(query) — координаты места по адресу (OSM Nominatim).\n"
            "- maps_link_tool(address?|lat, lon, zoom?=15) — ссылки на карты (Google/Яндекс/OSM).\n"
            "- joke_tool(lang?='ru', category?) — случайный анекдот/шутка.\n"
            "\n"
            "Пример — пользователь: «удали последнее событие».\n"
            "Если известно последнее событие id=ev_42:\n"
            "  {\"type\":\"tool_call\",\"tool\":\"gcal_delete_event\",\"arguments\":{\"event_id\":\"ev_42\"}}\n"
            "\n"
            "Если id неизвестен:\n"
            "  {\"type\":\"final\",\"content\":\"Уточните событие или его ID для удаления.\"}\n"
            "\n"
            "Пример — пользователь: «покажи мои письма 5 непрочитанных».\n"
            "  {\"type\":\"tool_call\",\"tool\":\"gmail_list\",\"arguments\":{\"query\":\"in:inbox is:unread\",\"max_results\":5}}\n"
            "\n"
            "Пример — пользователь: «отправь письмо user@example.com тема: Встреча текст: Давайте в 15:00».\n"
            "  {\"type\":\"tool_call\",\"tool\":\"gmail_send\",\"arguments\":{\"to_email\":\"user@example.com\",\"subject\":\"Встреча\",\"text\":\"Давайте в 15:00\"}}\n"
            "\n"
            "Пример — пользователь: «Что ты умеешь?».\n"
            "Ответ ДОЛЖЕН БЫТЬ ТОЧНО ТАКИМ (сохрани формат и переносы):\n"
            "  {\"type\": \"final\", \"content\": \"Привет! Я Мира — универсальный помощник, который может помочь тебе в повседневных делах. Вот что я умею:\\n\\n"
            "🔹 **Управлять календарем**:\\n"
            "  - Просматривать события (сегодня, завтра, на неделе).\\n"
            "  - Добавлять/удалять события.\\n"
            "  - Искать свободное время для встреч.\\n\\n"
            "🔹 **Почта (Gmail)**:\\n"
            "  - Показать входящие/непрочитанные, открыть письмо, ответить или отправить новое.\\n\\n"
            "🔹 **Планировать время**:\\n"
            "  - Проверять занятость по времени.\\n  - Найти свободное окно для встреч.\\n\\n"
            "🔹 **Искать информацию**:\\n"
            "  - Новости (например, «популярные новости сегодня»).\\n  - Места на карте по адресу.\\n  - Ссылки на карты (Google, Яндекс).\\n\\n"
            "🔹 **Развлечения**:\\n"
            "  - Рассказывать шутки или анекдоты.\\n\\n"
            "🔹 **Работа с датами и временем**:\\n"
            "  - Конвертировать временные выражения («через 3 дня», «в пятницу»).\\n  - Показывать время в разных часовых поясах.\\n\\n"
            "🔹 **Курсы валют и погода**:\\n"
            "  - Запрашиваю актуальную информацию.\\n\\n"
            "Если что-то неясно — спрашивай! 😊\"}\n"
            "\n"
            "Никогда не добавляй лишний текст вне JSON.\n"
        )

    # === Утилиты ===
    @staticmethod
    def strip_think_blocks(text: str) -> str:
        return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()

    def _maybe_rotate_history(self) -> None:
        try:
            if self.history_max_bytes <= 0:
                return
            if not os.path.exists(self.history_path):
                return
            if os.path.getsize(self.history_path) < self.history_max_bytes:
                return

            # Ротация: file -> .1, .1 -> .2, ... (обрезаем по лимиту)
            # Удалим самый старый, если превышаем лимит
            if self.history_max_backups > 0:
                oldest = f"{self.history_path}.{self.history_max_backups}"
                if os.path.exists(oldest):
                    try:
                        os.remove(oldest)
                    except Exception:
                        pass
                for i in range(self.history_max_backups - 1, 0, -1):
                    src = f"{self.history_path}.{i}"
                    dst = f"{self.history_path}.{i+1}"
                    if os.path.exists(src):
                        try:
                            os.replace(src, dst)
                        except Exception:
                            pass
                # Текущий в .1
                try:
                    os.replace(self.history_path, f"{self.history_path}.1")
                except Exception:
                    pass
            else:
                # Если бэкапы не нужны — просто очищаем файл
                try:
                    os.remove(self.history_path)
                except Exception:
                    pass
        except Exception:
            pass

    def _write_jsonl(self, data: Dict[str, Any]) -> None:
        try:
            self._maybe_rotate_history()
            with open(self.history_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(data, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _history_event(self, role: str, content: str, meta: Dict[str, Any] | None = None) -> None:
        evt: Dict[str, Any] = {
            "ts": self._now_msk().isoformat(timespec="seconds"),
            "session_id": self.session_id,
            "role": role,
            "content": content,
        }
        if meta:
            evt["meta"] = meta
        self._write_jsonl(evt)
        # Поддерживаем in-memory краткую историю
        if self.preload_last_n > 0:
            self.recent_events.append(evt)
            if len(self.recent_events) > self.preload_last_n:
                self.recent_events = self.recent_events[-self.preload_last_n:]

    def _preload_recent(self) -> None:
        self.recent_events = []
        if self.preload_last_n <= 0:
            return
        try:
            if os.path.exists(self.history_path):
                with open(self.history_path, "r", encoding="utf-8") as f:
                    lines = f.readlines()[-self.preload_last_n:]
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        self.recent_events.append(json.loads(line))
                    except Exception:
                        continue
        except Exception:
            # Тихо игнорируем ошибки чтения
            pass

    def get_recent_history(self, n: int | None = None) -> List[Dict[str, Any]]:
        if not self.recent_events:
            return []
        k = min(len(self.recent_events), n) if n else len(self.recent_events)
        return self.recent_events[-k:]

    def save_session(self, path: str | None = None) -> str:
        target = path or str(DATA_DIR / f"session_{self.session_id}.json")
        try:
            with open(target, "w", encoding="utf-8") as f:
                json.dump({
                    "session_id": self.session_id,
                    "started_at": self._now_msk().isoformat(timespec="seconds"),
                    "messages": self.messages,
                }, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        return target

    def extract_json(self, text: str) -> Dict[str, Any] | None:
        m = self.JSON_BLOCK_RE.findall(text)
        if not m:
            try:
                return json.loads(text)
            except Exception:
                return None
        try:
            return json.loads(m[-1])
        except Exception:
            return None

    # ===== Gmail helpers (NL commands) =====
    def _extract_email(self, header_value: str | None) -> str | None:
        if not header_value:
            return None
        m = re.search(r"<([^>]+)>", header_value)
        if m:
            return m.group(1).strip()
        m = re.search(r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", header_value)
        return m.group(1).strip() if m else None

    def _pick_msg_by_sender(self, who: str) -> int | None:
        if not self._gmail_last:
            return None
        w = who.strip().casefold()
        for i, it in enumerate(self._gmail_last, 1):
            frm = (it.get("from") or "").casefold()
            if w in frm:
                return i
        return None

    def _gmail_read_by_index(self, idx: int) -> str:
        if not self._gmail_last:
            return "Сначала «покажи письма», затем «прочитай письмо №2»."
        if idx < 1 or idx > len(self._gmail_last):
            return f"Нет письма с номером {idx}. Доступны 1..{len(self._gmail_last)}."
        item = self._gmail_last[idx - 1]
        mid = item.get("id")
        if not mid:
            return "Не удалось определить id письма."

        msg = self.call_tool("gmail_read", {"message_id": mid})
        body = msg.get("body") or msg.get("text") or msg.get("snippet") or ""
        header = f"{msg.get('date')} | {msg.get('from')} → {msg.get('to')}\nТема: {msg.get('subject')}\n"

        self._last_read = {
            "id": mid,
            "thread_id": msg.get("threadId") or msg.get("thread_id") or item.get("threadId"),
            "from_email": self._extract_email(msg.get("from") or item.get("from")),
            "subject": msg.get("subject") or item.get("subject"),
        }
        return header + ("\n" + body.strip())

    def _gmail_reply_by_index(self, idx: int, reply_text: str) -> str:
        if not self._gmail_last:
            return "Сначала «покажи письма», затем «ответь №N: ...»."
        if idx < 1 or idx > len(self._gmail_last):
            return f"Нет письма с номером {idx}. Доступны 1..{len(self._gmail_last)}."

        item = self._gmail_last[idx - 1]
        mid = item.get("id")

        msg = self.call_tool("gmail_read", {"message_id": mid})
        thread_id = msg.get("threadId") or msg.get("thread_id") or item.get("threadId")
        subject = msg.get("subject") or item.get("subject") or ""
        to_email = self._extract_email(msg.get("from") or item.get("from"))

        if not to_email:
            return "Не удалось определить адрес отправителя для ответа."
        if not thread_id:
            return "Не удалось определить thread_id письма."

        subj = subject if subject.lower().startswith("re:") else f"Re: {subject or ''}".strip()

        sent = self.call_tool("gmail_send", {"to_email": to_email, "subject": subj, "text": reply_text.strip(), "thread_id": thread_id})
        if isinstance(sent, dict) and sent.get("error"):
            return f"Ошибка отправки: {sent.get('error')}"
        return "Ответ отправлен."

    def _gmail_send_new(self, to_email: str, subject: str, text: str) -> str:
        sent = self.call_tool("gmail_send", {"to_email": to_email.strip(), "subject": subject.strip(), "text": text.strip(), "thread_id": None})
        if isinstance(sent, dict) and sent.get("error"):
            return f"Ошибка отправки: {sent.get('error')}"
        return "Письмо отправлено."

    def _gmail_list(self, query: str = "in:inbox", n: int = 5) -> str:
        if "gmail_list" not in self.tools:
            return "Функции почты недоступны в этом окружении."
        items = self.call_tool("gmail_list", {"query": query, "max_results": n, "labels": None})
        self._gmail_last = items or []
        if not items:
            return "Писем не нашлось."
        lines = []
        for i, it in enumerate(items, 1):
            lines.append(f"{i}. {it.get('date')} | {it.get('from')} | {it.get('subject')}\n{it.get('snippet')}")
        return "\n\n".join(lines)

    def _handle_gmail_nl(self, text: str) -> str | None:
        t = text.strip()
        tl = t.lower()

        # отправка нового письма — варианты ввода
        m = re.search(r"отправ(?:ь|ить)\s+письмо\s+(\S+)\s+тема\s*[:\-]\s*(.+?)\s+текст\s*[:\-]\s*(.+)$", t, flags=re.I)
        if m:
            return self._gmail_send_new(m.group(1).strip(), m.group(2).strip().strip('"“”'), m.group(3).strip().strip('"“”'))
        m = re.search(r"отправ(?:ь|ить)\s+письмо\s+(\S+)\s+[\"“](.+?)[\"”]\s+[\"“](.+?)[\"”]$", t, flags=re.I)
        if m:
            return self._gmail_send_new(m.group(1).strip(), m.group(2).strip(), m.group(3).strip())

        # ответ на последнее письмо
        m = re.search(r"ответ(?:ь|ить)\s*(?:на\s*последн(?:ее|ему)\s*письмо|последнему)\s*[:\-]\s*(.+)$", t, flags=re.I)
        if m:
            if not self._gmail_last:
                return "Сначала «покажи письма», чтобы я знал, какому письму отвечать."
            return self._gmail_reply_by_index(len(self._gmail_last), m.group(1).strip())

        # ответ по отправителю: «ответь Имя Фамилия, что ...»
        m = re.search(r"ответ(?:ь|ить)\s+(.+?),\s*что\s+(.+)$", t, flags=re.I)
        if m:
            name = m.group(1).strip()
            body = m.group(2).strip()
            idx = self._pick_msg_by_sender(name)
            if idx:
                return self._gmail_reply_by_index(idx, body)
            return f"Не нашёл письма от «{name}». Сначала «покажи письма от {name}», потом снова «ответь {name}, что …»."

        # прочитать последнее
        if re.search(r"(прочитай|открой).*(последн(ее|ее|ее)|last)", tl, flags=re.I):
            if not self._gmail_last:
                return "Сначала «покажи письма», например: «покажи письма»."
            return self._gmail_read_by_index(len(self._gmail_last))

        # прочитать по номеру
        m = re.search(r"(?:прочитай|открой)\s*(?:письмо)?\s*№?\s*(\d+)\b", tl, flags=re.I)
        if m:
            return self._gmail_read_by_index(int(m.group(1)))

        # список/поиск писем: срабатывает ТОЛЬКО когда явно упоминаются почта/gmail/письма/входящие/непрочитанные/inbox
        # но если явное намерение ОТПРАВКИ/ОТВЕТА присутствует, отдаём на обработку LLM (чтобы не спутать с 'письм')
        if re.search(r"\b(отправ(?:ь|ить)|ответ(?:ь|ить)|напиш(?:и|ите)|написать)\b", tl):
            return None
        if not re.search(r"\b(gmail|почт|письм|входящ|inbox|непрочитан)\w*", tl):
            return None

        n = 5
        query = "in:inbox"

        m = re.search(r"(\d{1,3})\s*$", tl)
        if m:
            try:
                n = int(m.group(1))
            except ValueError:
                pass
            tl = tl[: m.start()].strip()

        if "непрочитан" in tl or "непрочитанные" in tl:
            query += " is:unread"

        m = re.search(r"от\s+([^\d]+?)$", tl)
        if m:
            sender = m.group(1).strip().strip('"“”\'')
            sender = re.sub(r"\b(последние|письма|входящие?)\b", "", sender).strip()
            if sender:
                query = f'in:inbox from:{sender}'

        m = re.search(r"[\"“](.+?)[\"”]", tl)
        if m:
            phrase = m.group(1).strip()
            if phrase:
                query = f'in:inbox "{phrase}"'

        m = re.search(r"тема\s*:\s*(.+)$", tl)
        if m and m.group(1).strip():
            phrase = m.group(1).strip()
            query = f'in:inbox subject:({phrase})'

        return self._gmail_list(query=query, n=n)

    # === Работа с инструментами ===
    def call_tool(self, name: str, args: Dict[str, Any]) -> Any:
        tool = self.tools.get(name)
        if not tool:
            msg = f"Tool '{name}' not found"
            print(f"[TOOL] {msg}")
            return {"error": msg}
        # Короткий вывод аргументов в консоль
        try:
            args_str = json.dumps(args, ensure_ascii=False)
            if len(args_str) > 200:
                args_str = args_str[:200] + "…"
        except Exception:
            args_str = str(args)
        # Нормализуем популярные синонимы параметров под схему инструментов
        args = self._normalize_tool_args(name, dict(args or {}))
        try:
            norm_str = json.dumps(args, ensure_ascii=False)
            if len(norm_str) > 200:
                norm_str = norm_str[:200] + "…"
        except Exception:
            norm_str = str(args)
        print(f"[TOOL] {name} args={norm_str}")
        try:
            result = tool.forward(**args)
            return result
        except Exception as e:
            err = {"error": str(e)}
            print(f"[TOOL] {name} ERROR: {err['error']}")
            return err

    def _normalize_tool_args(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """Приводит распространённые синонимы аргументов к ожидаемым именам.
        Не влияет на валидные корректные ключи.
        """
        if name == "currency_converter":
            # ожидается: base_currency, target_currency, amount?
            for k in ("source", "from", "base"):
                if k in args and "base_currency" not in args:
                    args["base_currency"] = args.pop(k)
                    break
            for k in ("target", "to"):
                if k in args and "target_currency" not in args:
                    args["target_currency"] = args.pop(k)
                    break
            # amount -> float при возможности
            if "amount" in args:
                try:
                    args["amount"] = float(args["amount"]) if args["amount"] is not None else None
                except Exception:
                    pass
        elif name == "gmail_list":
            # ожидается: query?, max_results?, labels?
            if "n" in args and "max_results" not in args:
                args["max_results"] = args.pop("n")
            if "num" in args and "max_results" not in args:
                args["max_results"] = args.pop("num")
            if "q" in args and "query" not in args:
                args["query"] = args.pop("q")
        elif name == "tavily_search":
            # ожидается: query, max_results?, search_depth?
            if "num" in args and "max_results" not in args:
                args["max_results"] = args.pop("num")
            if "depth" in args and "search_depth" not in args:
                args["search_depth"] = args.pop("depth")
        elif name == "weather_tool":
            if "city_name" in args and "city" not in args:
                args["city"] = args.pop("city_name")
        elif name == "time_tool":
            for k in ("timezone", "tz"):
                if k in args and "time_zone" not in args:
                    args["time_zone"] = args.pop(k)
                    break
        elif name == "geocode_tool":
            if "address" in args and "query" not in args:
                args["query"] = args.pop("address")
        elif name == "maps_link_tool":
            # допускаем query как синоним address
            if "query" in args and "address" not in args and ("lat" not in args or "lon" not in args):
                args["address"] = args.pop("query")
        return args

    # === Основная логика общения ===
    def send_message(self, user_message: str) -> str:
        """Отправить сообщение модели и вернуть финальный ответ пользователю."""
        # Добавляем сообщение пользователя в историю
        self.messages.append({"role": "user", "content": user_message})
        self._history_event("user", user_message)
        # Перехватываем простые NL-команды по Gmail (если распознали) — выполняем напрямую
        try:
            gmail_nl = self._handle_gmail_nl(user_message)
        except Exception:
            gmail_nl = None
        if gmail_nl is not None:
            self._history_event("assistant", gmail_nl, {"note": "gmail_nl"})
            return gmail_nl
        # Если это запрос на создание события в свободной форме — подскажем модели готовые аргументы
        create_hint = self._maybe_build_create_hint(user_message)
        if create_hint:
            self.messages.append({
                "role": "system",
                "content": (
                        "Пользователь просит СОЗДАТЬ событие. "
                        "Вызови инструмент gcal_create_event с точно этими аргументами: "
                        + json.dumps(create_hint, ensure_ascii=False)
                )
            })

        # Детектор намерения удаления
        def _is_delete_intent(text: str) -> bool:
            t = text.lower()
            return any(word in t for word in ["удали", "удалить", "сотри", "убери", "удаление"])

        # Попытки (до 4-х витков)
        for _ in range(4):
            resp = self.client.chat.completions.create(
                model=self.model,
                messages=self.messages,
                temperature=0.2,
                extra_headers={
                    "HTTP-Referer": "http://localhost",
                    "X-Title": "Console Agent"
                }
            )

            content = resp.choices[0].message.content or ""
            clean = self.strip_think_blocks(content)
            parsed = self.extract_json(clean)

            # Если модель вернула не JSON → просто показываем как текст
            if not parsed:
                self.messages.append({"role": "assistant", "content": content})
                return clean

            # === ВЫЗОВ ИНСТРУМЕНТА ===
            if parsed.get("type") == "tool_call":
                tool_name = parsed.get("tool")
                args = parsed.get("arguments", {}) or {}
                result = self.call_tool(tool_name, args)
                self._history_event("tool", tool_name or "", {"arguments": args, "result": result})

                # Передаём результат обратно модели
                self.messages.append({
                    "role": "tool",
                    "content": json.dumps({
                        "tool": tool_name,
                        "arguments": args,
                        "result": result
                    }, ensure_ascii=False)
                })
                self.messages.append({
                    "role": "user",
                    "content": "Инструмент выполнен, сформируй финальный ответ (type=final)."
                })
                continue

            # === ФИНАЛЬНЫЙ ОТВЕТ (НО ПРОВЕРЯЕМ НАРУШЕНИЯ) ===
            if parsed.get("type") == "final":
                # Нарушение: пользователь просил удалить, но инструмента нет
                if _is_delete_intent(user_message):
                    self.messages.append({
                        "role": "system",
                        "content": (
                            "НАРУШЕНИЕ ПРОТОКОЛА: Пользователь запросил УДАЛЕНИЕ. "
                            "Ты обязан вернуть JSON с type=tool_call и tool=gcal_delete_event. "
                            "Если event_id неизвестен, сначала уточни его вопросом."
                        )
                    })
                    continue  # ещё одна попытка для модели

                # Всё нормально → финальный ответ
                answer = parsed.get("content") or ""
                self.messages.append({"role": "assistant", "content": answer})
                self._history_event("assistant", answer)
                return answer

            # Непредвиденный формат → отдадим как есть
            self._history_event("assistant", clean, {"note": "unparsed_format"})
            return clean

        # Если модель так и не сформировала корректный JSON
        err = "Извините, не удалось получить корректный ответ от модели."
        self._history_event("assistant", err, {"note": "max_attempts"})
        return err


def run_console() -> None:
    agent = ConsoleAgent()
    print("✅ Инструменты готовы.")
    try:
        print(f"ℹ️ LLM: {agent.model} @ {agent.api_base}")
    except Exception:
        pass
    print("💬 Консольный чат запущен.")
    print("Введите сообщение (пустая строка — выход).")
    while True:
        user = input("\n>>> ").strip()
        if not user:
            print("👋 Завершение.")
            break
        print("\n🤖 Ответ:\n", agent.send_message(user))


if __name__ == "__main__":
    run_console()

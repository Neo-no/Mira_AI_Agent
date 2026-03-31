# tools/calendar_tools.py
from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from datetime import datetime, timedelta
import json, os

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = ["https://www.googleapis.com/auth/calendar"]

from datetime import datetime, timedelta, timezone
try:
    from zoneinfo import ZoneInfo
    MSK_TZ = ZoneInfo("Europe/Moscow")
except Exception:
    MSK_TZ = timezone(timedelta(hours=3))

DEFAULT_TZ_NAME = "Europe/Moscow"

def _parse_any_dt_to_msk(s: str) -> datetime:
    """
    Понимает:
    - '2025-10-14T12:00:00+03:00'  -> 12:00 МСК
    - '2025-10-14T09:00:00Z'       -> 12:00 МСК
    - '2025-10-14T12:00:00'        -> 12:00 МСК (наивное считаем МСК)
    - '2025-10-14'                 -> 00:00 МСК
    """
    if "T" not in s:
        return datetime.fromisoformat(s + "T00:00:00").replace(tzinfo=MSK_TZ)

    s = s.replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)  # если есть offset — tzinfo не None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=MSK_TZ)  # наивное трактуем как МСК
    return dt.astimezone(MSK_TZ)


def _to_msk_rfc3339(s: str) -> str:
    return _parse_any_dt_to_msk(s).isoformat(timespec="seconds")

@dataclass
class GCalConfig:
    client_secret_path: str
    token_path: str
    calendar_id: str = "primary"

class GoogleCalendarService:
    def __init__(self, config: GCalConfig):
        self.config = config
        self.service = self._build_service()

    def _build_service(self):
        creds = None
        if os.path.exists(self.config.token_path):
            creds = Credentials.from_authorized_user_file(self.config.token_path, SCOPES)
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                from google.auth.transport.requests import Request
                creds.refresh(Request())
            else:
                flow = InstalledAppFlow.from_client_secrets_file(self.config.client_secret_path, SCOPES)
                # локальный сервер: откроет окно браузера и поймает редирект
                creds = flow.run_local_server(port=0)
            with open(self.config.token_path, "w", encoding="utf-8") as f:
                f.write(creds.to_json())
        return build("calendar", "v3", credentials=creds, cache_discovery=False)

    # ------- низкоуровневые методы -------
    def list_events(self, time_min: Optional[str]=None, time_max: Optional[str]=None,
                    max_results: int=10, query: Optional[str]=None) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {
            "calendarId": self.config.calendar_id,
            "singleEvents": True,
            "orderBy": "startTime",
            "maxResults": max_results,
        }
        if time_min: params["timeMin"] = _to_msk_rfc3339(time_min)
        if time_max: params["timeMax"] = _to_msk_rfc3339(time_max)
        if query:    params["q"] = query

        items = self.service.events().list(**params).execute().get("items", [])
        out = []
        for ev in items:
            start = (ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date"))
            end   = (ev.get("end",   {}).get("dateTime") or ev.get("end",   {}).get("date"))
            out.append({
                "id": ev.get("id"),
                "summary": ev.get("summary"),
                "start": start,
                "end": end,
                "location": ev.get("location"),
                "description": ev.get("description"),
                "htmlLink": ev.get("htmlLink"),
            })
        return out

    def create_event(self, summary: str, start: Optional[str]=None, end: Optional[str]=None,
                     timezone: Optional[str]=None, location: Optional[str]=None,
                     description: Optional[str]=None, attendees: Optional[List[str]]=None,
                     all_day_date: Optional[str]=None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"summary": summary}
        if all_day_date:
            # событие на весь день
            body["start"] = {"date": all_day_date}
            body["end"]   = {"date": (datetime.fromisoformat(all_day_date) + timedelta(days=1)).date().isoformat()}
        else:
            if not start or not end:
                raise ValueError("Нужны start и end либо all_day_date")
            start_msk = _to_msk_rfc3339(start)
            end_msk = _to_msk_rfc3339(end)
            body["start"] = {"dateTime": start_msk, "timeZone": DEFAULT_TZ_NAME}
            body["end"] = {"dateTime": end_msk, "timeZone": DEFAULT_TZ_NAME}

        if location:    body["location"] = location
        if description: body["description"] = description
        if attendees:   body["attendees"] = [{"email": x} for x in attendees]

        ev = self.service.events().insert(calendarId=self.config.calendar_id, body=body).execute()
        return {"id": ev.get("id"), "htmlLink": ev.get("htmlLink")}


    def delete_event(self, event_id: str) -> Dict[str, Any]:
        self.service.events().delete(calendarId=self.config.calendar_id, eventId=event_id).execute()
        return {"ok": True}

    def is_time_available(self, start: str, end: str) -> bool:
        # простой проверяющий листинг: если пересечений нет — свободно
        items = self.list_events(time_min=start, time_max=end, max_results=5)
        return len(items) == 0

    def find_free_slot(self, duration_minutes: int, window_start: str, window_end: str) -> Optional[Dict[str, str]]:
        # простой поиск свободного окна среди событий (листинг + скан)
        events = self.list_events(time_min=window_start, time_max=window_end, max_results=250)
        def to_dt(s: str) -> datetime:
            # поддержим и dateTime, и date (второй считаем полуночью локальной)
            if "T" in s:
                return datetime.fromisoformat(s.replace("Z", "+00:00"))
            return datetime.fromisoformat(s + "T00:00:00")

        busy = sorted([(to_dt(ev["start"]), to_dt(ev["end"])) for ev in events], key=lambda t: t[0])

        cur = to_dt(window_start)
        end = to_dt(window_end)
        need = timedelta(minutes=duration_minutes)

        for s, e in busy:
            if cur + need <= s:
                return {"start": cur.isoformat(timespec="seconds"), "end": (cur+need).isoformat(timespec="seconds")}
            cur = max(cur, e)
        if cur + need <= end:
            return {"start": cur.isoformat(timespec="seconds"), "end": (cur+need).isoformat(timespec="seconds")}
        return None

# -------- обёртки-инструменты (forward) --------

class GCalListEventsTool:
    name = "gcal_list_events"
    description = "Список событий за период."
    inputs = {
        "time_min":   {"type": "string", "nullable": True, "description": "Нижняя граница ISO8601"},
        "time_max":   {"type": "string", "nullable": True, "description": "Верхняя граница ISO8601"},
        "max_results":{"type": "integer","nullable": True, "description": "Максимум результатов"},
        "query":      {"type": "string", "nullable": True, "description": "Поисковая строка"}
    }
    def __init__(self, svc: GoogleCalendarService): self.svc = svc
    def forward(self, **kwargs): return self.svc.list_events(**kwargs)

class GCalCreateEventTool:
    name = "gcal_create_event"
    description = "Создать событие."
    inputs = {
        "summary": {"type":"string","description":"Заголовок"},
        "start": {"type":"string","nullable":True,"description":"ISO8601"},
        "end": {"type":"string","nullable":True,"description":"ISO8601"},
        "timezone": {"type":"string","nullable":True,"description":"Часовой пояс"},
        "location": {"type":"string","nullable":True,"description":"Локация"},
        "description": {"type":"string","nullable":True,"description":"Описание"},
        "attendees": {"type":"array","nullable":True,"items":{"type":"string"},"description":"E-mail участников"},
        "all_day_date": {"type":"string","nullable":True,"description":"Целый день YYYY-MM-DD"},
    }
    def __init__(self, svc: GoogleCalendarService): self.svc = svc
    def forward(self, **kwargs): return self.svc.create_event(**kwargs)

class GCalDeleteEventTool:
    name="gcal_delete_event"
    description="Удалить событие по ID."
    inputs = {"event_id":{"type":"string","description":"ID события"}}
    def __init__(self, svc: GoogleCalendarService): self.svc = svc
    def forward(self, **kwargs): return self.svc.delete_event(**kwargs)

class GCalFindFreeSlotTool:
    name="gcal_find_free_slot"
    description="Найти ближайшее свободное окно."
    inputs = {
        "duration_minutes":{"type":"integer","description":"Длительность, мин"},
        "window_start":{"type":"string","description":"Начало окна ISO8601"},
        "window_end":{"type":"string","description":"Конец окна ISO8601"},
    }
    def __init__(self, svc: GoogleCalendarService): self.svc = svc
    def forward(self, **kwargs): return self.svc.find_free_slot(**kwargs)

class GCalIsTimeAvailableTool:
    name="gcal_is_time_available"
    description="Проверка занятости на интервале."
    inputs = {
        "start":{"type":"string","description":"Начало ISO8601"},
        "end":{"type":"string","description":"Конец ISO8601"},
    }
    def __init__(self, svc: GoogleCalendarService): self.svc = svc
    def forward(self, **kwargs): return self.svc.is_time_available(**kwargs)

__all__ = [
    "GCalConfig","GoogleCalendarService",
    "GCalListEventsTool","GCalCreateEventTool","GCalDeleteEventTool",
    "GCalFindFreeSlotTool","GCalIsTimeAvailableTool",
]

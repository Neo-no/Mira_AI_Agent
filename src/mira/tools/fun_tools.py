import random
import requests
from typing import Any, Dict, Optional
from smolagents import Tool


class RandomJokeTool(Tool):
    """Возвращает случайный анекдот/шутку.

    Источники:
    - RU: rzhunemogu.ru (без ключа) — возможны редкие сбои формата;
           при ошибке используется небольшой локальный пул анекдотов.
    - EN: JokeAPI (v2.jokeapi.dev)
    """

    name = "joke_tool"
    description = "Случайный анекдот/шутка на русском или английском."
    inputs = {
        "lang": {"type": "string", "nullable": True, "description": "Язык: 'ru' или 'en'. По умолчанию 'ru'"},
        "category": {"type": "string", "nullable": True, "description": "Категория для EN (Any, Programming, Dark, etc.)"}
    }
    output_type = "object"

    RU_FALLBACK = [
        "Программист пришёл в магазин за хлебом. Жена сказала: возьми один, если будут яйца — возьми десяток. Он взял десять хлебов.",
        "— Пап, а правда, что программисты едят мало? — Нет, сынок, просто они едят часто: по одному байту.",
        "Тестировщик заходит в бар: заказывает пиво, 0 пива, −1 пива, кота... Бар сломался.",
    ]

    def __init__(self, timeout: int = 8):
        super().__init__()
        self.timeout = timeout

    def _ru_joke(self) -> str:
        try:
            # rzhunemogu часто отдаёт cp1251 и невалидный JSON — парсим вручную
            url = "https://rzhunemogu.ru/RandJSON.aspx?CType=1"
            resp = requests.get(url, timeout=self.timeout)
            raw = resp.content.decode("cp1251", errors="ignore")
            # ожидаемый формат: {"content":"..."}
            start = raw.find('"content"')
            if start >= 0:
                start = raw.find(':', start)
                if start >= 0:
                    # скипаем до кавычки
                    start = raw.find('"', start)
                    end = raw.rfind('"')
                    if start >= 0 and end > start:
                        return raw[start + 1:end].strip()
            # если не удалось — фолбэк
            return random.choice(self.RU_FALLBACK)
        except Exception:
            return random.choice(self.RU_FALLBACK)

    def _en_joke(self, category: Optional[str]) -> str:
        try:
            cat = (category or "Any")
            url = f"https://v2.jokeapi.dev/joke/{cat}?format=json"
            resp = requests.get(url, timeout=self.timeout, headers={"User-Agent": "joke_tool/1.0"})
            resp.raise_for_status()
            j = resp.json()
            if j.get("type") == "single":
                return j.get("joke") or ""
            if j.get("type") == "twopart":
                return f"{j.get('setup', '')}\n{j.get('delivery', '')}".strip()
            return ""
        except Exception:
            # простой английский фолбэк
            return random.choice([
                "There are 10 types of people in the world: those who understand binary and those who don't.",
                "Why do programmers prefer dark mode? Because light attracts bugs.",
            ])

    def forward(self, lang: Optional[str] = None, category: Optional[str] = None) -> Dict[str, Any]:
        lang = (lang or "ru")
        text = self._ru_joke() if lang.lower().startswith("ru") else self._en_joke(category)
        return {"joke": text, "lang": lang, "summary": "Случайная шутка"}

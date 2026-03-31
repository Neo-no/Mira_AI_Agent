import requests
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus
from xml.etree import ElementTree as ET
from smolagents import Tool


class NewsTool(Tool):
    """Получение ленты новостей через Google News RSS.

    Без API‑ключа. Поддерживает топ‑ленты и поиск по запросу.
    Возвращает последние N новостей: заголовок, ссылка, источник и время.
    """

    name = "news_tool"
    description = (
        "Получает свежие новости (топ или по запросу) через Google News RSS. "
        "Возвращает список объектов с заголовком, ссылкой, источником и временем публикации."
    )
    inputs = {
        "query": {"type": "string", "description": "Поисковый запрос (если не задан, выдаёт топ‑новости)", "nullable": True},
        "lang": {"type": "string", "description": "Язык ленты (напр., 'ru', 'en'). По умолчанию 'ru'", "nullable": True},
        "region": {"type": "string", "description": "Регион гео (напр., 'RU', 'US'). По умолчанию 'RU'", "nullable": True},
        "num": {"type": "integer", "description": "Сколько новостей вернуть (1–20). По умолчанию 5", "nullable": True}
    }
    output_type = "object"

    def __init__(self, timeout: int = 8):
        super().__init__()
        self.timeout = timeout

    def _build_feed_url(self, query: Optional[str], lang: str, region: str) -> str:
        base = "https://news.google.com/rss"
        if query:
            q = quote_plus(query)
            return f"{base}/search?q={q}&hl={lang}&gl={region}&ceid={region}:{lang}"
        return f"{base}?hl={lang}&gl={region}&ceid={region}:{lang}"

    def _parse_feed(self, xml_text: str, limit: int) -> Dict[str, Any]:
        root = ET.fromstring(xml_text)
        channel = root.find("channel")
        items = []
        if channel is None:
            return {"items": items}
        for it in channel.findall("item")[:limit]:
            title = (it.findtext("title") or "").strip()
            link = (it.findtext("link") or "").strip()
            pub = (it.findtext("pubDate") or "").strip()
            source = None
            # Источник находится в пространстве имён или как подэлемент <source>
            src_el = it.find("source")
            if src_el is not None:
                source = (src_el.text or "").strip()
            items.append({
                "title": title,
                "link": link,
                "pubDate": pub,
                "source": source
            })
        return {"count": len(items), "items": items}

    def forward(self, query: Optional[str] = None, lang: Optional[str] = None, region: Optional[str] = None, num: Optional[int] = None) -> Dict[str, Any]:
        limit = min(20, max(1, int((num if num is not None else 5))))
        lang = lang or "ru"
        region = region or "RU"
        url = self._build_feed_url(query, lang, region)
        try:
            resp = requests.get(url, timeout=self.timeout, headers={"User-Agent": "Mozilla/5.0 (news_tool)"})
            resp.raise_for_status()
            data = self._parse_feed(resp.text, limit)
            data["summary"] = f"Новости: {(query or 'топ‑лента')} — {data.get('count', 0)} шт."
            data["feed_url"] = url
            return data
        except Exception as e:
            raise ValueError(f"Не удалось получить новости: {str(e)}")

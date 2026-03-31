import requests
from typing import Any, Dict, List, Optional
from smolagents import Tool

class TavilySearchTool(Tool):
    """Веб‑поиск через Tavily API.

    Требуется API‑ключ Tavily. Возвращает нормализованные результаты: title, url, snippet.
    """

    name = "tavily_search"
    description = (
        "Ищет в интернете через Tavily API. Требуется ключ API. "
        "Возвращает список результатов с заголовком, ссылкой и сниппетом."
    )
    inputs = {
        "query": {"type": "string", "description": "Поисковый запрос"},
        "max_results": {"type": "integer", "description": "Сколько результатов вернуть (1–20). По умолчанию 5", "nullable": True},
        "search_depth": {"type": "string", "description": "'basic' или 'advanced' (по умолчанию 'basic')", "nullable": True},
    }
    output_type = "object"

    def __init__(self, api_key: str, timeout: int = 10):
        super().__init__()
        if not api_key:
            raise ValueError("Не указан api_key для TavilySearchTool")
        self.api_key = api_key
        self.timeout = timeout
        self.endpoint = "https://api.tavily.com/search"

    def forward(self, query: str, max_results: Optional[int] = None, search_depth: Optional[str] = None) -> Dict[str, Any]:
        limit = min(20, max(1, int((max_results if max_results is not None else 5))))
        payload: Dict[str, Any] = {
            "query": query,
            "max_results": limit,
            "search_depth": (search_depth or "basic"),
        }
        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.api_key,
        }
        resp = requests.post(self.endpoint, json=payload, headers=headers, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()

        items_raw = data.get("results", [])
        items: List[Dict[str, Any]] = []
        for it in items_raw[:limit]:
            items.append({
                "title": (it.get("title") or "").strip(),
                "url": it.get("url"),
                "snippet": (it.get("content") or it.get("snippet") or "").strip(),
                "score": it.get("score"),
            })
        return {"count": len(items), "items": items, "query": query}

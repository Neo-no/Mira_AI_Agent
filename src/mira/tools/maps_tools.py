import requests
from typing import Any, Dict, Optional
from smolagents import Tool


class GeocodeTool(Tool):
    """Геокодирование адреса через OpenStreetMap Nominatim (без ключа).

    Принимает адресную строку и возвращает координаты (lat, lon) и нормализованное имя.
    """

    name = "geocode_tool"
    description = "Преобразует адрес в координаты и нормализованное название через Nominatim."
    inputs = {
        "query": {"type": "string", "description": "Адрес или название места для поиска."}
    }
    output_type = "object"

    def __init__(self, timeout: int = 8):
        super().__init__()
        self.timeout = timeout

    def forward(self, query: str) -> Dict[str, Any]:
        url = "https://nominatim.openstreetmap.org/search"
        params = {"q": query, "format": "json", "limit": 1}
        headers = {"User-Agent": "maps_tools/1.0 (geocode)"}
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
            if not data:
                raise ValueError("Ничего не найдено по адресу")
            item = data[0]
            return {
                "lat": float(item.get("lat")),
                "lon": float(item.get("lon")),
                "display_name": item.get("display_name"),
            }
        except Exception as e:
            raise ValueError(f"Ошибка геокодирования: {str(e)}")


class MapLinkTool(Tool):
    """Генерирует ссылки на карты (Google, Яндекс, OSM) по адресу или координатам.

    Если передан адрес, выполняет геокодирование и формирует кликабельные URL.
    """

    name = "maps_link_tool"
    description = "Создаёт ссылки на карты по координатам или адресу (Google, Яндекс, OSM)."
    inputs = {
        "address": {"type": "string", "nullable": True, "description": "Адрес для поиска (если нет координат)."},
        "lat": {"type": "number", "nullable": True, "description": "Широта."},
        "lon": {"type": "number", "nullable": True, "description": "Долгота."},
        "zoom": {"type": "integer", "nullable": True, "description": "Масштаб карты (1–20), по умолчанию 15"}
    }
    output_type = "object"

    def __init__(self, timeout: int = 8):
        super().__init__()
        self.timeout = timeout

    def _ensure_coords(self, address: Optional[str], lat: Optional[float], lon: Optional[float]) -> Dict[str, Any]:
        if lat is not None and lon is not None:
            return {"lat": float(lat), "lon": float(lon), "display_name": None}
        if not address:
            raise ValueError("Нужно указать либо address, либо lat и lon")

        # Геокодирование через Nominatim
        url = "https://nominatim.openstreetmap.org/search"
        params = {"q": address, "format": "json", "limit": 1}
        headers = {"User-Agent": "maps_tools/1.0 (links)"}
        resp = requests.get(url, params=params, headers=headers, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
        if not data:
            raise ValueError("Адрес не найден")
        top = data[0]
        return {"lat": float(top["lat"]), "lon": float(top["lon"]), "display_name": top.get("display_name")}

    def forward(self, address: Optional[str] = None, lat: Optional[float] = None, lon: Optional[float] = None, zoom: Optional[int] = None) -> Dict[str, Any]:
        coords = self._ensure_coords(address, lat, lon)
        z = min(20, max(1, int((zoom if zoom is not None else 15))))
        la, lo = coords["lat"], coords["lon"]
        gmaps = f"https://www.google.com/maps/@{la},{lo},{z}z"
        yandex = f"https://yandex.ru/maps/?ll={lo}%2C{la}&z={z}"
        osm = f"https://www.openstreetmap.org/#map={z}/{la}/{lo}"

        result = {
            "lat": la,
            "lon": lo,
            "display_name": coords.get("display_name"),
            "google_maps": gmaps,
            "yandex_maps": yandex,
            "openstreetmap": osm
        }
        result["summary"] = "Ссылки на карты с координатами"
        return result

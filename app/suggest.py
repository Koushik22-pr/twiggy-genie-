"""Chat starters based on the time of day, the weather (Open-Meteo, no key needed) and past orders."""
import time

import httpx

from . import commerce, config
from .db import Session, User

_weather: dict[str, tuple[float, dict | None]] = {}


async def weather(city: str, lat: float, lng: float) -> dict | None:
    cached = _weather.get(city)
    if cached and time.time() - cached[0] < 900:
        return cached[1]
    value = None
    try:
        async with httpx.AsyncClient(timeout=4) as client:
            r = await client.get("https://api.open-meteo.com/v1/forecast",
                                 params={"latitude": lat, "longitude": lng, "current": "temperature_2m,rain"})
            current = r.raise_for_status().json()["current"]
            value = {"temperature": current["temperature_2m"], "raining": current["rain"] > 0}
    except (httpx.HTTPError, KeyError, ValueError):
        pass  # suggestions still work without weather
    _weather[city] = (time.time(), value)
    return value


def time_slot(hour: int) -> tuple[str, list[str]]:
    if 5 <= hour < 11:
        return "Good morning", ["Breakfast under ₹300", "Idli sambar"]
    if 11 <= hour < 16:
        return "Lunch time", ["A light lunch under ₹350", "Biryani under ₹400"]
    if 16 <= hour < 19:
        return "Snack time", ["A snack under ₹200", "Something sweet under ₹150"]
    if 19 <= hour < 23:
        return "Dinner time", ["Dinner under ₹400", "Something spicy that arrives in 30 minutes"]
    return "Late night", ["A dessert under ₹200", "Dinner under ₹300"]


async def suggestions(user_id: int) -> dict:
    with Session() as s:
        user = s.get(User, user_id)
    headline, chips = time_slot(config.now_ist().hour)
    now = await weather(user.city, user.lat, user.lng)
    if now:
        headline += f" · {round(now['temperature'])}°C in {user.city}"
        if now["raining"]:
            headline += ", raining"
            chips.insert(0, "Something spicy and hot")
        elif now["temperature"] >= 30:
            chips.insert(0, "Something light, it's hot today")
    past = commerce.usual_order(user_id)
    if past:
        chips.insert(0, "My usual please")
        headline += f" · Your usual from {past.restaurant_name}?"
    return {"headline": headline, "chips": chips[:4]}

"""Kickoff weather for open-air games — prop card display only (Dec 6 2026).

WHICH games get weather is decided by ESPN's own `venue.indoor` flag, never by
a sport list: NFL/MLB/CFB/soccer open-air stadiums qualify, domes and closed
retractable roofs (ESPN marks them indoor) and every NBA/NHL arena do not —
and an NHL outdoor game (Winter Classic) would qualify on its own.

Forecast: Open-Meteo (free, keyless) at the stadium's city, over the game
window [kickoff, kickoff + 3h]: temperature at kickoff, the strongest
sustained wind and gust in the window, the highest precipitation chance, and
the worst weather code. ESPN's own `weather` block has no wind, which is the
number that matters most for passing and fly balls.

Everything fails open to None — weather must never block a card.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests

logger = logging.getLogger(__name__)

GEO_URL = "https://geocoding-api.open-meteo.com/v1/search"
WX_URL = "https://api.open-meteo.com/v1/forecast"
GAME_HOURS = 3

# ESPN writes the state either as "IL" or "Illinois" (MLB) — geography, not a
# sport list. Used only to pick the right city among same-named ones.
_STATE_ABBR = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia", "HI": "Hawaii",
    "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
    "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming",
    "ON": "Ontario", "QC": "Quebec", "BC": "British Columbia", "AB": "Alberta",
    "MB": "Manitoba",
}
# ESPN's venue.address.country → ISO code. ESPN gives the venue the game is
# ACTUALLY played at (London, Munich, Rio, Melbourne, Mexico City, MLB's Tokyo
# or Seoul series, Rickwood Field), so international and neutral-site games
# get their own city's weather — this map only keeps the geocoder from
# picking a same-named city in another country (Melbourne FL, Dublin OH).
_COUNTRY = {
    "USA": "US", "United States": "US", "Canada": "CA", "Mexico": "MX",
    "England": "GB", "Scotland": "GB", "Wales": "GB", "Northern Ireland": "GB",
    "United Kingdom": "GB", "Ireland": "IE", "Germany": "DE", "France": "FR",
    "Spain": "ES", "Italy": "IT", "Brazil": "BR", "Australia": "AU",
    "Japan": "JP", "South Korea": "KR", "Korea": "KR", "Puerto Rico": "PR",
    "Dominican Republic": "DO", "Argentina": "AR", "Netherlands": "NL",
}

# WMO weather codes → (short text, emoji). Severity order = code order, so the
# window's max code is its worst weather.
_WMO = [
    (0, "Clear", "☀️"), (1, "Mostly clear", "🌤"), (2, "Partly cloudy", "⛅"),
    (3, "Cloudy", "☁️"), (45, "Fog", "🌫"), (48, "Fog", "🌫"),
    (51, "Drizzle", "🌦"), (53, "Drizzle", "🌦"), (55, "Heavy drizzle", "🌧"),
    (56, "Freezing drizzle", "🌧"), (57, "Freezing drizzle", "🌧"),
    (61, "Light rain", "🌧"), (63, "Rain", "🌧"), (65, "Heavy rain", "🌧"),
    (66, "Freezing rain", "🌧"), (67, "Freezing rain", "🌧"),
    (71, "Light snow", "🌨"), (73, "Snow", "🌨"), (75, "Heavy snow", "❄️"),
    (77, "Snow", "🌨"), (80, "Showers", "🌦"), (81, "Showers", "🌧"),
    (82, "Heavy showers", "🌧"), (85, "Snow showers", "🌨"), (86, "Snow showers", "❄️"),
    (95, "Thunderstorms", "⛈"), (96, "Thunderstorms", "⛈"), (99, "Thunderstorms", "⛈"),
]
_COMPASS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]

_geo_cache: Dict[Tuple[str, str, str], Optional[Tuple[float, float]]] = {}
_wx_cache: Dict[Tuple[str, str, str], Optional[Dict[str, Any]]] = {}


def _wmo(code: Optional[int]) -> Tuple[str, str]:
    if code is None:
        return "", ""
    best = ("", "")
    for c, txt, em in _WMO:
        if c <= code:
            best = (txt, em)
    return best


def compass(deg: Optional[float]) -> str:
    if deg is None:
        return ""
    return _COMPASS[int(((float(deg) % 360) + 22.5) // 45) % 8]


def _get(url: str, params: Dict[str, Any]) -> Optional[Dict]:
    try:
        r = requests.get(url, params=params, timeout=15)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        logger.debug(f"weather fetch failed {url}: {e}")
        return None


def geocode(city: str, state: str = "", country: str = "") -> Optional[Tuple[float, float]]:
    key = (city or "", state or "", country or "")
    if key in _geo_cache:
        return _geo_cache[key]
    out = None
    if city:
        cc = _COUNTRY.get(country or "", "")
        params: Dict[str, Any] = {"name": city, "count": 10, "language": "en"}
        if cc:
            params["countryCode"] = cc
        d = _get(GEO_URL, params) or {}
        res = d.get("results") or []
        want = _STATE_ABBR.get((state or "").upper(), state or "").lower()
        pick = next((r for r in res if want and (r.get("admin1") or "").lower() == want), None)
        if pick is None and res and (cc or not want):
            pick = res[0]           # Open-Meteo orders by relevance/population
        elif pick is None and res and want:
            logger.debug(f"geocode: no {city} in {state}; skipping rather than guessing")
        if pick:
            out = (float(pick["latitude"]), float(pick["longitude"]))
    _geo_cache[key] = out
    return out


def _parse_iso(ts: str) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat((ts or "").replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def summarize(hourly: Dict[str, List[Any]], kickoff: datetime) -> Optional[Dict[str, Any]]:
    """Game-window summary from Open-Meteo hourly arrays (times in UTC)."""
    times = hourly.get("time") or []
    start = kickoff.replace(minute=0, second=0, microsecond=0, tzinfo=None)
    end = start + timedelta(hours=GAME_HOURS)
    idx = []
    for i, t in enumerate(times):
        try:
            ti = datetime.fromisoformat(t)
        except Exception:
            continue
        if start <= ti <= end:
            idx.append(i)
    if not idx:
        return None

    def col(name):
        xs = hourly.get(name) or []
        return [xs[i] for i in idx if i < len(xs) and xs[i] is not None]

    temp, wind, gust = col("temperature_2m"), col("wind_speed_10m"), col("wind_gusts_10m")
    pop, code, wdir = col("precipitation_probability"), col("weather_code"), col("wind_direction_10m")
    worst = max(code) if code else None
    txt, em = _wmo(int(worst) if worst is not None else None)
    wi = None
    if wind:
        # direction of the strongest sustained hour
        full = hourly.get("wind_speed_10m") or []
        wi = max(idx, key=lambda i: full[i] if i < len(full) and full[i] is not None else -1)
    dirs = hourly.get("wind_direction_10m") or []
    return {
        "condition": txt, "emoji": em,
        "temp_f": round(temp[0]) if temp else None,
        "wind_mph": round(max(wind)) if wind else None,
        "gust_mph": round(max(gust)) if gust else None,
        "wind_dir": compass(dirs[wi]) if wi is not None and wi < len(dirs) and dirs[wi] is not None else "",
        "precip_pct": round(max(pop)) if pop else None,
    }


def forecast(lat: float, lon: float, kickoff_iso: str) -> Optional[Dict[str, Any]]:
    ko = _parse_iso(kickoff_iso)
    if ko is None:
        return None
    ko = ko.astimezone(timezone.utc)
    key = (f"{lat:.3f}", f"{lon:.3f}", ko.strftime("%Y-%m-%dT%H"))
    if key in _wx_cache:
        return _wx_cache[key]
    end = ko + timedelta(hours=GAME_HOURS + 1)
    d = _get(WX_URL, {
        "latitude": lat, "longitude": lon,
        "hourly": "temperature_2m,precipitation_probability,weather_code,"
                  "wind_speed_10m,wind_gusts_10m,wind_direction_10m",
        "temperature_unit": "fahrenheit", "wind_speed_unit": "mph",
        "timezone": "UTC",
        "start_date": ko.date().isoformat(), "end_date": end.date().isoformat(),
    }) or {}
    out = summarize(d.get("hourly") or {}, ko) if d else None
    _wx_cache[key] = out
    return out


def _find_event(sport: str, kickoff_iso: str, home: str, away: str) -> Optional[Dict]:
    from src.data import game_types
    ko = _parse_iso(kickoff_iso)
    days = []
    if ko:
        days = [ko.strftime("%Y%m%d"), (ko - timedelta(days=1)).strftime("%Y%m%d")]
    for day in days:
        for ev in game_types._fetch_events((sport or "").lower(), day):
            comps = (ev.get("competitions") or [{}])[0].get("competitors") or []
            names = [((c.get("team") or {}).get("displayName") or "") for c in comps]
            if (any(game_types._team_match(home, n) for n in names)
                    and any(game_types._team_match(away, n) for n in names)):
                return ev
    return None


def for_game(sport: str, kickoff_iso: str, home: str, away: str) -> Optional[Dict[str, Any]]:
    """Weather for one game, or None. `{"indoor": True}` for a covered venue."""
    try:
        ev = _find_event(sport, kickoff_iso, home, away)
        if not ev:
            return None
        comp = (ev.get("competitions") or [{}])[0]
        venue = comp.get("venue") or {}
        if venue.get("indoor") is True:
            return {"indoor": True, "venue": venue.get("fullName") or ""}
        if venue.get("indoor") is None:
            return None              # unknown roof: say nothing rather than guess
        addr = venue.get("address") or {}
        ll = geocode(addr.get("city") or "", addr.get("state") or "", addr.get("country") or "")
        if not ll:
            return None
        wx = forecast(ll[0], ll[1], ev.get("date") or kickoff_iso)
        if not wx:
            return None
        out = {"indoor": False, "venue": venue.get("fullName") or "",
               "city": addr.get("city") or "", "neutral_site": bool(comp.get("neutralSite")),
               **wx}
        out["rough"] = is_rough(out)
        out["line"] = card_line(out)
        return out
    except Exception as e:
        logger.debug(f"weather for {away} @ {home} failed: {e}")
        return None


def is_rough(wx: Dict[str, Any]) -> bool:
    """Weather worth a second look: real wind, or likely rain/snow."""
    wind, gust, pop = wx.get("wind_mph") or 0, wx.get("gust_mph") or 0, wx.get("precip_pct") or 0
    wet = (wx.get("condition") or "") not in ("", "Clear", "Mostly clear", "Partly cloudy", "Cloudy", "Fog")
    return bool(wind >= 15 or gust >= 25 or (wet and pop >= 50))


def card_line(wx: Optional[Dict[str, Any]]) -> str:
    """'🌧 Rain · 49°F · wind 12 mph NW (gusts 28) · 98% chance of rain'."""
    if not wx or wx.get("indoor"):
        return ""
    parts = []
    head = " ".join(x for x in (wx.get("emoji"), wx.get("condition")) if x)
    if head:
        parts.append(head)
    if wx.get("temp_f") is not None:
        parts.append(f"{wx['temp_f']}°F")
    if wx.get("wind_mph") is not None:
        w = f"wind {wx['wind_mph']} mph"
        if wx.get("wind_dir"):
            w += f" {wx['wind_dir']}"
        if wx.get("gust_mph") is not None and wx["gust_mph"] >= wx["wind_mph"] + 5:
            w += f" (gusts {wx['gust_mph']})"
        parts.append(w)
    if wx.get("precip_pct") is not None and wx["precip_pct"] >= 30:
        parts.append(f"{wx['precip_pct']}% chance of rain/snow")
    return " · ".join(parts)


def clear_caches() -> None:
    _geo_cache.clear()
    _wx_cache.clear()

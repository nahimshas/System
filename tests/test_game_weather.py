"""Kickoff weather on prop cards (Dec 6 2026) — display + log only."""
from datetime import datetime, timezone

from src.data import game_weather as gw


def _hourly():
    return {
        "time": [f"2026-12-06T{h:02d}:00" for h in range(24)],
        "temperature_2m": [50 - h * 0.1 for h in range(24)],
        "precipitation_probability": [10] * 17 + [98, 84, 82, 68] + [10] * 3,
        "weather_code": [3] * 17 + [63, 3, 61, 51] + [3] * 3,
        "wind_speed_10m": [5] * 17 + [7, 10, 12, 9] + [30] * 3,
        "wind_gusts_10m": [8] * 17 + [12, 19, 28, 20] + [40] * 3,
        "wind_direction_10m": [180] * 17 + [22, 14, 342, 300] + [90] * 3,
    }


def test_summary_takes_worst_weather_in_window():
    s = gw.summarize(_hourly(), datetime(2026, 12, 6, 17, tzinfo=timezone.utc))
    assert s["temp_f"] == round(50 - 1.7)
    assert s["condition"] == "Rain"            # worst code in window (63)


def test_window_excludes_hours_after_three():
    h = _hourly()
    s = gw.summarize(h, datetime(2026, 12, 6, 17, tzinfo=timezone.utc))
    assert s["wind_mph"] == 12 and s["gust_mph"] == 28
    assert s["wind_dir"] == "N"                # 342° at the windiest hour
    assert s["precip_pct"] == 98


def test_card_line_and_rough_flag():
    wx = {"indoor": False, "condition": "Rain", "emoji": "🌧", "temp_f": 49,
          "wind_mph": 12, "gust_mph": 28, "wind_dir": "N", "precip_pct": 97}
    assert gw.card_line(wx) == "🌧 Rain · 49°F · wind 12 mph N (gusts 28) · 97% chance of rain/snow"
    assert gw.is_rough(wx)
    calm = {"indoor": False, "condition": "Cloudy", "emoji": "☁️", "temp_f": 45,
            "wind_mph": 10, "gust_mph": 12, "wind_dir": "E", "precip_pct": 2}
    assert gw.card_line(calm) == "☁️ Cloudy · 45°F · wind 10 mph E"
    assert not gw.is_rough(calm)
    assert gw.card_line({"indoor": True}) == ""


def _event(indoor, city="Chicago", state="IL"):
    return {"date": "2026-12-06T18:00Z", "competitions": [{
        "venue": {"fullName": "Soldier Field", "indoor": indoor,
                  "address": {"city": city, "state": state, "country": "USA"}},
        "competitors": [{"team": {"displayName": "Chicago Bears"}},
                        {"team": {"displayName": "Jacksonville Jaguars"}}]}]}


def test_indoor_flag_decides_not_the_sport(monkeypatch):
    from src.data import game_types
    gw.clear_caches()
    monkeypatch.setattr(game_types, "_fetch_events", lambda s, d: [_event(True)])
    assert gw.for_game("nfl", "2026-12-06T18:00Z", "Chicago Bears", "Jacksonville Jaguars") == \
        {"indoor": True, "venue": "Soldier Field"}
    # unknown roof → say nothing
    monkeypatch.setattr(game_types, "_fetch_events", lambda s, d: [_event(None)])
    assert gw.for_game("nfl", "2026-12-06T18:00Z", "Chicago Bears", "Jacksonville Jaguars") is None


def test_open_air_gets_forecast(monkeypatch):
    from src.data import game_types
    gw.clear_caches()
    monkeypatch.setattr(game_types, "_fetch_events", lambda s, d: [_event(False)])
    calls = []

    def fake_get(url, params):
        calls.append(url)
        if url == gw.GEO_URL:
            return {"results": [{"latitude": 1, "longitude": 1, "admin1": "Ohio"},
                                {"latitude": 41.85, "longitude": -87.65, "admin1": "Illinois"}]}
        return {"hourly": _hourly()}
    monkeypatch.setattr(gw, "_get", fake_get)
    wx = gw.for_game("nfl", "2026-12-06T17:00Z", "Chicago Bears", "Jacksonville Jaguars")
    assert wx["indoor"] is False and wx["rough"] is True
    assert wx["line"].startswith("🌧 Light rain")   # ESPN kickoff 18:00 wins over ours
    assert gw.geocode("Chicago", "IL", "USA") == (41.85, -87.65)   # state picks the right one


def test_failures_fail_open(monkeypatch):
    from src.data import game_types
    gw.clear_caches()
    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(game_types, "_fetch_events", boom)
    assert gw.for_game("nfl", "2026-12-06T18:00Z", "A", "B") is None


def test_template_shows_open_air_only():
    src = open("src/report/templates/report_spa.html", encoding="utf-8").read()
    assert "mu.weather and not mu.weather.indoor and mu.weather.line" in src
    assert 'class="prop-weather"' in src


def test_stamped_onto_matchup_features():
    src = open("src/models/prop_hit_rate.py", encoding="utf-8").read()
    assert 'feats["weather"] = _wx[_gk]' in src


def test_international_venue_uses_its_own_country(monkeypatch):
    """NFL abroad: ESPN gives the real venue; geocode inside that country."""
    from src.data import game_types
    gw.clear_caches()
    ev = _event(False, city="London", state="")
    ev["competitions"][0]["venue"].update(
        fullName="Tottenham Hotspur Stadium",
        address={"city": "London", "country": "England"})
    ev["competitions"][0]["neutralSite"] = True
    monkeypatch.setattr(game_types, "_fetch_events", lambda s, d: [ev])
    seen = {}

    def fake_get(url, params):
        if url == gw.GEO_URL:
            seen.update(params)
            return {"results": [{"latitude": 51.5, "longitude": -0.13, "admin1": "England"}]}
        return {"hourly": _hourly()}
    monkeypatch.setattr(gw, "_get", fake_get)
    wx = gw.for_game("nfl", "2026-12-06T17:00Z", "Chicago Bears", "Jacksonville Jaguars")
    assert seen["countryCode"] == "GB"
    assert wx["city"] == "London" and wx["neutral_site"] is True
    assert wx["venue"] == "Tottenham Hotspur Stadium"


def test_us_state_mismatch_is_not_guessed(monkeypatch):
    gw.clear_caches()
    monkeypatch.setattr(gw, "_get", lambda url, params: {"results": [
        {"latitude": 1, "longitude": 1, "admin1": "Ohio"}]})
    # no country, state given and not found → None (never another state's city)
    assert gw.geocode("Springfield", "Illinois", "") is None

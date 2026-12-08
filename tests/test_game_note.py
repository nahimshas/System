"""Game-type chip on cards (user, Dec 7 2026). Display only."""
from src.data.game_note import label


def test_ordinary_game_has_no_chip():
    assert label({"season_game_type": "regular"}) == ""
    assert label(None) == ""


def test_cup_knockout_from_espn_note():
    g = {"season_game_type": "regular", "season_game_note": "NBA Cup - Semifinals"}
    assert label(g) == "NBA Cup - Semifinals · knockout"
    assert label({"season_game_type": "regular",
                  "season_game_note": "NBA Cup - Quarterfinals"}).endswith("knockout")


def test_non_knockout_note_is_shown_plain():
    assert label({"season_game_type": "regular",
                  "season_game_note": "NBA Cup - East Group A"}) == "NBA Cup - East Group A"


def test_types_without_a_note():
    assert label({"season_game_type": "postseason"}) == "Playoffs · knockout"
    assert label({"season_game_type": "play_in"}) == "Play-In · knockout"


def test_every_card_shows_it():
    src = open("src/report/templates/report_spa.html").read()
    for x in ("bet", "a", "prop", "row"):
        assert f"{{% if {x}.game_note %}}" in src, x

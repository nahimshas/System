"""Dec 2 2026: one player-name matcher for every feed join (Kalshi ladder ->
ESPN roster, injuries, box scores). Every case below was a live mismatch or a
live near-miss."""
import inspect

from src.data.player_names import name_key, resolve, same_player

POOL = ["Jalen Williams", "Jaylin Williams", "Shai Gilgeous-Alexander",
        "Cameron Johnson", "Luka Doncic", "Jaren Jackson Jr.", "P.J. Washington",
        "Yegor Demin", "Mitchell Marner", "Gary Payton II", "Artemiy Panarin",
        "De'Aaron Fox", "Nic Claxton", "Alexandre Sarr", "Tim Stützle",
        "Tommy Novak", "JJ Moser", "Christian Anderson"]


class TestNameKey:
    def test_accents_case_punctuation_suffix(self):
        assert name_key("Luka Dončić") == "luka doncic"
        assert name_key("Jaren Jackson Jr.") == "jaren jackson"
        assert name_key("Gary Payton II") == name_key("Gary Payton")
        assert name_key("Trey Murphy III") == "trey murphy"
        assert name_key("P.J. Washington") == name_key("PJ Washington")
        assert name_key("De'Aaron Fox") == "deaaron fox"
        assert name_key("Shai Gilgeous-Alexander") == "shai gilgeous alexander"
        assert name_key("  Juraj   Slafkovský ") == "juraj slafkovsky"

    def test_suffix_only_stripped_from_the_end(self):
        # "V" is a suffix, but a one-token name must survive
        assert name_key("V") == "v"


class TestResolve:
    def test_live_mismatches_resolve(self):
        cases = {
            "Luka Dončić": ("Luka Doncic", "exact"),          # accents (Dec 2)
            "Christian Anderson Jr.": ("Christian Anderson", "exact"),  # suffix (Dec 2)
            "J.J. Moser": ("JJ Moser", "exact"),               # periods (Dec 2)
            "Thomas Novak": ("Tommy Novak", "initial"),        # short first name (Dec 2)
            "Egor Dëmin": ("Yegor Demin", "surname"),          # transliteration
            "Cam Johnson": ("Cameron Johnson", "initial"),
            "Mitch Marner": ("Mitchell Marner", "initial"),
            "Artemi Panarin": ("Artemiy Panarin", "initial"),
            "Alex Sarr": ("Alexandre Sarr", "initial"),
            "Tim Stutzle": ("Tim Stützle", "exact"),
        }
        for name, want in cases.items():
            assert resolve(name, POOL) == want, name

    def test_ambiguous_never_guesses(self):
        # Jalen and Jaylin Williams share a team: no initial-only or surname match
        assert resolve("J. Williams", POOL) == (None, "")
        assert resolve("Bob Williams", POOL) == (None, "")
        assert resolve("Jalen Williams", POOL) == ("Jalen Williams", "exact")

    def test_unknown_player_is_unmatched(self):
        assert resolve("John Smith", POOL) == (None, "")

    def test_surname_alone_needs_a_resembling_first_name(self):
        assert resolve("Zzyzx Demin", POOL) == (None, "")

    def test_same_player_pairwise(self):
        assert same_player("Luka Dončić", "Luka Doncic")
        assert same_player("Cam Johnson", "Cameron Johnson")
        assert not same_player("Paul George", "Kyshawn George")


class TestGrader:
    """Nov 24 2026: Kyshawn George was graded on Paul George's 9 assists (he
    had 3) because the old matcher accepted any shared surname."""

    def _summary(self):
        return {"boxscore": {"players": [{"statistics": [{
            "keys": ["points", "assists"],
            "athletes": [
                {"athlete": {"displayName": "Paul George"}, "stats": ["20", "9"]},
                {"athlete": {"displayName": "Kyshawn George"}, "stats": ["12", "3"]},
                {"athlete": {"displayName": "Luka Doncic"}, "stats": ["31", "8"]},
            ]}]}]}}

    def test_same_surname_teammate_not_borrowed(self):
        from src.data.prop_outcomes import _get_nba_player_stat, _get_player_stat_sum
        s = self._summary()
        assert _get_nba_player_stat(s, "Kyshawn George", "assists") == 3.0
        assert _get_player_stat_sum(s, "Kyshawn George", "assists") == 3.0
        assert _get_nba_player_stat(s, "Luka Dončić", "points") == 31.0

    def test_unmatched_player_is_none_not_a_neighbour(self):
        from src.data.prop_outcomes import _get_nba_player_stat
        assert _get_nba_player_stat(self._summary(), "George", "assists") is None


def test_selector_resolves_through_the_shared_matcher():
    from src.models import prop_hit_rate, prop_matchup
    src = inspect.getsource(prop_hit_rate.select_props)
    assert "resolve_player(" in src and "matched NO" in src
    assert "_resolve_name(" in inspect.getsource(prop_matchup)

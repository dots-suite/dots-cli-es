import pytest

from dots_es.api.highlight_patterns import extract_highlight_patterns


def word(value):
    return {"type": "word", "value": value}


@pytest.mark.parametrize("query, patterns", [
    ("abbatia", [word("abbatia")]),
    ("abbatia ecclesia", [word("abbatia"), word("ecclesia")]),
    ("abbatia AND ecclesia OR monasterium", [word("abbatia"), word("ecclesia"), word("monasterium")]),
    ("abbatia && ecclesia || monasterium", [word("abbatia"), word("ecclesia"), word("monasterium")]),
    ("abbatia and ecclesia", [word("abbatia"), word("ecclesia")]),
    ('"in feudum dare"', [{"type": "phrase", "value": "in feudum dare"}]),
    ('"feudum dare"~3', [word("feudum"), word("dare")]),
    ('"feudum dare"^2', [{"type": "phrase", "value": "feudum dare"}]),
    ("feud*", [{"type": "prefix", "value": "feud"}]),
    ("fe?d*m", [{"type": "wildcard", "value": "fe?d*m"}]),
    ("*dum", [{"type": "wildcard", "value": "*dum"}]),
    ("*", []),
    ("feudum~", [{"type": "fuzzy", "value": "feudum", "distance": 2}]),
    ("feudum~1", [{"type": "fuzzy", "value": "feudum", "distance": 1}]),
    ("feudum^3", [word("feudum")]),
    ("/feud.m/", [{"type": "regexp", "value": "feud.m"}]),
    ("abbatia NOT ecclesia", [word("abbatia")]),
    ("abbatia -ecclesia !monasterium +cella", [word("abbatia"), word("cella")]),
    ("abbatia NOT (ecclesia OR monasterium)", [word("abbatia")]),
    ("(abbatia OR ecclesia) AND cella", [word("abbatia"), word("ecclesia"), word("cella")]),
    ("content:abbatia title:feud*", [word("abbatia"), {"type": "prefix", "value": "feud"}]),
    ('content:(abbatia OR ecclesia) title:"feudum dare"',
     [word("abbatia"), word("ecclesia"), {"type": "phrase", "value": "feudum dare"}]),
    ("creator:Martin abbatia", [word("abbatia")]),
    ("date:[1200 TO 1300} abbatia", [word("abbatia")]),
    ("saint-denis", [word("saint-denis")]),
    (r"a\*b", [word("a*b")]),
    ("abbatia abbatia", [word("abbatia")]),
    ("", []),
    ("NOT", []),
    ("((abbatia", [word("abbatia")]),
    ('"unclosed phrase', [{"type": "phrase", "value": "unclosed phrase"}]),
])
def test_patterns_of_a_query(query, patterns):
    assert extract_highlight_patterns(query) == patterns

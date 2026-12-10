import pytest

from dots_es.api.title_prefix import (
    browse_edit_units,
    count_units_by_facet,
    fold_title,
    group_by_edit_unit,
    sort_edit_units,
    title_prefix_fragments,
)


@pytest.mark.parametrize("title, folded", [
    ("FEUDUM", "feudum"),
    ("Feudum Ædificii", "feudum aedificii"),
    ("FEUDICÆ", "feudicae"),
    ("Cœnobium", "coenobium"),
    ("Terçaria", "tercaria"),
    ("ﬁnis ĳs ſanctus", "finis ijs sanctus"),
    ("Ꜳlbus ꝏrdo ꜹis", "aalbus oordo avis"),
    ("1. FODRA Plumbi", "fodra plumbi"),
    ("3. QUATERNUM Feudum", "quaternum feudum"),
    ("1 FODORUS", "fodorus"),
    ("« Feeudare »", "feeudare »"),
    ("  Feudum   Annuum ", "feudum annuum"),
    ("", ""),
    (None, ""),
])
def test_fold_title(title, folded):
    assert fold_title(title) == folded


def test_no_equivalence_between_u_and_v_nor_i_and_j():
    assert not fold_title("FEVALIS").startswith(fold_title("feu"))
    assert not fold_title("JURABILE").startswith(fold_title("iur"))


class FakeEs:
    """Analyzes as the folding analyzer would, and answers the candidates query with the given titles."""

    def __init__(self, titles, alternatives=None):
        self.titles = titles
        self.alternatives = alternatives or {}
        self.queries = []
        self.indices = self

    def analyze(self, index, body):
        return {"tokens": [{"token": word} for word in body["text"].split()]}

    def search(self, index, body):
        self.queries.append(body["query"])
        return {"hits": {"hits": [
            {"_id": f"r::{n}", "sort": [n], "_source": {
                "passage_id": str(n),
                "title": title,
                "fragment_metadata": {"dublincore": {"alternative": self.alternatives[title]}} if title in self.alternatives else {},
            }}
            for n, title in enumerate(self.titles)
        ]}}


def titles_of(es, query):
    return [fragment["title"] for fragment in title_prefix_fragments(es, "fragments", query, [{"term": {"x": 1}}])]


def test_only_titles_starting_with_the_query_are_kept():
    es = FakeEs(["FEUDUM", "Annale Feudum", "Feudum Abreviatum", "1. FEUDUM", "FEVALIS"])

    assert titles_of(es, "feudum") == ["FEUDUM", "Feudum Abreviatum", "1. FEUDUM"]
    assert titles_of(es, "Feudum a") == ["Feudum Abreviatum"]
    assert titles_of(es, "2. feudum a") == ["Feudum Abreviatum"]


def test_candidates_need_each_word_the_last_one_as_a_prefix():
    es = FakeEs([])

    titles_of(es, "Feudum Æd")

    assert es.queries == [{"bool": {
        "should": [
            {"bool": {"must": [{"term": {"title": "feudum"}}, {"prefix": {"title": "aed"}}]}},
            {"bool": {"must": [
                {"term": {"fragment_metadata.dublincore.alternative": "feudum"}},
                {"prefix": {"fragment_metadata.dublincore.alternative": "aed"}},
            ]}},
        ],
        "minimum_should_match": 1,
        "filter": [{"term": {"x": 1}}]
    }}]


def test_another_form_of_the_title_matches_too():
    es = FakeEs(["FORESTA", "FORESTA", "FORUM"], {"FORESTA": ["Foreste", "Forestus"], "FORUM": "Forum Vetus"})

    assert titles_of(es, "forestu") == ["FORESTA", "FORESTA"]
    assert titles_of(es, "foreste") == ["FORESTA", "FORESTA"]
    assert titles_of(es, "forum v") == ["FORUM"]
    assert titles_of(es, "vetus") == []


@pytest.mark.parametrize("query", ["feu*", "feud?m"])
def test_wildcards_are_taken_literally(query):
    assert titles_of(FakeEs(["FEUDUM", "FEU"]), query) == []


@pytest.mark.parametrize("query", ["", "   ", "1.", "«"])
def test_a_query_without_a_word_finds_nothing_and_asks_nothing(query):
    es = FakeEs(["FEUDUM"])

    assert titles_of(es, query) == []
    assert es.queries == []


def entry(passage_id, resource="ducange_F"):
    return {"resource_id": resource, "passage_id": passage_id, "citeType": "entry", "title": passage_id,
            "ancestors": [], "corpus_order": passage_id, "fragment_metadata": {"a": 1}}


def sub(passage_id, parent, resource="ducange_F"):
    return {"resource_id": resource, "passage_id": passage_id, "citeType": "sous-vedette", "title": passage_id,
            "ancestors": [{"id": parent, "title": parent.upper(), "level": 1, "citeType": "entry"}],
            "corpus_order": passage_id, "path_ids": ["elec", "ducange", resource], "fragment_metadata": {"b": 2}}


def test_children_are_grouped_under_their_entry_in_corpus_order():
    groups = group_by_edit_unit(
        [sub("feltrum-8", "feltrum"), sub("feltrum-9", "feltrum"), entry("feu"), entry("feudum"), sub("feudum-23", "feudum")],
        ["entry"]
    )

    assert [(g["unit"]["passage_id"], g["matched"], [c["passage_id"] for c in g["children"]]) for g in groups] == [
        ("feltrum", False, ["feltrum-8", "feltrum-9"]),
        ("feu", True, []),
        ("feudum", True, ["feudum-23"]),
    ]


def test_an_entry_found_by_its_children_only_is_known_from_their_ancestors():
    [group] = group_by_edit_unit([sub("feltrum-8", "feltrum")], ["entry"])

    assert group["unit"] == {
        "resource_id": "ducange_F",
        "path_ids": ["elec", "ducange", "ducange_F"],
        "collection_facets": None,
        "corpus_order": "feltrum-8",
        "passage_id": "feltrum",
        "title": "FELTRUM",
        "level": 1,
        "citeType": "entry",
        "ancestors": [],
    }


def test_same_passage_id_in_two_resources_makes_two_groups():
    groups = group_by_edit_unit([entry("art_01", "cid1983"), entry("art_01", "cid1984")], ["entry"])

    assert [g["unit"]["resource_id"] for g in groups] == ["cid1983", "cid1984"]


def test_a_fragment_without_an_edited_ancestor_is_its_own_group():
    orphan = {**sub("x-1", "x"), "ancestors": [{"id": "x", "citeType": "section", "level": 1}]}

    [group] = group_by_edit_unit([orphan], ["entry"])

    assert (group["unit"]["passage_id"], group["matched"], group["children"]) == ("x-1", True, [])


def scored(fragment, score):
    return {**fragment, "_score": score}


def unit_ids(groups):
    return [g["unit"]["passage_id"] for g in groups]


def by_notice(fragment):
    return {**fragment, "_matched_queries": ["notice"]}


def test_an_entry_scores_the_sum_of_its_matching_fragments():
    [group] = group_by_edit_unit([scored(sub("feltrum-8", "feltrum"), 2.0), scored(sub("feltrum-9", "feltrum"), 5.0)], ["entry"])

    assert group["score"] == 7.0


@pytest.mark.parametrize("fragments, matched_in", [
    ([entry("feu"), sub("feu-1", "feu")], "content"),
    ([entry("feu"), by_notice(sub("feu-1", "feu"))], "children"),
    ([by_notice(entry("feu")), by_notice(sub("feu-1", "feu"))], "notice"),
])
def test_an_entry_is_found_at_best_in_its_notice_then_its_children_then_the_text(fragments, matched_in):
    [group] = group_by_edit_unit(fragments, ["entry"])

    assert group["matchedIn"] == matched_in


def test_without_sort_entries_go_by_where_they_are_found_then_score_ties_in_corpus_order():
    groups = group_by_edit_unit([
        scored(entry("a"), 9.0),
        scored(entry("b"), 1.0), scored(by_notice(sub("b-1", "b")), 1.0),
        scored(entry("c"), 3.0),
        scored(by_notice(entry("d")), 1.0),
        scored(entry("e"), 3.0),
    ], ["entry"])

    assert unit_ids(sort_edit_units(groups, [])) == ["d", "b", "a", "c", "e"]


@pytest.mark.parametrize("order, expected", [("asc", ["a", "b", "c"]), ("desc", ["c", "b", "a"])])
def test_entries_sorted_by_corpus_order(order, expected):
    groups = group_by_edit_unit([scored(entry("a"), 1.0), scored(entry("b"), 9.0), scored(entry("c"), 5.0)], ["entry"])

    assert unit_ids(sort_edit_units(groups, [{"corpus_order": {"order": order, "missing": "_last"}}])) == expected


def test_entries_sorted_by_folded_title_missing_last():
    untitled = {**entry("z"), "title": None}
    groups = group_by_edit_unit([entry("Écu"), untitled, entry("abbas"), entry("FEUDUM")], ["entry"])
    criterion = {"fragment_metadata.dublincore.title.sort": {"order": "desc", "missing": "_last"}}

    assert unit_ids(sort_edit_units(groups, [criterion])) == ["FEUDUM", "Écu", "abbas", "z"]


class BrowseEs:
    """Answers the page of entries, then the children of these entries."""

    def __init__(self, entries, children):
        self.answers = [entries, children]
        self.bodies = []

    def search(self, index, body):
        self.bodies.append(body)
        hits = [{"_id": f"{f['resource_id']}::{f['passage_id']}", "_source": f, "sort": [n]}
                for n, f in enumerate(self.answers.pop(0))]
        return {"hits": {"hits": hits, "total": {"value": 90388}}}


def test_without_a_query_a_page_of_entries_comes_with_all_their_children():
    es = BrowseEs([entry("a"), entry("aagiatus")], [sub("a-1", "a"), sub("a-2", "a")])

    groups, count = browse_edit_units(es, "fragments", {"bool": {"must": [], "filter": [{"term": {"x": 1}}]}},
                                      ["entry"], 3, 2)

    assert count == 90388
    assert [(g["unit"]["passage_id"], g["matched"], [c["passage_id"] for c in g["children"]]) for g in groups] == [
        ("a", True, ["a-1", "a-2"]),
        ("aagiatus", True, []),
    ]
    assert (es.bodies[0]["from"], es.bodies[0]["size"]) == (4, 2)
    assert {"terms": {"citeType": ["entry"]}} in es.bodies[0]["query"]["bool"]["filter"]


def test_facets_count_entries_each_against_the_other_selections():
    fragments = [entry("a"), sub("a-1", "a"), sub("a-2", "a"), entry("b"), entry("c", "ducange_G"), sub("c-1", "c", "ducange_G")]
    for fragment in fragments:
        fragment["collection_facets"] = ["ducange###Du Cange"]

    counts = count_units_by_facet(fragments, ["entry"], {"resources": {"ducange_G"}}, ["resources", "collections"])

    assert counts["resources"] == {"ducange_F": 2, "ducange_G": 1}
    assert counts["collections"] == {"ducange": 1}

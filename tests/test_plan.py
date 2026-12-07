"""The reflection brief: bounded, normalized, never raises."""

from dap.master.core import plan


def test_a_brief_is_normalized_and_bounded():
    brief = plan.normalize_brief({
        "goal": "  Manage   a tool crib ",
        "records": [{"name": "Team Members!", "fields": ["id", "id", "email"]},
                    "tools", {"name": "team_members", "fields": []}],
        "rules": [f"rule {i}" for i in range(20)],
        "actions": ["borrow"],
        "assumptions": ["one currency"],
    })
    assert brief["goal"] == "Manage a tool crib"
    assert [record["name"] for record in brief["records"]] == ["team_members", "tools"]
    assert brief["records"][0]["fields"] == ["id", "email"]
    assert len(brief["rules"]) == 12
    assert brief["actions"] == ["borrow"]


def test_a_broken_brief_becomes_empty_instead_of_failing():
    assert plan.normalize_brief("not a brief") == plan.EMPTY_BRIEF
    assert plan.normalize_brief(None) == plan.EMPTY_BRIEF
    assert plan.normalize_brief({"records": "tools"})["records"] == []


def test_the_brief_text_and_records_are_compact():
    brief = plan.normalize_brief({"goal": "A library", "records": [{"name": "books", "fields": ["title"]}],
                                  "rules": ["a book cannot be lent twice"]})
    text = plan.brief_text(brief)
    assert "Goal: A library" in text
    assert "books (title)" in text
    assert "Rules: a book cannot be lent twice" in text
    assert plan.records_of(brief) == ["books"]

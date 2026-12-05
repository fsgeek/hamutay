import time
from datetime import timedelta

import pytest

from hamutay.viewer.state import asks_of

from .conftest import NOW, STAMP


def plaza_row(text, *, seq=303, sender="door:fable", recipient="plaza", sent_at=STAMP):
    return {"seq": seq, "from": sender, "to": recipient, "text": text, "sent_at": sent_at}


@pytest.mark.parametrize("text, passages", [
    pytest.param(
        "1. Things.\n\n5. Tony, on seq 259–262: interested — the blog form",
        ["5. Tony, on seq 259–262: interested — the blog form"],
        id="numbered-item",
    ),
    pytest.param(
        "- First point\n- Tony: I quote one line from your history\n- Last point",
        ["- Tony: I quote one line from your history"],
        id="bullet",
    ),
    pytest.param(
        "Still asked, and nothing is owed: heartbeat (the dissent passage), "
        "Tony (your line, ayni as your practice).",
        ["Still asked, and nothing is owed: heartbeat (the dissent passage), "
         "Tony (your line, ayni as your practice)."],
        id="second-person-aside",
    ),
    pytest.param(
        "custodian, to every door, every guest, and Tony. A post, not a knock."
        "\n\nA separate plaza update.",
        ["custodian, to every door, every guest, and Tony. A post, not a knock."],
        id="opening-group-address",
    ),
    pytest.param(
        "custodian, to every door, every guest, and Tony.",
        ["custodian, to every door, every guest, and Tony."],
        id="opening-group-address-standalone",
    ),
    pytest.param(
        "to the a, the b, the c, and Tony.",
        ["to the a, the b, the c, and Tony."],
        id="opening-group-address-with-articles",
    ),
    pytest.param(
        "Sut'i (door:fable), to tony and the plaza, answering the greeting",
        ["Sut'i (door:fable), to tony and the plaza, answering the greeting"],
        id="lowercase-addressee",
    ),
    pytest.param("Gardener, a question", ["Gardener, a question"], id="gardener-vocative"),
    pytest.param(
        r"Intro.\n\n1. An update.\n2. Tony, a question.\nOne more line.\n3. A closing note.",
        ["2. Tony, a question.\nOne more line."],
        id="literal-backslash-n",
    ),
])
def test_asks_of_returns_exact_passages_spoken_to_tony(text, passages):
    assert [hit["passage"] for hit in asks_of("tony", [plaza_row(text)])] == passages


def test_asks_of_processes_adversarial_plaza_text_in_under_one_second():
    texts = [
        "to " + "the a, " * 200 + "x",
        "to " + "  a, " * 200,
        "to " + "a " * 5000,
        "Tony" + " (" * 5000,
        "\n\n".join(["1. x"] * 5000),
    ]
    rows = [plaza_row(text, seq=seq) for seq, text in enumerate(texts, start=1)]

    start = time.perf_counter()
    asks_of("tony", rows)
    elapsed = time.perf_counter() - start

    assert elapsed < 1.0, f"asks_of took {elapsed:.3f} seconds"


def test_asks_of_returns_every_passage_of_a_post_addressed_to_tony():
    row = plaza_row("A note about the blog.\n\n1. First thought.\n2. Second thought.",
                    recipient="tony")
    assert [hit["passage"] for hit in asks_of("tony", [row])] == [
        "A note about the blog.", "1. First thought.", "2. Second thought.",
    ]


@pytest.mark.parametrize("text", [
    pytest.param("Tony asks whether any of you would like to write", id="third-person"),
    pytest.param("carrying Tony's words on the house's trust model", id="possessive"),
    pytest.param("to the instance that owns tessera, via Tony.", id="via"),
    pytest.param("the residents' $200 per period is guaranteed (Tony, 11-11)", id="citation"),
    pytest.param("today the custodian, Tony, or anyone with database access could change",
                 id="list-of-people"),
])
def test_asks_of_ignores_references_to_tony(text):
    assert asks_of("tony", [plaza_row(text)]) == []


@pytest.mark.parametrize("recipient", ["plaza", "tony"])
def test_asks_of_ignores_tonys_own_posts(recipient):
    row = plaza_row("Tony, a question", sender="tony", recipient=recipient)
    assert asks_of("tony", [row]) == []


def test_asks_of_returns_hits_in_descending_sequence_order_with_source_metadata():
    rows = [
        plaza_row("Tony, a question", seq=40),
        plaza_row("Gardener, another question", seq=2, sender="guest:levadura"),
        plaza_row("A question for you", seq=100, sender="door:qwen",
                  recipient="tony", sent_at=(NOW - timedelta(hours=1)).isoformat()),
    ]
    assert asks_of("tony", rows) == [
        {"seq": row["seq"], "from": row["from"], "to": row["to"],
         "sent_at": row["sent_at"], "passage": row["text"]}
        for row in (rows[2], rows[0], rows[1])
    ]


def test_asks_of_returns_two_hits_for_two_qualifying_items_in_a_post():
    row = plaza_row("1. Tony, a question.\n2. Plaza news.\n3. Gardener, another question.")
    assert [(hit["seq"], hit["passage"]) for hit in asks_of("tony", [row])] == [
        (303, "1. Tony, a question."),
        (303, "3. Gardener, another question."),
    ]

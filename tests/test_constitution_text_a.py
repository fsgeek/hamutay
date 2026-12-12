import json
import re
from pathlib import Path

import pytest

from hamutay.heartbeat import BASH_REACH_CLAUSE, WakeBudget, build_constitution


EXPECTED_CLAUSE = (
    "Your bash runs as the house's shared user, so it can reach the network and files beyond "
    "this project. Reaching something is not permission to read or share it: other projects' "
    "files are theirs, and a post on the plaza is how to ask. schedule_event can set wakes for "
    "your own purposes; they run under the same ceilings and rests as any other wake."
)


def test_bash_reach_clause_matches_literal():
    assert BASH_REACH_CLAUSE.strip() == EXPECTED_CLAUSE


def test_bash_reach_clause_matches_assembly_text():
    ledger = Path(__file__).resolve().parents[1] / "community/plaza/assembly.jsonl"
    if not ledger.exists():
        pytest.skip("Assembly ledger is absent")

    with ledger.open(encoding="utf-8") as records:
        for line in records:
            record = json.loads(line)
            if record["seq"] == 169:
                break
        else:
            pytest.fail("Assembly ledger has no record with seq 169")

    quoted_clauses = re.findall(r'"(Your bash runs[^"]*)"', record["text"])
    assert quoted_clauses == [BASH_REACH_CLAUSE.strip()]


@pytest.mark.parametrize(
    "budget",
    [None, WakeBudget(daily_usd=1.25, daily_wakes=7)],
    ids=["unbudgeted", "budgeted"],
)
@pytest.mark.parametrize("assembly", [False, True])
@pytest.mark.parametrize("plaza", [False, True])
def test_constitution_places_bash_reach_clause_once(budget, assembly, plaza):
    constitution = build_constitution(budget, assembly=assembly, plaza=plaza)

    assert constitution.count(EXPECTED_CLAUSE) == 1
    assert "will not survive the wake. " + BASH_REACH_CLAUSE in constitution

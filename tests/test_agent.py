"""
Tests for the solving agent's full pipeline, using fake retrieval and a
fake Claude so they run offline, with no API key, index, or model.

Run:
    python -m pytest tests/test_agent.py -v
"""

import sys
import os
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.solver.puzzle import Puzzle, Slot, Crossing
from src.solver.agent import CrosswordAgent
from src.llm.generator import LLMFatalError


# --- Test puzzle -----------------------------------------------------------

def make_mini_puzzle(answers=("CAT", "ATE", "BED")):
    """3x3 puzzle: 1-across and 3-across both cross 2-down.

        C A T
        # T #
        B E D
    """
    grid = [
        [".", ".", "."],
        ["#", ".", "#"],
        [".", ".", "."],
    ]
    a1, d2, a3 = answers
    slots = {
        "1-across": Slot(1, "across", "Feline pet", 3, 0, 0,
                         [(0, 0), (0, 1), (0, 2)], answer=a1),
        "2-down": Slot(2, "down", "Had dinner", 3, 0, 1,
                       [(0, 1), (1, 1), (2, 1)], answer=d2),
        "3-across": Slot(3, "across", "Place to sleep", 3, 2, 0,
                         [(2, 0), (2, 1), (2, 2)], answer=a3),
    }
    crossings = [
        Crossing((0, 1), "1-across", 1, "2-down", 0),
        Crossing((2, 1), "3-across", 1, "2-down", 2),
    ]
    return Puzzle(rows=3, cols=3, grid=grid, slots=slots, crossings=crossings,
                  title="Test Mini")


# --- Fakes -----------------------------------------------------------------

class FakeRetriever:
    """Returns fixed candidates per clue: {clue: [(answer, score), ...]}."""

    def __init__(self, table):
        self.table = table
        self.calls = 0

    def get_candidates(self, clue, answer_length, top_k=50):
        self.calls += 1
        return [{"answer": a, "score": s, "clue": clue}
                for a, s in self.table.get(clue, []) if len(a) == answer_length]


class FakeClient:
    """Stands in for anthropic.Anthropic for the verifier: rates every answer 1.0."""

    def __init__(self):
        self.messages = self

    def create(self, **kwargs):
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="1.0")])


class FakeLLM:
    """Stands in for LLMGenerator.

    first_pass: {clue: [answers]} returned for requests without known letters.
    requery:    {clue: [answers]} returned for requests with known letters.
    """

    def __init__(self, first_pass=None, requery=None, fatal=False):
        self.first_pass = first_pass or {}
        self.requery = requery or {}
        self.fatal = fatal
        self.requests = []
        self.client = FakeClient()
        self.model = "fake-model"

    def get_candidates_batch(self, requests, callback=None):
        if self.fatal:
            raise LLMFatalError("Anthropic API key was rejected")
        results = {}
        for req in requests:
            self.requests.append(req)
            table = self.requery if req.get("known_letters") else self.first_pass
            answers = table.get(req["clue"], [])
            cands = [{"answer": a, "score": 1.0 - i * 0.08, "clue": f"[LLM] {a}",
                      "answer_length": req["answer_length"]}
                     for i, a in enumerate(answers)]
            results[req["slot_id"]] = cands
            if callback:
                callback(req["slot_id"], cands)
        return results

    def requeries(self):
        return [r for r in self.requests if r.get("known_letters")]


# --- Tests -----------------------------------------------------------------

class TestCrosswordAgent:

    def test_confident_retrieval_solves_in_one_pass(self):
        """Strong, consistent retrieval answers: solve in pass 1 with no Claude calls."""
        retriever = FakeRetriever({
            "Feline pet": [("CAT", 0.95)],
            "Had dinner": [("ATE", 0.95)],
            "Place to sleep": [("BED", 0.95)],
        })
        llm = FakeLLM()
        result = CrosswordAgent(make_mini_puzzle(), retriever, llm, max_passes=3).solve()

        assert result["solution"] == {"1-across": "CAT", "2-down": "ATE", "3-across": "BED"}
        assert result["passes_used"] == 1
        assert result["metrics"]["perfect"]
        assert llm.requests == []

    def test_answer_key_does_not_influence_solving(self):
        """A consistent grid is accepted even if the answer key disagrees.

        The solver must decide using only conflicts and confidence. If it read
        the answer key, it would re-query these "wrong" slots.
        """
        puzzle = make_mini_puzzle(answers=("DOG", "OWL", "LID"))
        retriever = FakeRetriever({
            "Feline pet": [("CAT", 0.95)],
            "Had dinner": [("ATE", 0.95)],
            "Place to sleep": [("BED", 0.95)],
        })
        llm = FakeLLM()
        result = CrosswordAgent(puzzle, retriever, llm, max_passes=3).solve()

        assert result["solution"] == {"1-across": "CAT", "2-down": "ATE", "3-across": "BED"}
        assert result["passes_used"] == 1
        assert llm.requeries() == []
        assert not result["metrics"]["perfect"]  # scored against the key afterward

    def test_conflict_triggers_requery_with_crossing_letters(self):
        """A wrong answer that breaks its crossings gets re-queried with a pattern."""
        retriever = FakeRetriever({
            "Feline pet": [("CAT", 0.95)],
            "Had dinner": [("OWL", 0.50)],   # wrong, and low enough to also ask Claude
            "Place to sleep": [("BED", 0.95)],
        })
        llm = FakeLLM(requery={"Had dinner": ["ATE"]})
        result = CrosswordAgent(make_mini_puzzle(), retriever, llm, max_passes=3).solve()

        assert result["solution"]["2-down"] == "ATE"
        assert result["passes_used"] >= 2
        requery = [r for r in llm.requeries() if r["slot_id"] == "2-down"]
        assert requery, "2-down should have been re-queried"
        # Crossing letters come from CAT (A at position 0) and BED (E at position 2)
        assert requery[0]["known_letters"] == {0: "A", 2: "E"}

    def test_fatal_llm_error_stops_the_solve(self):
        """A rejected API key must stop the solve instead of silently continuing."""
        puzzle = make_mini_puzzle()
        puzzle.slots["1-across"].clue = "___ and mouse"  # fill-in-blank goes to Claude
        retriever = FakeRetriever({"Had dinner": [("ATE", 0.95)],
                                   "Place to sleep": [("BED", 0.95)]})
        llm = FakeLLM(fatal=True)

        with pytest.raises(LLMFatalError):
            CrosswordAgent(puzzle, retriever, llm, max_passes=3).solve()

    def test_verification_reuses_solver_retrieval(self):
        """Verification uses the solver's retrieval results instead of searching again."""
        retriever = FakeRetriever({
            "Feline pet": [("CAT", 0.95)],
            "Had dinner": [("ATE", 0.95)],
            "Place to sleep": [("BED", 0.95)],
        })
        CrosswordAgent(make_mini_puzzle(), retriever, FakeLLM(), max_passes=3).solve()

        # One retrieval call per slot during solving, none added by verification
        assert retriever.calls == 3
"""
Semantic verification for crossword answers.

After belief propagation produces a solution, this module validates
each answer against its clue using Claude as a semantic judge.
Catches errors where an answer has correct crossing letters but
doesn't actually match the clue meaning.

Two verification strategies:
    1. LLM verification — asks Claude to score clue-answer pairs
    2. Retrieval verification — checks if the answer appears in
       retrieval results for the clue

If Claude can't be reached for an answer (bad key, no credits, network
or rate-limit failure, or an unreadable reply), that answer is reported
as unchecked instead of being given a default passing score.
Verification never raises: the solve has already finished, so a failure
here is reported, not allowed to discard the solution.
"""

import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

import anthropic

_SCORE_RE = re.compile(r"\d*\.?\d+")


class SemanticVerifier:
    """Verifies crossword answers by scoring clue-answer pair compatibility.

    Args:
        llm: LLMGenerator instance for Claude API calls.
        retriever: Retriever instance for FAISS lookup.
        confidence_threshold: Answers scoring below this are flagged.
    """

    def __init__(self, llm=None, retriever=None, confidence_threshold=0.5):
        self.llm = llm
        self.retriever = retriever
        self.confidence_threshold = confidence_threshold
        self.last_error = None

    def verify_solution(self, puzzle, solution, max_workers=10, retrieval_results=None):
        """Verify all answers in a solution.

        Args:
            puzzle: The Puzzle object with clues.
            solution: Dict mapping slot_id to answer string.
            max_workers: Parallel verification threads.

        Returns:
            Dict with 'verified' (slots that passed), 'flagged' (slots that
            scored low), 'unchecked' (slots Claude couldn't score),
            'scores', 'total', 'flagged_count', 'unchecked_count', and
            'error' (why checks failed, if a whole-run error occurred).
        """
        self.last_error = None
        slot_scores, unchecked = self._score_all(puzzle, solution, max_workers, retrieval_results)

        verified = []
        flagged = []
        for slot_id, score in slot_scores.items():
            if slot_id in unchecked:
                continue
            if score >= self.confidence_threshold:
                verified.append(slot_id)
            else:
                flagged.append(slot_id)

        if unchecked:
            reason = f" ({self.last_error})" if self.last_error else ""
            print(f"  [WARN ] Verification incomplete: {len(unchecked)} answer(s) "
                  f"could not be checked by Claude{reason}")

        return {
            "verified": verified,
            "flagged": flagged,
            "unchecked": sorted(unchecked),
            "scores": slot_scores,
            "total": len(slot_scores),
            "flagged_count": len(flagged),
            "unchecked_count": len(unchecked),
            "error": self.last_error,
        }

    def _score_all(self, puzzle, solution, max_workers, retrieval_results=None):
        """Score all clue-answer pairs, using available methods.

        Returns:
            (scores, unchecked): scores maps slot_id to a combined score;
            unchecked is the set of slots Claude could not score.
        """
        scores = {}
        unchecked = set()

        # Method 1: Retrieval-based scoring (fast, no API cost)
        if self.retriever:
            scores.update(self._retrieval_scores(puzzle, solution, retrieval_results))

        # Method 2: LLM-based scoring (accurate, costs API calls)
        if self.llm:
            llm_scores = self._llm_scores(puzzle, solution, max_workers)
            for slot_id, score in llm_scores.items():
                if score is None:
                    unchecked.add(slot_id)
                    scores.setdefault(slot_id, 0.0)
                    continue
                # Combine with retrieval score if both available
                if slot_id in scores:
                    scores[slot_id] = (scores[slot_id] + score) / 2
                else:
                    scores[slot_id] = score

        return scores, unchecked

    def _retrieval_scores(self, puzzle, solution, retrieval_results=None):
        """Score answers by checking if they appear in retrieval results.

        A high retrieval score means the answer is commonly associated
        with similar clues in the database.
        """
        scores = {}

        for slot_id, answer in solution.items():
            slot = puzzle.slots.get(slot_id)
            if not slot:
                continue

            # Reuse the solver's retrieval results when available,
            # instead of searching FAISS again for every clue.
            if retrieval_results and slot_id in retrieval_results:
                results = retrieval_results[slot_id]
            else:
                results = self.retriever.get_candidates(
                    clue=slot.clue,
                    answer_length=len(answer),
                    top_k=50,
                )

            # Check if answer is in results and at what rank
            scores[slot_id] = 0.0
            for i, r in enumerate(results):
                if r["answer"] == answer:
                    # Score based on rank (1st = 1.0, 50th = 0.02)
                    scores[slot_id] = max(1.0 - (i * 0.02), 0.1)
                    break

        return scores

    def _record_fatal(self, stop, lock, message):
        """Remember the first whole-run error and stop remaining checks."""
        with lock:
            if not self.last_error:
                self.last_error = message
        stop.set()

    def _llm_scores(self, puzzle, solution, max_workers):
        """Score answers by asking Claude to judge clue-answer compatibility.

        Returns a dict of slot_id to a score in [0, 1], or None when the
        answer couldn't be checked.
        """
        scores = {}
        stop = threading.Event()
        lock = threading.Lock()

        def score_one(slot_id, clue, answer):
            # After a whole-run error (bad key, no credits), skip the rest.
            if stop.is_set():
                return slot_id, None

            prompt = f"""You are a crossword puzzle judge. Rate how well this answer fits the clue.

Clue: "{clue}"
Answer: {answer} ({len(answer)} letters)

Rate the fit from 0.0 to 1.0:
- 1.0 = perfect, this is definitely the correct answer
- 0.7 = good, this is a plausible answer
- 0.3 = weak, this could work but seems unlikely
- 0.0 = wrong, this answer does not fit the clue at all

Respond with ONLY a number between 0.0 and 1.0, nothing else."""

            try:
                response = self.llm.client.messages.create(
                    model=self.llm.model,
                    max_tokens=10,
                    temperature=0,
                    messages=[{"role": "user", "content": prompt}],
                )
            except anthropic.AuthenticationError:
                self._record_fatal(stop, lock, "Anthropic API key was rejected")
                return slot_id, None
            except anthropic.PermissionDeniedError as e:
                self._record_fatal(stop, lock, f"API key lacks access: {e}")
                return slot_id, None
            except anthropic.NotFoundError:
                self._record_fatal(stop, lock, f"model '{self.llm.model}' was not found")
                return slot_id, None
            except anthropic.BadRequestError as e:
                if "credit" in str(e).lower():
                    self._record_fatal(stop, lock, "Anthropic account is out of credits")
                return slot_id, None
            except anthropic.APIError:
                # Rate limit, timeout or server error after the SDK's retries
                return slot_id, None

            text = "".join(
                block.text for block in response.content
                if getattr(block, "type", "") == "text"
            )
            match = _SCORE_RE.search(text)
            if not match:
                return slot_id, None
            try:
                score = float(match.group())
            except ValueError:
                return slot_id, None
            return slot_id, min(max(score, 0.0), 1.0)

        # Run in parallel
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {}
            for slot_id, answer in solution.items():
                slot = puzzle.slots.get(slot_id)
                if not slot:
                    continue
                future = executor.submit(score_one, slot_id, slot.clue, answer)
                futures[future] = slot_id

            for future in as_completed(futures):
                try:
                    slot_id, score = future.result()
                    scores[slot_id] = score
                except Exception as e:
                    print(f"  Verification error for {futures[future]}: {e}")
                    scores[futures[future]] = None

        return scores

    def get_flagged_details(self, puzzle, solution, verify_result):
        """Get detailed information about flagged answers.

        Returns list of dicts with slot_id, clue, answer, score,
        and expected answer (if available).
        """
        details = []
        for slot_id in verify_result["flagged"]:
            slot = puzzle.slots.get(slot_id)
            if not slot:
                continue
            details.append({
                "slot_id": slot_id,
                "clue": slot.clue,
                "answer": solution.get(slot_id, ""),
                "expected": slot.answer or "",
                "score": verify_result["scores"].get(slot_id, 0),
                "actually_wrong": slot.answer and solution.get(slot_id) != slot.answer,
            })
        return details
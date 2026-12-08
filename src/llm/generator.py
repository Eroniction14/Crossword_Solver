"""
LLM candidate generator using Claude API.

Generates crossword answer candidates by prompting Claude with clue text
and length constraints. Supports parallel batch requests via ThreadPoolExecutor.

Error handling:
- Problems that will affect every call (invalid API key, no credits,
  wrong model name) raise LLMFatalError, which stops the solve so the
  CLI and the web UI show the real reason instead of silently solving
  with retrieval only.
- Temporary problems (rate limits, timeouts, server errors) are retried
  by the SDK; if a single clue still fails, it gets no LLM candidates
  and the solve continues.
"""

import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dotenv import load_dotenv
import anthropic


class LLMFatalError(RuntimeError):
    """An API error that will fail every request, so solving should stop."""


class LLMGenerator:
    """Claude-based crossword answer candidate generator.

    Sends clue text and length constraints to Claude and parses
    the response into ranked candidate answers. Supports both
    single and parallel batch requests.

    Args:
        api_key: Anthropic API key. Reads from .env if not provided.
        model: Claude model identifier.
        max_workers: Maximum concurrent API calls for batch requests.
        temperature: Sampling temperature (0 = deterministic).
        max_tokens: Maximum response tokens per API call.
        max_retries: SDK retries (with backoff) for rate limits,
            timeouts, and server errors.
    """

    def __init__(self, api_key: str = None, model: str = "claude-sonnet-4-6",
                 max_workers: int = 10, temperature: float = 0,
                 max_tokens: int = 300, max_retries: int = 5):
        load_dotenv()
        key = api_key or os.getenv("ANTHROPIC_API_KEY")
        if not key:
            raise ValueError(
                "No API key found. Set ANTHROPIC_API_KEY in your .env file."
            )

        self.client = anthropic.Anthropic(api_key=key, max_retries=max_retries)
        self.model = model
        self.max_workers = max_workers
        self.temperature = temperature
        self.max_tokens = max_tokens

    def get_candidates(self, clue: str, answer_length: int,
                       known_letters: dict = None,
                       num_candidates: int = 10) -> list:
        """Generate ranked answer candidates for a single clue.

        Args:
            clue: The crossword clue text.
            answer_length: Required number of letters.
            known_letters: Optional dict mapping position -> letter for
                          crossing constraints (e.g., {0: 'A', 3: 'E'}).
            num_candidates: Number of candidates to request.

        Returns:
            List of dicts with 'answer', 'score', 'clue', and 'answer_length'.

        Raises:
            LLMFatalError: for errors that would fail every request.
        """
        prompt = self._build_prompt(clue, answer_length, known_letters,
                                     num_candidates)
        try:
            response = self.client.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                temperature=self.temperature,
                messages=[{"role": "user", "content": prompt}],
            )
        except anthropic.AuthenticationError as e:
            raise LLMFatalError(
                "Anthropic API key was rejected. Check ANTHROPIC_API_KEY in your .env file."
            ) from e
        except anthropic.PermissionDeniedError as e:
            raise LLMFatalError(
                f"Anthropic API key doesn't have access to this request: {e}"
            ) from e
        except anthropic.NotFoundError as e:
            raise LLMFatalError(
                f"Model '{self.model}' was not found. Check llm.model in config/default.yaml."
            ) from e
        except anthropic.BadRequestError as e:
            if "credit" in str(e).lower():
                raise LLMFatalError(
                    "Your Anthropic account is out of credits. Add credits under "
                    "Settings > Billing at console.anthropic.com."
                ) from e
            print(f"  LLM bad request for clue '{clue}': {e}")
            return []
        except anthropic.APIError as e:
            # Rate limits, timeouts and server errors that survived the SDK's
            # retries: skip this clue and let the solve continue.
            print(f"  LLM error for clue '{clue}': {e}")
            return []

        text = "".join(
            block.text for block in response.content
            if getattr(block, "type", "") == "text"
        )
        return self._parse_response(text, answer_length)

    def get_candidates_batch(self, requests: list, callback=None) -> dict:
        """Generate candidates for multiple clues in parallel.

        Fires all API calls simultaneously using ThreadPoolExecutor,
        reducing total wall time from N * latency to ~1 * latency.

        Args:
            requests: List of dicts, each with 'slot_id', 'clue',
                     'answer_length', and optional 'known_letters'.
            callback: Optional function(slot_id, candidates) called
                     after each clue completes.

        Returns:
            Dict mapping slot_id to list of candidate dicts.

        Raises:
            LLMFatalError: if any request hits an error that would fail
                every request. Remaining queued requests are cancelled.
        """
        results = {}

        def process_one(req):
            slot_id = req["slot_id"]
            candidates = self.get_candidates(
                clue=req["clue"],
                answer_length=req["answer_length"],
                known_letters=req.get("known_letters"),
                num_candidates=req.get("num_candidates", 10),
            )
            return slot_id, candidates

        executor = ThreadPoolExecutor(max_workers=self.max_workers)
        try:
            futures = {
                executor.submit(process_one, req): req["slot_id"]
                for req in requests
            }

            for future in as_completed(futures):
                slot_id = futures[future]
                try:
                    sid, candidates = future.result()
                except LLMFatalError:
                    raise
                except Exception as e:
                    print(f"  LLM batch error for {slot_id}: {e}")
                    results[slot_id] = []
                    continue

                results[sid] = candidates
                if callback:
                    callback(sid, candidates)
        finally:
            # On a fatal error, don't start the queued requests.
            executor.shutdown(wait=False, cancel_futures=True)

        return results

    def _build_prompt(self, clue, answer_length, known_letters=None,
                       num_candidates=10):
        """Build the Claude prompt with clue, length, and optional letter hints."""
        pattern_line = ""
        if known_letters:
            pattern = "".join(
                known_letters[i].upper() if i in known_letters else "_"
                for i in range(answer_length)
            )
            # These letters come from the current crossing answers, which can
            # themselves be wrong, so they are presented as strong hints.
            pattern_line = (
                f"\nLetters from crossing answers: {pattern}"
                f"\n(These are usually right, but a few may be wrong. "
                f"Prefer answers that fit them.)"
            )

        return f"""You are a crossword puzzle expert. Given a crossword clue, provide the most likely answers.

Clue: "{clue}"
Answer length: {answer_length} letters{pattern_line}

List your top {num_candidates} answers, one per line, in order of confidence.
Each line should be ONLY the answer in uppercase letters, nothing else.
Every answer MUST be exactly {answer_length} letters long.

Answers:"""

    def _parse_response(self, text, answer_length):
        """Parse Claude's text response into a ranked list of candidate dicts.

        Scores follow each answer's rank among the valid, unique answers,
        so a skipped line (wrong length, a preamble, a duplicate) doesn't
        lower the score of the answers after it.
        """
        candidates = []
        seen = set()

        for line in text.strip().split("\n"):
            # Strip numbering, punctuation, whitespace
            cleaned = re.sub(r'^[\d\.\-\)\s]+', '', line).strip().upper()
            cleaned = re.sub(r'[^A-Z]', '', cleaned)

            if len(cleaned) != answer_length or cleaned in seen:
                continue
            seen.add(cleaned)

            rank = len(candidates)
            candidates.append({
                "answer": cleaned,
                "score": max(1.0 - (rank * 0.08), 0.1),
                "clue": f"[LLM] {cleaned}",
                "answer_length": answer_length,
            })

        return candidates
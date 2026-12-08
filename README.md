# Crossword Solving Agent

An AI crossword solver that combines FAISS retrieval over 1M historical clue-answer pairs, Claude for clues the dataset can't answer, and loopy belief propagation to make crossing answers agree. It streams its reasoning live to a React UI as it solves.

## Results

The answer key is used only to score the final grid, never during solving: the solver decides which slots to re-query and when to stop using only crossing conflicts and its own confidence.

| Puzzle | Size | Words | Letters | Passes | Time |
|---|---|---|---|---|---|
| NYT Daily, May 11, 2026 (Monday) | 15×15 | 76/76 | 100% | 2 | 28.5s |
| NYT Mini, May 7, 2026 | 5×5 | 10/10 | 100% | 1 | 3.9s |
| NYT Mini, May 12, 2026 | 5×5 | 10/10 | 100% | 2 | 6.3s |
| NYT Mini, May 13, 2026 (Wednesday) | 5×5 | 10/10 | 100% | 1 | 4.2s |

On the Monday puzzle, pass 1 reached 97.4% of words with 7 crossing conflicts. Pass 2 re-queried only the 9 slots involved in those conflicts, giving Claude the crossing letters as a pattern, and resolved all of them.

See [Limitations](#limitations) for what these results do and don't show.

## How It Works

The solver runs in three stages:

1. **Guess.** Each clue gets candidate answers from FAISS retrieval over 1M clue-answer pairs, from Claude, or from both.
2. **Reconcile.** Loopy belief propagation passes letter-level constraints between crossing slots until the grid settles on the most consistent set of answers.
3. **Fix.** Slots that still conflict, or that the solver isn't confident about, are re-queried with their crossing letters as a pattern, and belief propagation runs again. A final local search swaps answers to clear any remaining conflicts.

```
┌───────────────────────────────────────────────────┐
│                  Crossword Agent                  │
│  (Clue classification, strategy selection)        │
├──────────────┬──────────────┬─────────────────────┤
│   FAISS      │   Claude     │   Belief            │
│   Retrieval  │   LLM        │   Propagation       │
│   (1M clues) │   (parallel) │   (constraint sat.) │
├──────────────┴──────────────┴─────────────────────┤
│              Semantic Verification                │
│  (Retrieval + LLM scoring of answers)             │
└───────────────────────────────────────────────────┘
```

### 1. Clue Classification

The agent classifies each clue and picks where its candidates come from:

- **fill_in_blank**, e.g. "A-___ (top-quality)": Claude first
- **long_phrase**, 11+ letters: Claude first
- **abbreviation**, e.g. clues marked "Abbr.": retrieval only
- **foreign**, e.g. "French for...": both sources
- **wordplay**, e.g. clues ending in "?": both sources
- **trivia**, e.g. "Capital of...": both sources
- **definition**, standard clues: retrieval only for 5 letters or fewer, otherwise both

Any retrieval-only clue whose top FAISS match scores below 0.85 is upgraded to use Claude as well.

### 2. Candidate Generation

- **FAISS retrieval:** the clue is embedded with a sentence-transformer (all-MiniLM-L6-v2) and matched by cosine similarity against 1M clue-answer pairs, filtered to the slot's length.
- **Claude:** prompted with the clue and answer length, returning up to 10 candidates. All Claude calls in a pass run in parallel (10 threads by default).
- Candidates from both sources are merged, with a small boost to Claude's scores.

### 3. Belief Propagation

- Each slot starts with beliefs over its candidates, from the retrieval and Claude scores.
- Crossing slots exchange messages about which letters they expect at each shared cell.
- After a fixed number of iterations (15 by default, with damping), each slot takes its highest-belief candidate.

### 4. Multi-Pass Re-querying

If any crossings conflict, or any slot's confidence is below 0.5:

- Those slots are marked weak.
- Each weak slot's known letters are taken from its crossing answers.
- Claude is re-queried with the pattern, for example "8 letters, pattern: _W_N_O_T".
- Belief propagation re-runs with the expanded candidate lists.

Solving stops when there are no conflicts and every slot is confident, or after `max_passes` passes.

### 5. Semantic Verification

After solving, each answer is checked against its clue using retrieval and Claude, and answers with low scores are flagged in the log.

## Setup

### Prerequisites

- Python 3.10+ (developed and tested on 3.13)
- Node.js 18+ for the web UI
- An Anthropic API key with credits, from [console.anthropic.com](https://console.anthropic.com)
- About 8 GB of RAM for the active 1M-clue index

### Installation

```bash
# Clone the repository
git clone https://github.com/Eroniction14/Crossword_Solver.git
cd Crossword_Solver

# Create and activate a virtual environment
python -m venv venv
venv\Scripts\activate        # Windows
source venv/bin/activate     # macOS/Linux

# Install dependencies (requirements-lock.txt pins the exact tested versions)
pip install -r requirements-lock.txt

# Add your API key
echo ANTHROPIC_API_KEY=your-key-here > .env
```

On Windows, if your C: drive is short on space, point the Hugging Face cache somewhere else before downloading. The dataset alone is millions of records:

```powershell
setx HF_HOME "E:\hf-cache"
$env:HF_HOME = "E:\hf-cache"
```

Then download the model and data and build the index:

```bash
python scripts/download_model.py     # sentence-transformer → models/sentence_transformer
python scripts/download_data.py      # CrosswordQA → data/raw
python scripts/preprocess_data.py    # cleaning and dedup → data/processed
python scripts/build_index.py     # 1M FAISS index → data/indexes/v2 (~25 min on CPU)
```

> **Known setup gap:** `scripts/build_index.py` reads `data/indexes/v1/metadata.json`,
> which the current pipeline no longer creates. Building the index from a fresh clone
> will fail at that step until the script is switched to read `data/processed/` instead.

### Running the Solver (CLI)

```bash
python scripts/solve.py    # solve one puzzle with the full reasoning log
python scripts/batch_test.py     # solve every puzzle in puzzles/ and print a results table
```

Each solve saves a JSON result to `results/evaluations/`, with per-clue answers, sources, and confidence.

### Running the Web UI

```bash
# Terminal 1: start the backend
python server.py

# Terminal 2: start the frontend
cd crossword-ui
npm install
npm start
```

Open `http://localhost:3000`. You can pick a puzzle from `puzzles/` or upload a `.puz` or `.json` file, then watch the agent's reasoning and the grid fill in live.

For a single-server setup, run `npm run build` in `crossword-ui/`. `server.py` then serves the built UI at `http://localhost:5000`.

The server binds to `127.0.0.1` by default. Don't expose it on a network without adding authentication: every solve spends your Anthropic API credits.

## Configuration

All settings are in `config/default.yaml`:

```yaml
retrieval:
  index_dir: "data/indexes/v2"          # active 1M-clue index
  model_name: "models/sentence_transformer"
  top_k: 50                             # candidates retrieved per clue
  confidence_threshold: 0.85            # below this, retrieval-only clues also query Claude

llm:
  model: "claude-sonnet-4-6"
  temperature: 0
  max_tokens: 300
  num_candidates: 10                    # answers requested per clue
  max_workers: 10                       # parallel API calls

solver:
  max_passes: 3
  bp_max_iterations: 15
  bp_damping: 0.5
  local_search_steps: 50

server:
  host: "127.0.0.1"
  port: 5000
```

## Project Structure

```
Crossword_Solver/
├── config/
│   ├── __init__.py              # Config loader
│   └── default.yaml             # All settings
├── src/
│   ├── data/
│   │   ├── download.py          # Hugging Face dataset download
│   │   └── preprocess.py        # Clue and answer cleaning
│   ├── retrieval/
│   │   ├── encoder.py           # Sentence-transformer embeddings
│   │   ├── index.py             # FAISS index wrapper
│   │   └── retriever.py         # Retrieval interface
│   ├── llm/
│   │   ├── generator.py         # Parallel Claude candidate generation
│   │   └── verifier.py          # Semantic verification of final answers
│   ├── solver/
│   │   ├── agent.py             # Solving agent: classification, passes, stopping
│   │   ├── belief_propagation.py
│   │   ├── puzzle.py            # Data structures
│   │   ├── grid_analyzer.py     # Slot and crossing detection
│   │   ├── json_loader.py       # JSON puzzle parser
│   │   ├── puz_loader.py        # .puz file parser
│   │   └── loader.py            # Format detection
│   └── results.py               # Saves solve results and prints summaries
├── scripts/
│   ├── download_model.py        # Setup: sentence-transformer model
│   ├── download_data.py         # Setup: CrosswordQA dataset
│   ├── preprocess_data.py       # Setup: cleaning and dedup
│   ├── build_index.py           # Setup: 1M-clue FAISS index
│   ├── solve.py                 # Solve one puzzle with the full log
│   └── batch_test.py            # Solve every puzzle and print a results table
├── data/                        # Dataset and indexes (not in git)
├── models/                      # Local model files (not in git)
├── puzzles/                     # Puzzle files
├── results/evaluations/         # Saved solve results (not in git)
├── tests/                       # Unit tests
├── crossword-ui/                # React web app
│   └── src/
│       ├── CrosswordAgentUI.js  # Main UI and solve stream handling
│       └── components/          # Grid, clue panel, log, puzzle selector, stats
├── docs/api.md                  # Server API reference
└── server.py                    # Flask API with SSE streaming
```

## Testing

```bash
python -m pytest tests/ -v
```

The 41 tests cover preprocessing, puzzle structures, grid analysis, puzzle loading, belief propagation, and answer verification. `tests/test_agent.py` runs the full solve loop with fake retrieval and a fake Claude, so it needs no API key, index, or model. It checks stopping, crossing-letter re-queries, fatal API errors, and that the answer key never influences solving.

## Limitations

- **Small evaluation set.** The results above cover one Monday 15×15 and three 5×5 minis. Monday is the easiest weekday, and accuracy on Thursday-to-Saturday puzzles, with heavier wordplay, hasn't been measured yet.
- **Possible training-data overlap.** If a puzzle appears in Claude's training data, part of its accuracy may come from recall rather than solving. Puzzles published after the model's training cutoff give the cleanest test.
- **Short clues can miss Claude.** Short definition clues go to retrieval only unless FAISS's top match scores below 0.85. When FAISS is confident about a stale answer, a newer name like a recent company or product may never be proposed. In an earlier run, the May 13 mini failed this way on two clues.
- **Overconfident beliefs.** Belief propagation often assigns near-1.0 confidence even to wrong answers when they fit their crossings, so conflicts do most of the work of finding mistakes.
- **Re-query hints can include wrong letters.** Crossing-letter patterns are taken from neighboring answers even when those answers are themselves uncertain.

## Technologies

- **Python 3.13** for the solver
- **FAISS** for vector similarity search
- **Sentence-Transformers** (all-MiniLM-L6-v2) for clue embeddings
- **Anthropic Claude API** for candidate generation, re-queries, and verification
- **NumPy** for belief propagation
- **Flask** for the API server with server-sent events
- **React** for the live solving UI

## Dataset

CrosswordQA from Hugging Face (`albertxu/CrosswordQA`):

- 6.4M+ clue-answer pairs from historical crosswords
- 5.9M unique records after cleaning and deduplication
- A 1M-record subset is used for the active FAISS index

## References

- Berkeley Crossword Solver: [arxiv.org/abs/2205.09665](https://arxiv.org/abs/2205.09665)
- CrosswordQA dataset: [huggingface.co/datasets/albertxu/CrosswordQA](https://huggingface.co/datasets/albertxu/CrosswordQA)
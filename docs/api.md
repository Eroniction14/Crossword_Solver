# API Documentation

## Base URL

```
http://localhost:5000/api
```

The server binds to `127.0.0.1` by default and allows cross-origin requests only from the React dev server (`http://localhost:3000` and `http://127.0.0.1:3000`). There is no authentication, and every solve spends Anthropic API credits, so don't expose it on a network as-is.

Errors from any endpoint are returned as JSON with an `error` field and a 4xx status:

```json
{ "error": "Puzzle not found" }
```

## Endpoints

### GET /api/health

Check that the server is up and see which index and model it loaded.

**Response:**
```json
{
  "status": "ok",
  "index_size": 1000000,
  "model": "claude-sonnet-4-6"
}
```

### GET /api/puzzles

List the `.json` and `.puz` puzzle files in the `puzzles/` directory. Files that can't be read are skipped.

**Response:**
```json
[
  {
    "filename": "nyt_daily_2026_05_11.json",
    "title": "NYT Daily - May 11, 2026 (Monday)",
    "rows": 15,
    "cols": 15
  },
  {
    "filename": "nyt_mini_2026_05_07.json",
    "title": "NYT Mini - May 7, 2026",
    "rows": 5,
    "cols": 5
  }
]
```

### GET /api/puzzle/:filename

Load a specific puzzle file with full grid and clue data.

**Parameters:**
- `filename`: name of a file in `puzzles/`, for example `nyt_daily_2026_05_11.json`. It must end in `.json` or `.puz` and can't contain path separators or `..`.

**Response:**
```json
{
  "title": "NYT Daily - May 11, 2026 (Monday)",
  "rows": 15,
  "cols": 15,
  "grid": [["#", ".", ".", ...], ...],
  "slots": {
    "1-across": {
      "number": 1,
      "direction": "across",
      "clue": "___ Spiegel (German magazine)",
      "length": 3,
      "cells": [[0, 0], [0, 1], [0, 2]],
      "answer": "DER"
    }
  },
  "crossings": 188
}
```

**Errors:**

| Status | When |
|---|---|
| 400 | The filename is invalid, or the file can't be parsed |
| 404 | No puzzle with that filename |

### GET /api/solve/:filename

Solve a puzzle and stream the agent's reasoning as Server-Sent Events (SSE).

**Parameters:**
- `filename`: name of a file in `puzzles/`, with the same rules as above.

If the filename is invalid or the puzzle can't be loaded, the server responds with a normal JSON error (400 or 404) instead of opening a stream.

**Response:** an SSE stream of events:

```
data: {"type": "think", "message": "Analyzing puzzle..."}

data: {"type": "slot_done", "slot_id": "1-across", "answer": "DER", "source": "retrieval"}

data: {"type": "slot_confident", "slot_id": "1-across", "answer": "DER"}

data: {"type": "slot_correction", "slot_id": "30-across", "old_answer": "GEESE", "answer": "POACH"}

data: {"type": "final", "solution": {...}, "metrics": {...}, "passes_used": 2, "elapsed": 30.5, "analyses": {...}}
```

**Event types:**

| Type | Description | Fields |
|---|---|---|
| `think` | Agent reasoning | `message` |
| `action` | Action being taken | `message` |
| `result` | Completed result | `message` |
| `decision` | Strategic decision | `message` |
| `slot_done` | Answer placed | `slot_id`, `answer`, `source` |
| `slot_confident` | Answer confirmed | `slot_id`, `answer` |
| `slot_correction` | BP changed answer | `slot_id`, `old_answer`, `answer` |
| `error` | The solve failed or stalled | `message` |
| `final` | Complete solution | `solution`, `metrics`, `passes_used`, `elapsed`, `analyses` |

A stream ends after either a `final` event or an `error` event. An `error` event is sent when:

- the solver raises an exception, for example an `LLMFatalError` because the API key was rejected, the account is out of credits, or the model name is wrong. The message says which.
- no new event arrives for 300 seconds.

Clients should close the `EventSource` on `final` or `error`. Otherwise the browser reconnects automatically, which starts a second solve.

**Final event metrics:**
```json
{
  "word_accuracy": 1.0,
  "letter_accuracy": 1.0,
  "correct_words": 76,
  "total_words": 76,
  "perfect": true,
  "conflicts": 0
}
```

Accuracy metrics compare the final grid with the puzzle's answer key. The key is used only for this scoring, never during solving.

### POST /api/upload

Upload a `.puz` or `.json` puzzle file.

**Request:** multipart form data with a `file` field.

- The filename is sanitized, and it must end in `.json` or `.puz`.
- Files over 5 MB are rejected with status 413.
- The file is parsed before it's saved. If parsing fails, nothing is written, and an existing puzzle with the same name is left untouched. If parsing succeeds, it replaces any existing puzzle with that name.

**Response (success):**
```json
{
  "filename": "my_puzzle.json",
  "title": "My Custom Puzzle",
  "rows": 15,
  "cols": 15,
  "slots": 76
}
```

**Response (error, status 400):**
```json
{
  "error": "Failed to parse: Invalid grid format"
}
```

## Puzzle JSON Format

To create a puzzle manually, use this format:

```json
{
  "title": "My Puzzle",
  "author": "Author Name",
  "grid": [
    ["#", "#", ".", ".", "."],
    ["#", ".", ".", ".", "."],
    [".", ".", ".", ".", "."],
    [".", ".", ".", ".", "#"],
    [".", ".", ".", "#", "#"]
  ],
  "clues": {
    "across": {
      "1": "First across clue",
      "5": "Second across clue"
    },
    "down": {
      "1": "First down clue",
      "2": "Second down clue"
    }
  },
  "answers": {
    "across": {
      "1": "ANS",
      "5": "REPLY"
    },
    "down": {
      "1": "ARROW",
      "2": "NERVE"
    }
  }
}
```

**Grid format:**
- `"#"`: black cell
- `"."`: empty white cell

**Clue numbering:**
Clue numbers must match standard crossword numbering, where each number marks a cell that starts an across or down slot.

**Answers (optional):**
Used only to score the final grid. The solver never reads them while solving, so including them doesn't change its answers. Without them, the accuracy metrics have nothing to compare against.
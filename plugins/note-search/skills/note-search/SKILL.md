---
name: note-search
description: "Find the note that answers a question in a folder of Markdown notes, by meaning rather than keywords, using a local embedding model run by Ollama. Use it first, before grep or opening files, whenever the answer may be in the user's notes: where something is written down, or what they decided, agreed, planned or recorded, even if they do not mention notes or say search."
---

# Note search

Ranks the notes in one folder by how well they answer a question, with a
local embedding model. It finds the note; you read it and answer.

## Needs

- Ollama running on this machine, with the embedding model pulled. The
  default is `qwen3-embedding:8b` (about 4.7 GB). Another model can be
  named with `--model` or `NOTE_SEARCH_MODEL`.
- Python 3.9 or later. No packages.
- The notes folder: the one the user, the invoking skill or the project's
  `CLAUDE.md` names. If none names one, ask once.

If Ollama cannot be reached or lacks the model, the script says so. Tell
the user that line and stop; do not install or pull anything without
their yes.

## Search

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/note_search.py" search <notes-dir> "<question>" -n 5
```

Write the question as the user would ask it, in full; the model was tuned
on questions, not keyword lists. Add `--json` for scores, headings and a
snippet of the best-matching part of each note.

Then read the top notes yourself before answering. The ranking says where
to look, not what is true. Name the note you answered from.

If the top score is low or the top notes do not hold the answer, say so,
and try one rephrased question before saying the notes do not cover it.

## The index keeps itself current

The index lives in `~/.cache/note-search/` (or `NOTE_SEARCH_CACHE`), one
file per notes folder. Before every search the script:

1. Hashes each note and re-embeds only new or changed notes.
2. Drops notes that were deleted.
3. Rebuilds everything only if the model or the chunk settings changed.

So never rebuild by hand after editing notes. The first search on a folder
builds the whole index, which can take minutes; say so before running it.
`index` does the same update without searching, and `status` reports what
the index holds.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/note_search.py" index <notes-dir>
python3 "${CLAUDE_SKILL_DIR}/scripts/note_search.py" status <notes-dir>
```

## How it ranks

Each note is cut at headings once a piece passes 400 characters, and any
piece over 2000 characters is cut again. Each piece is embedded; the
question is embedded with a retrieval instruction in front. A note's score
is its best piece's cosine similarity to the question.

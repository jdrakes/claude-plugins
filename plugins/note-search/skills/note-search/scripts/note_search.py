#!/usr/bin/env python3
"""Search a folder of Markdown notes by meaning, with a local embedding model.

Embeddings come from Ollama's /api/embed endpoint. The index is one file per
notes folder. Before every search the script checks each note's SHA-256
against the index, embeds only new or changed notes and drops deleted ones,
so the index never needs a manual rebuild. It rebuilds in full only when the
model or the chunk settings change.

Search: python3 note_search.py search <notes-dir> "query" [-n 5] [--json]
Update: python3 note_search.py index <notes-dir>
Status: python3 note_search.py status <notes-dir>

Standard library only. Python 3.9 or later.
"""
import argparse
import array
import base64
import fcntl
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_MODEL = "qwen3-embedding:8b"
DEFAULT_HOST = "http://localhost:11434"
QUERY_INSTRUCTION = ("Instruct: Given a search query, retrieve the personal "
                     "note that answers it\nQuery: ")
MIN_CHUNK = 400
MAX_CHUNK = 2000
INDEX_VERSION = 1
SKIP_DIRS = {".git", "node_modules", ".obsidian", ".trash", "__pycache__"}
HEADING = re.compile(r"^#{1,6}\s")


class SearchError(Exception):
    """A failure the user can act on; printed without a traceback."""


# ---------- chunking ----------

def split_long(text, limit=MAX_CHUNK):
    """Cut text into pieces of at most limit characters, at paragraph
    breaks where possible, else at line breaks, else hard."""
    pieces = []
    while len(text) > limit:
        cut = text.rfind("\n\n", 0, limit)
        if cut <= 0:
            cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        pieces.append(text[:cut].strip())
        text = text[cut:].lstrip("\n")
    if text.strip():
        pieces.append(text.strip())
    return [piece for piece in pieces if piece]


def chunk_note(text, min_chunk=MIN_CHUNK, max_chunk=MAX_CHUNK):
    """Split a note at headings once the current chunk is over min_chunk
    characters, then cut any chunk over max_chunk."""
    chunks, current = [], []
    for line in text.splitlines():
        if HEADING.match(line) and len("\n".join(current).strip()) > min_chunk:
            chunks.append("\n".join(current).strip())
            current = []
        current.append(line)
    if "\n".join(current).strip():
        chunks.append("\n".join(current).strip())
    result = []
    for chunk in chunks:
        result.extend(split_long(chunk, max_chunk))
    return result


def chunk_heading(chunk):
    """The first heading line in a chunk, without its #s, or ''."""
    for line in chunk.splitlines():
        if HEADING.match(line):
            return line.lstrip("#").strip()
    return ""


# ---------- vectors ----------

def normalize(vector):
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector]


def pack(vector):
    return base64.b64encode(array.array("f", vector).tobytes()).decode("ascii")


def unpack(text):
    values = array.array("f")
    values.frombytes(base64.b64decode(text))
    return values


def dot(left, right):
    return sum(a * b for a, b in zip(left, right))


# ---------- embedding ----------

class OllamaEmbedder:
    def __init__(self, model=DEFAULT_MODEL, host=DEFAULT_HOST, batch=16):
        self.model, self.host, self.batch = model, host.rstrip("/"), batch

    def embed(self, texts):
        vectors = []
        for start in range(0, len(texts), self.batch):
            vectors.extend(self._post(texts[start:start + self.batch]))
        return [normalize(vector) for vector in vectors]

    def _post(self, texts):
        body = json.dumps({"model": self.model, "input": texts}).encode()
        request = urllib.request.Request(
            f"{self.host}/api/embed", data=body,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=600) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace")[:300]
            if error.code == 404:
                raise SearchError(
                    f"Ollama has no model {self.model}. Pull it with: "
                    f"ollama pull {self.model}") from None
            raise SearchError(f"Ollama returned {error.code}: {detail}") from None
        except (urllib.error.URLError, ConnectionError, TimeoutError) as error:
            raise SearchError(
                f"Cannot reach Ollama at {self.host} ({error}). Start Ollama "
                "and try again.") from None
        embeddings = payload.get("embeddings")
        if not embeddings or len(embeddings) != len(texts):
            raise SearchError("Ollama returned no embeddings for the request.")
        return embeddings


# ---------- index ----------

def default_index_path(notes_dir):
    base = os.environ.get("NOTE_SEARCH_CACHE") or os.path.join(
        os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
        "note-search")
    resolved = str(Path(notes_dir).resolve())
    digest = hashlib.sha256(resolved.encode()).hexdigest()[:12]
    return Path(base) / f"{Path(resolved).name}-{digest}.json"


def list_notes(notes_dir):
    """Relative paths of every .md file under notes_dir, sorted."""
    root = Path(notes_dir)
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS)
        for filename in filenames:
            if filename.lower().endswith(".md"):
                found.append(
                    (Path(dirpath) / filename).relative_to(root).as_posix())
    return sorted(found)


def settings(model):
    return {"index_version": INDEX_VERSION, "model": model,
            "min_chunk": MIN_CHUNK, "max_chunk": MAX_CHUNK}


def load_index(path, model):
    """The saved index, or an empty one if missing, unreadable, or built
    with other settings (a full rebuild)."""
    empty = {"settings": settings(model), "notes": {}}
    try:
        with open(path) as handle:
            index = json.load(handle)
    except (OSError, ValueError):
        return empty, "new"
    if index.get("settings") != settings(model):
        return empty, "settings changed"
    return index, "loaded"


def save_index(path, index):
    """Write to a temporary file of this run's own, then swap it in, so a
    reader or another save never sees a half-written index."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=path.name,
                                     suffix=".tmp", delete=False) as handle:
        json.dump(index, handle)
    os.replace(handle.name, path)


def refresh(notes_dir, index, embedder):
    """Bring the index in line with the folder. Returns counts of added,
    changed, removed and unchanged notes."""
    root = Path(notes_dir)
    current = list_notes(root)
    notes = index["notes"]
    counts = {"added": 0, "changed": 0, "removed": 0, "unchanged": 0}
    for relative in [name for name in notes if name not in set(current)]:
        del notes[relative]
        counts["removed"] += 1
    pending = []
    for relative in current:
        data = (root / relative).read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        entry = notes.get(relative)
        if entry and entry["sha256"] == digest:
            counts["unchanged"] += 1
            continue
        counts["changed" if entry else "added"] += 1
        text = data.decode("utf-8", "replace")
        pending.append((relative, digest, chunk_note(text) or [relative]))
    texts = [chunk for _, _, chunks in pending for chunk in chunks]
    vectors = embedder.embed(texts) if texts else []
    position = 0
    for relative, digest, chunks in pending:
        notes[relative] = {"sha256": digest, "chunks": [
            {"heading": chunk_heading(chunk), "text": chunk[:300],
             "vector": pack(vectors[position + offset])}
            for offset, chunk in enumerate(chunks)]}
        position += len(chunks)
    return counts


def update(notes_dir, index_path, embedder):
    """Load, refresh and save under a lock on the index, so a second run
    waits for the first and then finds its work already done."""
    lock_path = Path(str(index_path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        index, state = load_index(index_path, embedder.model)
        counts = refresh(notes_dir, index, embedder)
        if state != "loaded" or counts["added"] or counts["changed"] or counts["removed"]:
            save_index(index_path, index)
    return index, state, counts


# ---------- search ----------

def rank(index, query_vector, limit):
    """Notes ranked by their best chunk's cosine similarity to the query."""
    results = []
    for relative, entry in index["notes"].items():
        best, best_chunk = -2.0, None
        for chunk in entry["chunks"]:
            score = dot(query_vector, unpack(chunk["vector"]))
            if score > best:
                best, best_chunk = score, chunk
        if best_chunk is not None:
            results.append({"path": relative, "score": round(best, 4),
                            "heading": best_chunk["heading"],
                            "snippet": best_chunk["text"]})
    results.sort(key=lambda result: result["score"], reverse=True)
    return results[:limit]


def search(notes_dir, query, limit, index_path, embedder):
    index, state, counts = update(notes_dir, index_path, embedder)
    query_vector = embedder.embed([QUERY_INSTRUCTION + query])[0]
    return rank(index, query_vector, limit), state, counts


# ---------- command line ----------

def describe(state, counts):
    parts = [f"{counts[key]} {key}" for key in ("added", "changed", "removed")
             if counts[key]]
    prefix = {"new": "built a new index",
              "settings changed": "rebuilt the index (model or chunk settings changed)",
              "loaded": "index up to date"}[state]
    return prefix + (f": {', '.join(parts)}" if parts and state == "loaded" else "")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["search", "index", "status"])
    parser.add_argument("notes_dir")
    parser.add_argument("query", nargs="?")
    parser.add_argument("-n", "--limit", type=int, default=5)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--model", default=os.environ.get("NOTE_SEARCH_MODEL", DEFAULT_MODEL))
    parser.add_argument("--host", default=os.environ.get("OLLAMA_HOST_URL", DEFAULT_HOST))
    parser.add_argument("--index", help="index file (default: one per notes folder in ~/.cache/note-search)")
    args = parser.parse_args(argv)

    if not Path(args.notes_dir).is_dir():
        print(f"Not a folder: {args.notes_dir}", file=sys.stderr)
        return 2
    index_path = Path(args.index) if args.index else default_index_path(args.notes_dir)
    embedder = OllamaEmbedder(args.model, args.host)
    try:
        if args.command == "status":
            index, state = load_index(index_path, args.model)
            notes = len(list_notes(args.notes_dir))
            print(json.dumps({"index": str(index_path), "state": state,
                              "indexed_notes": len(index["notes"]),
                              "notes_in_folder": notes, "model": args.model}))
            return 0
        if args.command == "index":
            started = time.time()
            _, state, counts = update(args.notes_dir, index_path, embedder)
            print(f"{describe(state, counts)} in {time.time() - started:.1f}s; {index_path}")
            return 0
        if not args.query:
            parser.error("search needs a query")
        started = time.time()
        results, state, counts = search(args.notes_dir, args.query, args.limit,
                                        index_path, embedder)
        elapsed = time.time() - started
    except SearchError as error:
        print(str(error), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"results": results, "index": describe(state, counts),
                          "seconds": round(elapsed, 2)}, indent=2))
    else:
        print(f"# {describe(state, counts)}; {elapsed:.2f}s")
        for number, result in enumerate(results, 1):
            heading = f" > {result['heading']}" if result["heading"] else ""
            print(f"{number}. {result['path']}{heading} ({result['score']:.3f})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

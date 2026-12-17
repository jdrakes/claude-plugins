import hashlib
import importlib.util
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

SCRIPT = (Path(__file__).resolve().parent.parent
          / "skills/note-search/scripts/note_search.py")
spec = importlib.util.spec_from_file_location("note_search", SCRIPT)
ns = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ns)

WORDS = ["coffee", "flight", "seat", "budget", "garden", "taxes"]


class FakeEmbedder:
    """Bag-of-words vectors over a fixed vocabulary; counts calls."""
    def __init__(self, model="fake"):
        self.model = model
        self.embedded = []

    def embed(self, texts):
        self.embedded.extend(texts)
        return [ns.normalize([text.lower().count(word) + 0.01 for word in WORDS])
                for text in texts]


class ChunkTests(unittest.TestCase):
    def test_short_sections_stay_together(self):
        text = "# A\nshort\n## B\nalso short"
        self.assertEqual(ns.chunk_note(text), [text])

    def test_splits_at_heading_after_min(self):
        text = "# A\n" + "x" * 500 + "\n## B\nmore"
        chunks = ns.chunk_note(text)
        self.assertEqual(len(chunks), 2)
        self.assertTrue(chunks[1].startswith("## B"))

    def test_long_chunk_is_cut(self):
        text = "\n\n".join(["y" * 900] * 4)
        chunks = ns.chunk_note(text)
        self.assertTrue(all(len(chunk) <= ns.MAX_CHUNK for chunk in chunks))
        self.assertGreater(len(chunks), 1)

    def test_heading_found(self):
        self.assertEqual(ns.chunk_heading("intro\n## Seats\nx"), "Seats")


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.notes = Path(self.tmp.name) / "notes"
        (self.notes / "travel").mkdir(parents=True)
        (self.notes / ".git").mkdir()
        (self.notes / "travel/seats.md").write_text("# Seats\naisle seat on a short flight")
        (self.notes / "money.md").write_text("# Budget\nmonthly budget and taxes")
        (self.notes / ".git/ignored.md").write_text("flight flight")
        self.index_path = Path(self.tmp.name) / "index.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_search_ranks_best_note_first_and_skips_git(self):
        results, state, counts = ns.search(self.notes, "which seat on a flight", 5,
                                           self.index_path, FakeEmbedder())
        self.assertEqual(state, "new")
        self.assertEqual(counts["added"], 2)
        self.assertEqual(results[0]["path"], "travel/seats.md")
        self.assertNotIn(".git/ignored.md", [r["path"] for r in results])

    def test_only_changed_notes_are_reembedded(self):
        ns.update(self.notes, self.index_path, FakeEmbedder())
        (self.notes / "money.md").write_text("# Budget\ngarden budget")
        embedder = FakeEmbedder()
        _, state, counts = ns.update(self.notes, self.index_path, embedder)
        self.assertEqual(state, "loaded")
        self.assertEqual(counts, {"added": 0, "changed": 1, "removed": 0, "unchanged": 1})
        self.assertEqual(len(embedder.embedded), 1)
        self.assertIn("garden", embedder.embedded[0])

    def test_unchanged_folder_embeds_nothing(self):
        ns.update(self.notes, self.index_path, FakeEmbedder())
        embedder = FakeEmbedder()
        ns.update(self.notes, self.index_path, embedder)
        self.assertEqual(embedder.embedded, [])

    def test_deleted_note_is_dropped(self):
        ns.update(self.notes, self.index_path, FakeEmbedder())
        (self.notes / "money.md").unlink()
        index, _, counts = ns.update(self.notes, self.index_path, FakeEmbedder())
        self.assertEqual(counts["removed"], 1)
        self.assertEqual(list(index["notes"]), ["travel/seats.md"])
        saved = json.loads(self.index_path.read_text())
        self.assertEqual(list(saved["notes"]), ["travel/seats.md"])

    def test_model_change_rebuilds(self):
        ns.update(self.notes, self.index_path, FakeEmbedder("one"))
        embedder = FakeEmbedder("two")
        _, state, counts = ns.update(self.notes, self.index_path, embedder)
        self.assertEqual(state, "settings changed")
        self.assertEqual(counts["added"], 2)

    def test_stored_hash_matches_file(self):
        index, _, _ = ns.update(self.notes, self.index_path, FakeEmbedder())
        data = (self.notes / "money.md").read_bytes()
        self.assertEqual(index["notes"]["money.md"]["sha256"],
                         hashlib.sha256(data).hexdigest())

    def test_cli_reports_unreachable_ollama(self):
        code = ns.main(["search", str(self.notes), "seat", "--host",
                        "http://127.0.0.1:9", "--index", str(self.index_path)])
        self.assertEqual(code, 1)


class BlockingEmbedder(FakeEmbedder):
    """Waits for a signal before it embeds, to hold a run mid-update."""
    def __init__(self, started, release):
        super().__init__()
        self.started = started
        self.release = release

    def embed(self, texts):
        self.started.set()
        self.release.wait(5)
        return super().embed(texts)


class ConcurrentRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.notes = Path(self.tmp.name) / "notes"
        self.notes.mkdir()
        (self.notes / "seats.md").write_text("# Seats\naisle seat on a short flight")
        (self.notes / "money.md").write_text("# Budget\nmonthly budget and taxes")
        self.index_path = Path(self.tmp.name) / "index.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_saves_at_the_same_time_leave_a_whole_index(self):
        index = {"settings": ns.settings("fake"),
                 "notes": {f"note{number}.md": {"sha256": "x" * 64, "chunks": [
                     {"heading": "", "text": "t" * 300, "vector": "v" * 4000}]}
                     for number in range(500)}}
        barrier = threading.Barrier(4)
        errors = []

        def save():
            barrier.wait()
            try:
                ns.save_index(self.index_path, index)
            except OSError as error:
                errors.append(error)

        threads = [threading.Thread(target=save) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(json.loads(self.index_path.read_text()), index)
        leftovers = [path.name for path in self.index_path.parent.iterdir()
                     if path.name not in {"notes", "index.json", "index.json.lock"}]
        self.assertEqual(leftovers, [])

    def test_second_run_waits_and_embeds_nothing(self):
        started, release = threading.Event(), threading.Event()
        first_embedder = BlockingEmbedder(started, release)
        second_embedder = FakeEmbedder()
        second_result = {}

        first = threading.Thread(target=ns.update, args=(
            self.notes, self.index_path, first_embedder))
        second = threading.Thread(target=lambda: second_result.update(zip(
            ("index", "state", "counts"),
            ns.update(self.notes, self.index_path, second_embedder))))
        first.start()
        self.assertTrue(started.wait(5))
        second.start()
        time.sleep(0.3)
        release.set()
        first.join(5)
        second.join(5)
        self.assertEqual(second_embedder.embedded, [])
        self.assertEqual(second_result["state"], "loaded")
        self.assertEqual(second_result["counts"]["unchanged"], 2)


if __name__ == "__main__":
    unittest.main()

from ranobe_translator.book import Block
from ranobe_translator.pipeline import split_streams
from ranobe_translator.translate import Chunk


def _chunks(files: list[str]) -> list[Chunk]:
    return [Chunk(no=i, blocks=[Block(file=f, index=0, kind="p", text="x")]) for i, f in enumerate(files)]


def test_split_on_chapter_starts():
    files = ["c1"] * 5 + ["c2"] * 5 + ["c3"] * 5 + ["c4"] * 5
    parts = split_streams(_chunks(files), 4)
    assert [len(p) for p in parts] == [5, 5, 5, 5]
    assert [p[0].blocks[0].file for p in parts] == ["c1", "c2", "c3", "c4"]


def test_split_keeps_order_and_all_chunks():
    files = ["a"] * 3 + ["b"] * 9 + ["c"] * 2 + ["d"] * 6
    parts = split_streams(_chunks(files), 3)
    flat = [c.no for p in parts for c in p]
    assert flat == list(range(20))
    assert len(parts) == 3


def test_balanced_when_chapters_are_long():
    # Как в томе 1 Death March: главы по 11, 4, 2 и 12 кусков.
    files = ["a"] * 11 + ["b"] * 4 + ["c"] * 2 + ["d"] * 12
    sizes = [len(p) for p in split_streams(_chunks(files), 4)]
    assert sum(sizes) == 29 and len(sizes) == 4
    assert max(sizes) - min(sizes) <= 2


def test_small_volume_fewer_streams():
    assert len(split_streams(_chunks(["a"] * 3), 4)) == 1
    assert len(split_streams(_chunks(["a"] * 7), 4)) == 3
    assert len(split_streams(_chunks(["a"] * 20), 1)) == 1

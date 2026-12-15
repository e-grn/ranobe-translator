from pathlib import Path

from ranobe_translator.config import load_config
from ranobe_translator.cost import spent_usd
from ranobe_translator.store import Store


def test_spent_since_counts_chunks_and_aux(tmp_path: Path):
    cfg = load_config()
    model = cfg["models"]["translate"]
    p = cfg.price(model)
    st = Store(tmp_path / "cache.sqlite")
    st.put_chunk("vol01", 0, "h0", 100, "<<1>> а", model, {"in": 1_000_000, "out": 0, "batch": True})
    st.put_chunk("vol01", 1, "h1", 100, "<<1>> б", model, {"in": 0, "out": 1_000_000})
    st.log_usage("glossary", model, {"in": 1_000_000, "out": 0}, 100)
    rows = st.spent_since("2000-01-01 00:00:00")
    want = p["input"] * p.get("batch_discount", 1.0) + p["output"] + p["input"]
    assert abs(spent_usd(rows, cfg) - want) < 1e-9
    assert st.spent_since("2999-01-01 00:00:00") == []


def test_spent_unknown_model_ignored():
    cfg = load_config()
    assert spent_usd([("no-such-model", 0, 10**6, 10**6, 0)], cfg) == 0.0

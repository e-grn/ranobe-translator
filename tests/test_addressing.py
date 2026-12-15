from pathlib import Path

from ranobe_translator.addressing import Address, Register, split_addr_block


def test_split_addr_block():
    text = ("<<1>> Привет.\n\n<<2>> Пока.\n\n<<ADDR>>\nСато → Зена: вы\n"
            "Зена → Сато: ты | смена: он предложил перейти на «ты»\nмусор")
    body, obs = split_addr_block(text)
    assert body.endswith("Пока.")
    assert obs[0] == {"from": "Сато", "to": "Зена", "form": "вы", "reason": ""}
    assert obs[1]["form"] == "ты" and "перейти" in obs[1]["reason"]


def test_current_respects_since(tmp_path: Path):
    r = Register(path=tmp_path / "a.yaml", items=[
        Address("Сато", "Зена", "вы", since="vol01"),
        Address("Сато", "Зена", "ты", since="vol05"),
    ])
    assert r.get("Сато", "Зена", "vol03").form == "вы"
    assert r.get("Сато", "Зена", "vol05").form == "ты"
    r.save()
    assert Register.load(r.path).get("Сато", "Зена", "vol07").form == "ты"


def test_apply_observed(tmp_path: Path):
    r = Register(path=tmp_path / "a.yaml", items=[
        Address("Сато", "Зена", "вы", since="vol01"),
        Address("Поти", "Сато", "вы", since="vol01", locked=True),
    ])
    ev = r.apply_observed([
        {"from": "Ариса", "to": "Сато", "form": "ты", "reason": ""},
        {"from": "Сато", "to": "Зена", "form": "ты", "reason": ""},
        {"from": "Поти", "to": "Сато", "form": "ты", "reason": "повод"},
        {"from": "Сато", "to": "Зена", "form": "ты", "reason": "предложила без формальностей"},
    ], "vol02", "vol02, кусок 3")
    assert [e["event"] for e in ev] == ["new", "mismatch", "conflict_locked", "change"]
    assert r.get("Сато", "Зена", "vol02").form == "ты"
    assert r.get("Сато", "Зена", "vol01").form == "вы"
    assert r.get("Поти", "Сато", "vol02").form == "вы"

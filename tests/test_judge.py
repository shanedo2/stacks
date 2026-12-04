"""Stage 3 judge: index build, retrieval, the model call and its fallbacks, citation checks.

Runs against a tiny fixture archive written to tmp_path, never the real ~/offline-kb."""
import gzip
import json
import sys
import threading
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import build_judge_index  # noqa: E402

CR = """Magic: The Gathering Comprehensive Rules

These rules are effective as of September 25, 2026.

Contents

1. Game Concepts
7. Additional Rules
9. Casual Variants
Glossary
Credits

1. Game Concepts

100. General

100.1. These Magic rules apply to any Magic game with two or more players. Example: Korvold is a commander.

120. Damage

120.1. Objects can deal damage to creatures, planeswalkers, battles, and players.

701. Keyword Actions

701.14. Fight

701.14a A spell or ability may instruct a creature to fight another creature. Each deals damage equal to its power to the other.

702. Keyword Abilities

702.2. Deathtouch

702.2a Deathtouch is a static ability.

702.2b A creature with toughness greater than 0 that's been dealt damage by a source with deathtouch is destroyed.

702.20. Vigilance

702.20a Vigilance is a static ability.

903. Commander

903.8. A player may cast a commander they own from the command zone. A commander cast from the command zone costs an additional {2} for each previous time the player casting it has cast it from the command zone that game.

903.10a A player who's been dealt 21 or more combat damage by the same commander over the course of the game loses the game.

Glossary

Commander Tax
Informal term for the additional cost to cast a commander from the command zone. See rule 903.8.

Damage
Harm dealt to an object or player. See rule 120.

Credits

Magic: The Gathering Original Game Design: Richard Garfield
"""

CARDS = [
    {"oracle_id": "o-korvold", "name": "Korvold, Fae-Cursed King", "layout": "normal", "mana_cost": "{2}{B}{R}{G}",
     "type_line": "Legendary Creature — Dragon Noble", "oracle_text": "Flying\nWhenever Korvold enters or attacks, sacrifice another permanent.",
     "power": "4", "toughness": "4", "color_identity": ["B", "G", "R"], "legalities": {"commander": "legal"}},
    {"oracle_id": "o-solring", "name": "Sol Ring", "layout": "normal", "mana_cost": "{1}", "type_line": "Artifact",
     "oracle_text": "{T}: Add {C}{C}.", "color_identity": [], "legalities": {"commander": "legal"}},
    {"oracle_id": "o-fight", "name": "Fight", "layout": "normal", "mana_cost": "{1}{G}", "type_line": "Sorcery",
     "oracle_text": "Target creature you control fights target creature.", "color_identity": ["G"], "legalities": {"commander": "legal"}},
    {"oracle_id": "o-wish", "name": "Wish", "layout": "normal", "mana_cost": "{2}{R}", "type_line": "Sorcery",
     "oracle_text": "Make a wish.", "color_identity": ["R"], "legalities": {"commander": "legal"}},
    {"oracle_id": "o-genie", "name": "Genie", "layout": "normal", "mana_cost": "{U}", "type_line": "Creature",
     "oracle_text": "You may wish for a card.", "color_identity": ["U"], "legalities": {"commander": "legal"}},
    {"oracle_id": "o-blue", "name": "Blue, Loyal Raptor", "layout": "normal", "mana_cost": "{U}", "type_line": "Legendary Creature — Dinosaur",
     "oracle_text": "Flying. Target creature becomes blue.", "color_identity": ["U"], "legalities": {"commander": "legal"}},
    {"oracle_id": "o-sol", "name": "Sol, Advocate Eternal", "layout": "normal", "mana_cost": "{W}", "type_line": "Legendary Creature — Angel",
     "oracle_text": "Flying.", "color_identity": ["W"], "legalities": {"commander": "legal"}},
    {"oracle_id": "o-tok", "name": "Treasure", "layout": "token", "type_line": "Token Artifact — Treasure",
     "oracle_text": "{T}, Sacrifice this artifact: Add one mana of any color.", "legalities": {}},
]
RULINGS = [{"oracle_id": "o-korvold", "published_at": "2019-10-04", "comment": "Korvold's ability counts any permanent."}]


def _gz(path, rows):
    with gzip.open(path, "wt") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


@pytest.fixture()
def judge(tmp_path, monkeypatch):
    root = tmp_path / "kb"
    (root / "rules" / "2026-10-04").mkdir(parents=True)
    (root / "rules" / "2026-10-04" / "MagicCompRules 20260925.txt").write_text(CR, encoding="utf-8")
    sc = root / "cards" / "scryfall" / "2026-10-04"
    sc.mkdir(parents=True)
    _gz(sc / "oracle-cards-1.jsonl.gz", CARDS)
    _gz(sc / "rulings-1.jsonl.gz", RULINGS)
    db = tmp_path / "judge.db"
    build_judge_index.build(root, db)
    from app import judge as j
    monkeypatch.setattr(j, "DB_PATH", str(db))
    monkeypatch.setattr(j, "_index", None)
    monkeypatch.setattr(j, "LLM_ON", True)
    return j


def _nums(r):
    return [x["num"] for x in r["rules"]]


def test_index_skips_tokens_and_keeps_meta(judge):
    ix = judge.index()
    assert ix.meta["cr_date"] == "September 25, 2026" and ix.meta["card_date"] == "2026-10-04"
    assert "treasure" not in ix.names                       # tokens are not cards
    assert "korvold" in ix.names                            # the part before the comma is a name too


def test_commander_tax_finds_rule_and_card(judge):
    r = judge.retrieve("How much commander tax the third time I cast Korvold?")
    assert "903.8" in _nums(r) and "Glossary: Commander Tax" in _nums(r)
    assert [c["name"] for c in r["cards"]] == ["Korvold, Fae-Cursed King"]
    assert r["cards"][0]["rulings"] == [["2019-10-04", "Korvold's ability counts any permanent."]]


def test_rule_family_is_exact(judge):
    fam = [x["num"] for x in judge.index().rule_family("702.2")]
    assert fam == ["702.2", "702.2a", "702.2b"]             # never 702.20


def test_one_word_glossary_term_does_not_pull_a_section(judge):
    r = judge.retrieve("how much damage does it deal")
    assert "Glossary: Damage" in _nums(r)
    # the glossary's "See rule 120" is not followed (search may still find a 120 row on its merits)
    assert not [x for x in r["rules"] if x["num"].startswith("120") and x["why"] != "search"]


def test_bare_number_is_not_a_rule_but_rule_n_is(judge):
    assert "100.1" not in _nums(judge.retrieve("I have 100 life"))
    assert "100.1" in _nums(judge.retrieve("what does rule 100 say"))
    assert _nums(judge.retrieve("explain 903.10a"))[0] == "903.10a"
    assert _nums(judge.retrieve("RULE 903.10A"))[0] == "903.10a"


def test_rules_word_card_needs_quotes(judge):
    assert judge.retrieve("Does deathtouch work with Fight?")["cards"] == []
    assert [c["name"] for c in judge.retrieve('Does deathtouch work with "Fight"?')["cards"]] == ["Fight"]
    assert [c["name"] for c in judge.retrieve("is sol ring colorless")["cards"]] == ["Sol Ring"]


def test_lowercase_names_and_ordinary_words(judge):
    # a name the CR's example text mentions is still a name, typed lowercase on a phone
    assert [c["name"] for c in judge.retrieve("how much tax for korvold")["cards"]] == ["Korvold, Fae-Cursed King"]
    assert [c["name"] for c in judge.retrieve("does korvold's trigger stack")["cards"]] == ["Korvold, Fae-Cursed King"]
    # a possessive on a longer name beats a shorter character name on its first word
    assert [c["name"] for c in judge.retrieve("What does Sol Ring's ability do?")["cards"]] == ["Sol Ring"]
    assert [c["name"] for c in judge.retrieve("does Sol do anything")["cards"]] == ["Sol, Advocate Eternal"]
    assert judge.retrieve("can I wish for a different card")["cards"] == []    # one-word name, not Capitalised
    assert [c["name"] for c in judge.retrieve("Can I copy Wish?")["cards"]] == ["Wish"]
    # a character name that is also an ordinary word needs a capital, like any one-word name
    assert judge.retrieve("my sol ring is a blue artifact")["cards"][0]["name"] == "Sol Ring"
    assert "Blue, Loyal Raptor" not in [c["name"] for c in judge.retrieve("my sol ring is a blue artifact")["cards"]]


def test_compose_socket_name_is_read(monkeypatch):
    import importlib
    from app import judge as j
    monkeypatch.delenv("OVERLORD_LLM_UDS", raising=False)
    monkeypatch.setenv("LLAMA_SOCK", "/sock/llama.sock")       # what deploy/docker-compose.yml sets
    try:
        importlib.reload(j)
        assert j.LLM_UDS == "/sock/llama.sock"
        seen = {}
        monkeypatch.setattr(j.httpx, "HTTPTransport", lambda **kw: seen.update(kw) or httpx.MockTransport(lambda r: None))
        assert str(j._client().base_url) == "http://llama" and seen == {"uds": "/sock/llama.sock"}
    finally:
        monkeypatch.delenv("LLAMA_SOCK")
        monkeypatch.undo()
        importlib.reload(j)


def test_rebuilt_index_is_picked_up(judge):
    import os
    first = judge.index()
    st = os.stat(judge.DB_PATH)
    os.utime(judge.DB_PATH, (st.st_atime, st.st_mtime + 5))
    assert judge.index() is not first


def _mock(monkeypatch, judge, handler):
    monkeypatch.setattr(judge, "_client", lambda: httpx.Client(transport=httpx.MockTransport(handler), base_url="http://llama"))


def test_answer_and_citation_flags(judge, monkeypatch):
    seen = {}

    def handler(req):
        seen.update(json.loads(req.content))
        text = "<think>x</think>You pay {4} [903.8]. Also see [702.2a] and [999.9]."
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})
    _mock(monkeypatch, judge, handler)
    out = judge.ask(judge.AskIn(question="commander tax on Korvold the third time?"))
    assert out["llm"] == "ok" and out["answer"].startswith("You pay {4}")
    assert seen["messages"][0] == {"role": "system", "content": judge.SYSTEM}     # byte-identical prefix
    assert seen["cache_prompt"] is True and "Question: commander tax" in seen["messages"][1]["content"]
    flags = {c["num"]: (c["in_context"], c["text"] is not None) for c in out["citations"]}
    assert flags == {"903.8": (True, True), "702.2a": (False, True), "999.9": (False, False)}


@pytest.mark.parametrize("content,finish,status,answer", [
    ("<think>never closed", "length", "empty", None),
    ("You pay {4} [903.8] and", "length", "length", "You pay {4} [903.8] and"),
    ("", "stop", "empty", None),
])
def test_odd_model_replies(judge, monkeypatch, content, finish, status, answer):
    _mock(monkeypatch, judge, lambda req: httpx.Response(
        200, json={"choices": [{"message": {"content": content}, "finish_reason": finish}]}))
    out = judge.ask(judge.AskIn(question="commander tax?"))
    assert out["llm"] == status and out["answer"] == answer and out["note"]


def test_non_object_reply_is_an_error_not_a_500(judge, monkeypatch):
    _mock(monkeypatch, judge, lambda req: httpx.Response(200, json=None))
    out = judge.ask(judge.AskIn(question="commander tax?"))
    assert out["llm"] == "error" and "903.8" in _nums(out)


def test_busy_returns_retrieval(judge, monkeypatch):
    monkeypatch.setattr(judge, "LLM_WAIT", 0.05)
    _mock(monkeypatch, judge, lambda req: pytest.fail("model must not be called while busy"))
    judge._llm_lock.acquire()
    try:
        out = judge.ask(judge.AskIn(question="commander tax?"))
    finally:
        judge._llm_lock.release()
    assert out["llm"] == "busy" and out["answer"] is None and "903.8" in _nums(out) and out["note"]


@pytest.mark.parametrize("exc,status", [(httpx.ReadTimeout("t"), "timeout"), (httpx.ConnectError("c"), "error")])
def test_model_failures_return_retrieval(judge, monkeypatch, exc, status):
    def handler(req):
        raise exc
    _mock(monkeypatch, judge, handler)
    out = judge.ask(judge.AskIn(question="commander tax?"))
    assert out["llm"] == status and out["answer"] is None and "903.8" in _nums(out)
    assert not judge._llm_lock.locked()


def test_api_search_only_and_missing_index(judge, monkeypatch, tmp_path):
    monkeypatch.setenv("OVERLORD_DB", str(tmp_path / "o.db"))
    from app.main import app
    c = TestClient(app)
    r = c.post("/api/judge", json={"question": "commander tax?", "llm": False})
    assert r.status_code == 200 and r.json()["llm"] == "skipped" and "903.8" in _nums(r.json())
    assert c.get("/api/judge/status").json()["cr_date"] == "September 25, 2026"
    assert c.post("/api/judge", json={"question": "x"}).status_code == 422
    assert c.post("/api/judge", json={"question": "      "}).status_code == 422
    monkeypatch.setattr(judge, "DB_PATH", str(tmp_path / "missing.db"))
    monkeypatch.setattr(judge, "_index", None)
    assert c.post("/api/judge", json={"question": "commander tax?", "llm": False}).status_code == 503


def test_one_model_call_at_a_time(judge, monkeypatch):
    gate, inside, peak = threading.Event(), [0], [0]

    def handler(req):
        inside[0] += 1
        peak[0] = max(peak[0], inside[0])
        gate.wait(2)
        inside[0] -= 1
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok [903.8]"}}]})
    _mock(monkeypatch, judge, handler)
    monkeypatch.setattr(judge, "LLM_WAIT", 0.2)
    results = []
    ts = [threading.Thread(target=lambda: results.append(judge.ask(judge.AskIn(question="commander tax?"))["llm"]))
          for _ in range(2)]
    [t.start() for t in ts]
    import time
    time.sleep(0.5)
    gate.set()
    [t.join() for t in ts]
    assert peak[0] == 1 and sorted(results) == ["busy", "ok"]

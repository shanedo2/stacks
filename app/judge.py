"""Stage 3 rules judge: deterministic retrieval over the offline CR + Oracle, then one llama-server call.

Retrieval is the product, the LLM is garnish (design review #13). The page always
gets the rules and cards it searched; the model's answer is added when the model
answers in time. Index: scripts/build_judge_index.py -> data/rules/judge.db.

llama-server is Reader's (127.0.0.1:8080, 4 slots, one KV pool). One judge call
at a time; it does not wait for Reader's lock (Shane, 2026-09-21: the judge may
fire while Reader is mid-batch). In the compose stack it is reached over the
llama-bridge unix socket (OVERLORD_LLM_UDS).
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

DB_PATH = os.environ.get("OVERLORD_JUDGE_DB",
                         os.path.join(os.path.dirname(__file__), "..", "data", "rules", "judge.db"))
LLM_URL = os.environ.get("OVERLORD_LLM_URL", "http://127.0.0.1:8080")
LLM_UDS = os.environ.get("OVERLORD_LLM_UDS") or os.environ.get("LLAMA_SOCK", "")   # compose sets LLAMA_SOCK: the llama-bridge socket
LLM_MODEL = os.environ.get("OVERLORD_LLM_MODEL", "qwen3.6-35b-a3b")
LLM_ON = os.environ.get("OVERLORD_JUDGE_LLM", "1") != "0"
LLM_TIMEOUT = 120.0
LLM_WAIT = 5.0                                            # wait this long for another judge call, then answer without the model
RULE_BUDGET = 14000                                       # characters; with cards about 6k tokens in all
CARD_BUDGET = 8000
MAX_CARDS = 6
MAX_RULINGS = 8

router = APIRouter(prefix="/api/judge")
_llm_lock = threading.Lock()

# Informal table words the CR headings and glossary do not carry.
SYNONYMS = {
    "commander damage": ["903.10a"],
    "21 damage": ["903.10a"],
    "legend rule": ["704.5j"],
    "state based": ["704.5"],
    "sba": ["704.5"],
    "layer": ["613.1"],
    "layers": ["613.1"],
    "copy": ["707.2"],
    "copies": ["707.2"],
    "command zone": ["903.9"],
    "tax": ["903.8"],
    "color identity": ["903.4"],
    "colour identity": ["903.4"],
    "partner": ["702.124"],
}

SYSTEM = (
    "You are the rules judge at a casual Magic: The Gathering Commander table. "
    "Answer the player's question using ONLY the Comprehensive Rules excerpts and Oracle card text given with it. "
    "Rules:\n"
    "1. Lead with the answer in one or two plain sentences, then the reason.\n"
    "2. Cite every rule you rely on by its number in square brackets, like [903.8]. Cite only numbers that appear in the excerpts, "
    "and prefer a numbered rule to a glossary entry.\n"
    "3. Quote Oracle text and rulings exactly when a card's wording decides the answer.\n"
    "4. If the excerpts do not settle the question, say so plainly and say what would. Never guess a rule number.\n"
    "5. If the table could reasonably house-rule it (Rule 0), say so in one line.\n"
    "6. Keep it under 150 words. No preamble, no headings."
)

_STOP = set("""a an and are as at be but by can could do does did for from has have how i if in into is it its
me my of on or our so that the their them then there these they this to was we were what when where which who
why will with would you your yes no not get gets got still also just about after before during while any all rule rules
each other than only same such some more most both does dont doesnt cant whats happens happen ok play plays""".split())


def norm(s: str) -> str:
    """Same folding as scripts/build_judge_index.norm: lowercase, no accents, letters/digits/apostrophes."""
    s = unicodedata.normalize("NFKD", s.replace("’", "'"))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return " ".join("".join(c if c.isalnum() or c == "'" else " " for c in s).split())


class _Index:
    """Read-only view of judge.db plus the in-memory maps retrieval needs."""

    def __init__(self, path: str):
        self.con = sqlite3.connect(f"file:{os.path.abspath(path)}?mode=ro", uri=True, check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.lock = threading.Lock()     # one connection, many request threads (FastAPI threadpool)
        self.meta = dict(self.con.execute("SELECT key, value FROM meta").fetchall())
        self.names: dict[str, list[int]] = {}
        for n, cid in self.con.execute("SELECT name_norm, cid FROM card_names"):
            self.names.setdefault(n, []).append(cid)
        self.max_name_words = max(len(n.split()) for n in self.names)
        self.rule_nums = {r[0] for r in self.con.execute("SELECT num FROM rules")}
        # Phrases that point at rules: rule headings ("702.19 Trample") and glossary terms.
        # A multi-word term ("Commander Tax") also brings the specific rule its entry points
        # at ("See rule 903.8"); a one-word term ("Damage", "If") brings only its entry,
        # or a common word would pull in a whole section.
        self.phrases: dict[str, list[str]] = {}
        self.card_name = dict(self.con.execute("SELECT cid, name FROM cards").fetchall())
        terms: set[str] = set()
        for num, text in self.con.execute("SELECT num, text FROM rules"):
            if num.startswith("Glossary: "):
                term = norm(num[len("Glossary: "):])
                if term in _STOP:
                    continue
                refs = re.findall(r"rules? (\d{3}\.\d+[a-z]?)", text) if " " in term else []
                self.phrases.setdefault(term, []).extend([num] + refs[:2])
                terms.update(term.split())
            elif "." in num and len(text) < 40 and "." not in text:
                self.phrases.setdefault(norm(text), []).append(num)
                terms.update(norm(text).split())
        for k, v in SYNONYMS.items():
            self.phrases.setdefault(k, []).extend(v)
        self.max_phrase_words = max(len(p.split()) for p in self.phrases)
        # Words of rule headings and glossary terms ("fight", "island"): a card name that is one of
        # these needs quotes. Not the CR's example text, which names cards (Teferi, Kaya).
        self.terms = terms
        # Character names, the part before a comma ("korvold", "jace"): matched however they are typed.
        # Other one-word names are often ordinary words ("Wish", "Shock") and must be Capitalised.
        # A character name that is also an ordinary word ("Blue, Loyal Raptor", "Mine, Mine, Mine!") must be
        # Capitalised too: ordinary = written lowercase somewhere in the CR or Oracle text (the CR's
        # examples name characters, Capitalised, so "Teferi" and "Kaya" stay names).
        ordinary = set()
        for (text,) in self.con.execute("SELECT text FROM rules UNION ALL SELECT text FROM cards"):
            ordinary.update(norm(w) for w in re.findall(r"\b[a-z][a-z'-]*", text or ""))
        self.aliases = {a for n in self.card_name.values() for face in n.split(" // ") if ", " in face
                        for a in [norm(face.split(", ")[0])] if a not in ordinary}

    def _q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.con.execute(sql, args).fetchall()

    # rules ------------------------------------------------------------------
    def rule(self, num: str) -> dict[str, str] | None:
        r = self._q("SELECT num, text FROM rules WHERE num = ?", (num,))
        return dict(r[0]) if r else None

    def rule_family(self, num: str) -> list[dict[str, str]]:
        """A rule and its subrules: 702.19 -> 702.19, 702.19a, 702.19b ...; 613 -> 613.1, 613.1a ..."""
        if re.fullmatch(r"\d{3}", num):
            sub = re.compile(re.escape(num) + r"\.\d+[a-z]?")
        elif re.fullmatch(r"\d{3}\.\d+", num):
            sub = re.compile(re.escape(num) + r"[a-z]")      # 702.2 -> 702.2a, never 702.20
        else:
            r = self.rule(num)
            return [r] if r else []
        rows = self._q("SELECT num, text FROM rules WHERE num = ? OR num LIKE ? ORDER BY rid", (num, num + "%"))
        return [dict(r) for r in rows if r["num"] == num or sub.fullmatch(r["num"])]

    def rules_fts(self, words: list[str], limit: int = 12) -> list[dict[str, str]]:
        if not words:
            return []
        q = " OR ".join('"' + w.replace('"', "") + '"' for w in words)
        rows = self._q("SELECT r.num, r.text FROM rules_fts f JOIN rules r ON r.rid = f.rowid"
                       " WHERE rules_fts MATCH ? ORDER BY bm25(rules_fts) LIMIT ?", (q, limit))
        return [dict(r) for r in rows]

    # cards ------------------------------------------------------------------
    def card(self, cid: int) -> dict[str, Any]:
        r = dict(self._q("SELECT * FROM cards WHERE cid = ?", (cid,))[0])
        r["rulings"] = json.loads(r["rulings"])
        return r


_index: _Index | None = None
_index_key: tuple[int, int] = (0, 0)
_index_lock = threading.Lock()


def index() -> _Index:
    """The open index; reopened when build_judge_index replaces the file (os.replace = new inode)."""
    global _index, _index_key
    with _index_lock:
        try:
            st = os.stat(DB_PATH)
        except FileNotFoundError:
            raise HTTPException(503, "judge index missing: run scripts/build_judge_index.py")
        key = (st.st_ino, st.st_mtime_ns)
        if _index is None or key != _index_key:
            # the old connection is left to GC, not closed: a request in flight may still be reading it
            _index, _index_key = _Index(DB_PATH), key
        return _index


def _spans(words: list[str], max_len: int, table: dict[str, Any], fallback: list[str] | None = None):
    """Longest-first, non-overlapping phrase matches of `words` against `table` keys. At a position
    with no match, `fallback` (the same words, spelled another way) is tried."""
    i, out = 0, []
    while i < len(words):
        # the longest match over both spellings wins ("Sol Ring's" is Sol Ring, not "Sol, ..."); ties go to `words`
        best = (0, "")
        for ws in (words, fallback) if fallback else (words,):
            hit = next((n for n in range(min(max_len, len(words) - i), 0, -1)
                        if " ".join(ws[i:i + n]) in table), 0)
            if hit > best[0]:
                best = (hit, " ".join(ws[i:i + hit]))
        if best[0]:
            out.append((best[1], best[0]))
            i += best[0]
        else:
            i += 1
    return out


def find_cards(ix: _Index, question: str) -> list[int]:
    """Card names in the question. A one-word name that is a rules term ("Fight", "Island") must be
    in quotes; a character name ("korvold") matches as typed; any other one-word name ("Wish")
    must be Capitalised. A longer name made only of rules terms and common words ("The Command
    Zone") must be in quotes or Title Case."""
    quoted = {norm(q) for q in re.findall(r"[\"“']([^\"”']{2,60})[\"”']", question)}
    cids: list[int] = []
    for q in quoted:
        cids += ix.names.get(q, [])[:2]
    words = norm(question).split()
    caps = {norm(w) for w in re.findall(r"[A-Z][\w'-]*", question)}
    caps |= {w[:-2] for w in caps if w.endswith("'s")}
    # "korvold's trigger" -> korvold, but "Urza's Saga" is tried as written first
    bare = [w[:-2] if w.endswith("'s") else w for w in words]
    for p, n in _spans(words, ix.max_name_words, ix.names, fallback=bare):
        if n == 1 and p not in quoted:
            if p in _STOP or (p in ix.terms and not (p in ix.aliases and p in caps)):
                continue
            if p not in ix.aliases and p not in caps:
                continue
        elif n > 1 and p not in quoted and all(w in ix.terms or w in _STOP for w in p.split()):
            if not all(w in _STOP or w in caps for w in p.split()):
                continue
        hits = ix.names[p]
        exact = [c for c in hits if norm(ix.card_name[c]) == p]   # "Wheel of Fortune", not the MDFC with that back face
        cids += (exact or hits)[:2]
    seen: set[int] = set()
    return [c for c in cids if not (c in seen or seen.add(c))][:MAX_CARDS]


def retrieve(question: str) -> dict[str, Any]:
    ix = index()
    picked: list[dict[str, str]] = []
    have: set[str] = set()
    used = 0

    def add(rows: list[dict[str, str]], why: str, cap: int = RULE_BUDGET) -> None:
        nonlocal used
        start = used
        for r in rows:
            if r["num"] in have:
                continue
            cost = len(r["num"]) + len(r["text"]) + 4
            if used + cost > RULE_BUDGET or used - start + cost > cap:
                continue                  # a shorter row may still fit
            have.add(r["num"])
            picked.append({**r, "why": why})
            used += cost

    # 1. rule numbers typed in the question
    # ("rule 613" for a whole section; a bare "100" is more likely life than a rule)
    for bare, num in re.findall(r"\b(?:rules?\s+(\d{3})(?!\.\d)|(\d{3}\.\d+[a-z]?))\b", question, re.I):
        num = (bare or num).lower()
        if num in ix.rule_nums or bare:
            add(ix.rule_family(num), "asked", cap=RULE_BUDGET // 2)   # "rule 613" must leave room for the rest
    # 2. headings, glossary terms, table synonyms; numbered rules before glossary entries,
    #    so the model sees (and cites) 903.9a rather than "Glossary: Dies"
    words = norm(question).split()
    hits = [num for p, _ in _spans(words, ix.max_phrase_words, ix.phrases) for num in ix.phrases[p]]
    for num in hits:
        if not num.startswith("Glossary: "):
            add(ix.rule_family(num), "term")
    for num in hits:
        if num.startswith("Glossary: "):
            r = ix.rule(num)
            add([r] if r else [], "term")
    # 3. cards named, with rulings
    cards, cused = [], 0
    for cid in find_cards(ix, question):
        c = ix.card(cid)
        c["rulings"] = c["rulings"][-MAX_RULINGS:]
        cost = len(c["text"] or "") + sum(len(x[1]) for x in c["rulings"]) + 120
        if cused + cost > CARD_BUDGET and cards:
            break
        cards.append(c)
        cused += cost
    # 4. full-text search for whatever is left of the budget
    terms = [w for w in words if w not in _STOP and len(w) > 2 and not any(ch.isdigit() for ch in w)]
    add(ix.rules_fts(terms), "search")
    return {"rules": picked, "cards": cards, "cr_date": ix.meta.get("cr_date"),
            "cr_file": ix.meta.get("cr_file"), "card_date": ix.meta.get("card_date")}


def build_prompt(question: str, r: dict[str, Any]) -> str:
    parts = [f"Comprehensive Rules excerpts (effective {r['cr_date']}):"]
    parts += [f"[{x['num']}] {x['text']}" for x in r["rules"]] or ["(none found)"]
    if r["cards"]:
        parts.append(f"\nOracle cards (Scryfall data {r['card_date']}):")
        for c in r["cards"]:
            parts.append(f"### {c['name']} {c['mana'] or ''}\n{c['type']}" + (f" ({c['pt']})" if c["pt"] else "")
                         + f"\n{c['text']}\nCommander legality: {c['commander']}")
            parts += [f"- Ruling {d}: {t}" for d, t in c["rulings"]]
    parts.append(f"\nQuestion: {question}")
    return "\n".join(parts)


def _client() -> httpx.Client:
    if LLM_UDS:
        return httpx.Client(transport=httpx.HTTPTransport(uds=LLM_UDS), base_url="http://llama", timeout=LLM_TIMEOUT)
    return httpx.Client(base_url=LLM_URL, timeout=LLM_TIMEOUT)


def ask_llm(prompt: str) -> tuple[str | None, str]:
    """(answer, status). status: ok | busy | timeout | error | off."""
    if not LLM_ON:
        return None, "off"
    if not _llm_lock.acquire(timeout=LLM_WAIT):
        return None, "busy"
    try:
        with _client() as c:
            resp = c.post("/v1/chat/completions", json={
                "model": LLM_MODEL, "temperature": 0.1, "max_tokens": 500, "cache_prompt": True,
                "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}]})
            resp.raise_for_status()
            choice = resp.json()["choices"][0]
            text = choice["message"]["content"] or ""
            text = re.sub(r"<think>.*?(</think>|$)", "", text, flags=re.S).strip()   # also an unclosed one
            if not text:
                return None, "empty"
            return text, ("length" if choice.get("finish_reason") == "length" else "ok")
    except httpx.TimeoutException:
        return None, "timeout"
    except (httpx.HTTPError, httpx.InvalidURL, KeyError, IndexError, ValueError, TypeError):
        return None, "error"
    finally:
        _llm_lock.release()


def check_citations(answer: str, r: dict[str, Any]) -> list[dict[str, Any]]:
    """Every rule number the model cited, with its real text, and whether it was in the excerpts."""
    ix = index()
    given = {x["num"] for x in r["rules"]}
    out, seen = [], set()
    for num in re.findall(r"\b(\d{3}\.\d+[a-z]?)\b", answer):
        if num in seen:
            continue
        seen.add(num)
        row = ix.rule(num)
        out.append({"num": num, "text": row["text"] if row else None, "in_context": num in given})
    return out


NOTES = {
    "busy": "The judge is answering someone else. Here are the rules it found.",
    "timeout": "The model took too long. Here are the rules it found.",
    "error": "The model could not be reached. Here are the rules it found.",
    "off": "The model is switched off here. Here are the rules it found.",
    "empty": "The model gave no answer. Here are the rules it found.",
    "length": "The answer was cut off. Check the rules below.",
}


class AskIn(BaseModel):
    question: str = Field(min_length=3, max_length=500)
    llm: bool = True


@router.get("/status")
def status():
    ix = index()
    return {"cr_date": ix.meta.get("cr_date"), "cr_file": ix.meta.get("cr_file"),
            "card_date": ix.meta.get("card_date"), "llm": LLM_ON}


@router.post("")
def ask(body: AskIn):
    t0 = time.time()
    q = body.question.strip()
    if len(q) < 3:
        raise HTTPException(422, "question too short")
    r = retrieve(q)
    out: dict[str, Any] = {"question": q, **r, "answer": None, "citations": [], "llm": "skipped", "note": None}
    if body.llm:
        answer, st = ask_llm(build_prompt(q, r))
        out["llm"] = st
        out["note"] = NOTES.get(st)
        if answer:
            out["answer"] = answer
            out["citations"] = check_citations(answer, r)
    out["elapsed_ms"] = int((time.time() - t0) * 1000)
    return out

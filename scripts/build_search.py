#!/usr/bin/env python3
"""Build the no-AI, no-server offline search page (ARCHIVE-SPEC §5, level 2).

Writes <root>/qa/search/{index.html,cards.js,rules.js}. Data loads through
<script src>, so it opens from file:// on a USB stick or phone with no server.

    build_search.py [--root DIR]
"""
import argparse
import gzip
import json
import re
from collections import defaultdict
from pathlib import Path

LEGAL = ("commander", "pauper", "standard", "modern")


def latest(root, pattern):
    files = sorted(root.glob(pattern))
    if not files:
        raise SystemExit(f"missing {pattern}; run archive_fetch.py first")
    return files[-1]


def cards(root):
    rulings = defaultdict(list)
    for line in gzip.open(latest(root, "cards/scryfall/*/rulings-*.jsonl.gz"), "rt"):
        r = json.loads(line)
        rulings[r["oracle_id"]].append([r["published_at"], r["comment"]])
    out = []
    for line in gzip.open(latest(root, "cards/scryfall/*/oracle-cards-*.jsonl.gz"), "rt"):
        c = json.loads(line)
        if c.get("layout") == "art_series":
            continue
        faces = c.get("card_faces") or [c]
        text = "\n//\n".join(f.get("oracle_text", "") for f in faces)
        pt = " // ".join(f"{f['power']}/{f['toughness']}" for f in faces if "power" in f)
        loyalty = " // ".join(f["loyalty"] for f in faces if "loyalty" in f)
        if c.get("image_uris"):
            imgs = [c["id"] + ".jpg"]
        else:
            n = len(c.get("card_faces", []))
            imgs = [f"{c['id']}-{i}.jpg" for i in range(n)] if n > 1 else []
        out.append({
            "n": c["name"],
            "m": c.get("mana_cost") or " // ".join(f.get("mana_cost", "") for f in faces),
            "t": c.get("type_line", ""),
            "x": text,
            "p": pt or loyalty,
            "ci": "".join(c.get("color_identity", [])),
            "l": [k for k in LEGAL if c.get("legalities", {}).get(k) == "legal"],
            "r": sorted(rulings.get(c.get("oracle_id"), [])),
            "a": c.get("artist", ""),
            "i": imgs,
        })
    out.sort(key=lambda c: c["n"])
    return out


def rules(root):
    cr = latest(root, "rules/*/MagicCompRules *.txt")
    text = cr.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n").replace("\u2028", "\n")
    date = re.search(r"effective as of ([A-Z][a-z]+ \d+, \d{4})", text).group(1)
    body = text.rsplit("\nCredits\n", 1)[0]  # "Credits" also appears in the TOC
    # The TOC repeats the section headings; real rules start at the second "1. Game Concepts".
    starts = [m.start() for m in re.finditer(r"^1\. Game Concepts", body, re.M)]
    rules_part = body[starts[-1]:]
    gloss_at = rules_part.find("\nGlossary\n")
    entries = []
    for line in rules_part[:gloss_at].split("\n"):
        m = re.match(r"^(\d{3}\.\d+[a-z]?\.?|\d{3}\.|\d\.)\s+(.*)", line.strip())
        if m:
            entries.append([m.group(1).rstrip("."), m.group(2)])
        elif line.strip() and entries:
            entries[-1][1] += "\n" + line.strip()
    # Blank lines in the CR TXT carry a no-break space.
    for block in re.split(r"\n\s*\n", rules_part[gloss_at:].strip())[1:]:
        lines = [l.strip() for l in block.strip().split("\n") if l.strip()]
        if len(lines) >= 2:
            entries.append(["Glossary: " + lines[0], " ".join(lines[1:])])
    return date, cr.name, entries


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MTG Offline Search</title>
<style>
:root{--bg:#fff;--fg:#111;--mut:#666;--line:#ddd;--acc:#7a3b00}
@media (prefers-color-scheme: dark){:root{--bg:#141414;--fg:#eee;--mut:#999;--line:#333;--acc:#f0a050}}
body{background:var(--bg);color:var(--fg);font:16px/1.45 system-ui,sans-serif;margin:0 auto;max-width:900px;padding:12px 16px}
input{width:100%;font-size:18px;padding:10px;box-sizing:border-box;border:1px solid var(--line);background:var(--bg);color:var(--fg)}
.tabs button{font-size:15px;padding:6px 14px;margin:8px 6px 8px 0;border:1px solid var(--line);background:var(--bg);color:var(--fg)}
.tabs button.on{border-color:var(--acc);color:var(--acc);font-weight:600}
.r{border-bottom:1px solid var(--line);padding:10px 0;display:flex;gap:12px}
.r img{width:120px;height:auto;flex:none;border-radius:6px}
.h{font-weight:600}.m{color:var(--mut);font-size:14px}.x{white-space:pre-wrap}
.ru{font-size:14px;color:var(--mut);margin-top:6px}
.n{font-weight:600;color:var(--acc)}
footer{color:var(--mut);font-size:12px;margin-top:24px}
</style></head><body>
<h1 style="font-size:20px">MTG Offline Search</h1>
<div class="tabs"><button id="tc" class="on">Cards</button><button id="tr">Rules</button></div>
<input id="q" placeholder="Card name or words in rules text… (e.g. sol ring, deathtouch, 702.19)" autofocus>
<div id="meta" class="m"></div><div id="out"></div>
<footer>Cards: Scryfall bulk data __CARDDATE__. Rules: __CRFILE__ (effective __CRDATE__).
Unofficial Fan Content permitted under the Fan Content Policy. Not approved/endorsed by Wizards. Portions of the materials used are property of Wizards of the Coast. &copy;Wizards of the Coast LLC. Card images &copy; Wizards of the Coast; artist credited on each card.</footer>
<script src="cards.js"></script><script src="rules.js"></script>
<script>
let mode='cards';const q=document.getElementById('q'),out=document.getElementById('out'),meta=document.getElementById('meta');
const esc=s=>s.replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
const hay=CARDS.map(c=>(c.n+' '+c.t+' '+c.x).toLowerCase());
const rhay=RULES.map(r=>(r[0]+' '+r[1]).toLowerCase());
function card(c){const img=c.i.map(f=>`<img loading="lazy" src="../../images/small/${f}" alt="" onerror="this.remove()">`).join('');
 return `<div class="r">${img}<div><div class="h">${esc(c.n)} <span class="m">${esc(c.m)}</span></div>
 <div class="m">${esc(c.t)}${c.p?' &middot; '+esc(c.p):''} &middot; legal: ${c.l.join(', ')||'none of '+'${LEGAL}'} &middot; art: ${esc(c.a)}</div>
 <div class="x">${esc(c.x)}</div>${c.r.length?'<div class="ru">'+c.r.map(r=>'<b>'+r[0]+'</b> '+esc(r[1])).join('<br>')+'</div>':''}</div></div>`}
function run(){const s=q.value.trim().toLowerCase();if(s.length<2){out.innerHTML='';meta.textContent='';return}
 const words=s.split(/\\s+/);let res=[];
 if(mode==='cards'){const ex=[],pre=[],rest=[];
  CARDS.forEach((c,i)=>{const n=c.n.toLowerCase();if(n===s)ex.push(c);else if(n.startsWith(s))pre.push(c);else if(words.every(w=>hay[i].includes(w)))rest.push(c)});
  res=ex.concat(pre,rest);meta.textContent=res.length+' cards';out.innerHTML=res.slice(0,60).map(card).join('')}
 else{if(/^\\d{1,3}(\\.\\d*[a-z]?)?$/.test(s)){const k=s.replace(/\\.$/,'');res=RULES.filter(r=>r[0]===k||(/^\\d{1,3}$/.test(k)?r[0].startsWith(k+'.'):r[0].length===k.length+1&&r[0].startsWith(k)&&/[a-z]$/.test(r[0])))}
  else res=RULES.filter((r,i)=>words.every(w=>rhay[i].includes(w)));
  meta.textContent=res.length+' rules';out.innerHTML=res.slice(0,150).map(r=>`<div class="r"><div><span class="n">${esc(r[0])}</span> <span class="x">${esc(r[1])}</span></div></div>`).join('')}}
let t;q.oninput=()=>{clearTimeout(t);t=setTimeout(run,150)};
document.getElementById('tc').onclick=()=>{mode='cards';tc.className='on';tr.className='';run()};
document.getElementById('tr').onclick=()=>{mode='rules';tr.className='on';tc.className='';run()};
</script></body></html>
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=Path.home() / "offline-kb" / "mtg")
    a = ap.parse_args()
    out = a.root / "qa" / "search"
    out.mkdir(parents=True, exist_ok=True)
    cs = cards(a.root)
    crdate, crfile, rs = rules(a.root)
    carddate = latest(a.root, "cards/scryfall/*/oracle-cards-*.jsonl.gz").parent.name
    (out / "cards.js").write_text("const CARDS=" + json.dumps(cs, separators=(",", ":")) + ";\n")
    (out / "rules.js").write_text("const RULES=" + json.dumps(rs, separators=(",", ":")) + ";\n")
    page = (PAGE.replace("__CARDDATE__", carddate).replace("__CRFILE__", crfile)
            .replace("__CRDATE__", crdate).replace("'${LEGAL}'", json.dumps("/".join(LEGAL))))
    (out / "index.html").write_text(page)
    print(f"{len(cs)} cards, {len(rs)} rule entries (CR {crdate}) -> {out}")


if __name__ == "__main__":
    main()

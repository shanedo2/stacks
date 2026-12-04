#!/usr/bin/env python3
"""Generate keyword-glossary.html and starter-decks.html from local sources.

Every CR number printed in the glossary is checked against the CR text file
(exact heading line "NNN.NN. Name"); the build fails loudly on a miss.
Deck card data (cost, type, P/T, text) is pulled from the Oracle file, never typed.
"""
import gzip
import html
import json
import re
import sys
from collections import Counter, OrderedDict
from pathlib import Path

HERE = Path(__file__).parent
CR = "/home/shane/offline-kb/mtg/rules/2026-10-04/MagicCompRules 20260925.txt"
ORACLE = "/home/shane/offline-kb/mtg/cards/scryfall/2026-10-04/oracle-cards-20261004090152.jsonl.gz"
SKIP_LAYOUTS = {"token", "double_faced_token", "art_series", "emblem", "planar", "scheme", "vanguard"}

FOOTER = ("Unofficial Fan Content permitted under the Fan Content Policy. Not approved/endorsed by Wizards. "
          "Portions of the materials used are property of Wizards of the Coast. ©Wizards of the Coast LLC. "
          "Rules cited from the Comprehensive Rules effective September 25, 2026; card legality from Scryfall "
          "data of 2026-10-04.")

e = html.escape

# ---------------------------------------------------------------- CR headings
cr_text = Path(CR).read_text(encoding="utf-8")
headings = OrderedDict()
for m in re.finditer(r"^(70[12])\.(\d+)\. (.+?)\s*$", cr_text, re.M):
    if m.group(2) == "1":
        continue  # 701.1 / 702.1 are introductions, not keywords
    headings[f"{m.group(1)}.{m.group(2)}"] = m.group(3)

unverified = []


def check(num, name):
    pat = r"^" + re.escape(num) + r"\. " + re.escape(name) + r"\s*$"
    if not re.search(pat, cr_text, re.M):
        unverified.append(f"{num} {name}")
        print(f"UNVERIFIED CR heading: {num} {name}", file=sys.stderr)


# --------------------------------------------------------------- glossary data
ABILITIES = [
    ("702.2", "Deathtouch",
     "Any amount of damage this deals to a creature is enough to destroy it; the game checks this automatically. "
     "For trample, 1 damage from a deathtouch source already counts as lethal to a blocker."),
    ("702.3", "Defender", "This creature can't attack. It can still block normally."),
    ("702.4", "Double Strike",
     "This creature deals combat damage twice: once in an extra first-strike damage step, and again in the "
     "regular combat damage step."),
    ("702.5", "Enchant",
     "Found on Auras. “Enchant creature” (or player, land, etc.) limits what the Aura can target when "
     "you cast it and what it can stay attached to."),
    ("702.6", "Equip",
     "Pay the equip cost to attach this Equipment to target creature you control. You can only do it when you "
     "could cast a sorcery (your main phase, nothing on the stack)."),
    ("702.7", "First Strike",
     "This creature deals its combat damage in a step before creatures without first strike. If that kills the "
     "creature it's fighting, the other creature never deals its damage."),
    ("702.8", "Flash",
     "You may cast this card any time you could cast an instant, including during your opponent's turn."),
    ("702.9", "Flying",
     "Can't be blocked except by creatures with flying and/or reach. A flier can still block creatures without "
     "flying."),
    ("702.10", "Haste",
     "This creature can attack, and use abilities with {T} in the cost, on the turn it comes under your control "
     "(no “summoning sickness”)."),
    ("702.11", "Hexproof",
     "This can't be the target of spells or abilities your opponents control. You can still target it, and "
     "effects that don't target (“destroy all creatures”) still affect it."),
    ("702.12", "Indestructible",
     "This can't be destroyed: lethal damage and “destroy” effects don't put it in the graveyard. "
     "Other ways of leaving the battlefield, like exile or sacrifice, still work."),
    ("702.15", "Lifelink",
     "Damage dealt by this source also makes its controller gain that much life. It works for combat and "
     "noncombat damage alike."),
    ("702.111", "Menace", "This creature can't be blocked except by two or more creatures."),
    ("702.16", "Protection",
     "“Protection from [quality]” (usually a color): it can't be targeted, enchanted, equipped, or "
     "blocked by anything with that quality, and all damage from sources with that quality is prevented. "
     "Memory aid: D-E-B-T (Damage, Enchant/Equip, Block, Target)."),
    ("702.108", "Prowess",
     "Whenever you cast a noncreature spell, this creature gets +1/+1 until end of turn. Several instances "
     "trigger separately."),
    ("702.17", "Reach",
     "This creature can block creatures with flying. It does not let it fly or get past blockers."),
    ("702.19", "Trample",
     "When this attacking creature is blocked, once lethal damage is assigned to every blocker, the rest can be "
     "assigned to the player, planeswalker or battle it's attacking. It does nothing while blocking."),
    ("702.20", "Vigilance",
     "Attacking doesn't cause this creature to tap, so it can attack and still be ready to block on your "
     "opponent's turn."),
    ("702.21", "Ward",
     "Whenever this becomes the target of a spell or ability an opponent controls, that spell or ability is "
     "countered unless that player pays the ward cost."),
]
ABILITIES.sort(key=lambda r: r[1])

ACTIONS = [
    ("701.3", "Attach",
     "Put an Aura, Equipment or Fortification onto an object or player. If it can't legally go there, it "
     "doesn't move."),
    ("701.6", "Counter",
     "Cancel a spell or ability on the stack: it doesn't resolve, a countered spell goes to its owner's "
     "graveyard, and no costs paid are refunded."),
    ("701.7", "Create", "Put the specified token or tokens onto the battlefield."),
    ("701.8", "Destroy",
     "Move a permanent from the battlefield to its owner's graveyard. Only “destroy” effects, lethal "
     "damage and deathtouch damage destroy; sacrificing is not destroying."),
    ("701.9", "Discard",
     "Move a card from a player's hand to their graveyard. Unless the card says otherwise, the player "
     "discarding chooses which card."),
    ("701.13", "Exile",
     "Move an object to the exile zone, a separate area off the battlefield and outside the graveyard."),
    ("701.14", "Fight",
     "Each of the two creatures deals damage equal to its power to the other. This isn't combat damage, and if "
     "either creature is gone or an illegal target, neither deals damage."),
    ("701.17", "Mill", "Put that many cards from the top of a library into its owner's graveyard."),
    ("701.21", "Sacrifice",
     "Move a permanent you control from the battlefield to its owner's graveyard. It isn't “destroyed”, "
     "so indestructible and regeneration can't save it."),
    ("701.22", "Scry",
     "Look at the top N cards of your library, put any number of them on the bottom, and the rest back on top "
     "in any order."),
    ("701.25", "Surveil",
     "Look at the top N cards of your library, put any number of them into your graveyard, and the rest back "
     "on top in any order."),
    ("701.26", "Tap and Untap",
     "Tap: turn a permanent sideways to show it's been used (attacking, making mana, paying a {T} cost). "
     "Untap: turn it upright again. Only an untapped permanent can be tapped."),
]

for num, name, _ in ABILITIES + ACTIONS:
    check(num, name)
    if headings.get(num) != name:
        unverified.append(f"{num} {name} (heading map says {headings.get(num)!r})")

ability_word_line = re.search(r"^207\.2c .+$", cr_text, re.M)
if not ability_word_line:
    unverified.append("207.2c ability words")

main_nums = {n for n, _, _ in ABILITIES + ACTIONS}
other_702 = [(n, t) for n, t in headings.items() if n.startswith("702.") and n not in main_nums]
other_701 = [(n, t) for n, t in headings.items() if n.startswith("701.") and n not in main_nums]

CSS = """
@page { size: Letter; margin: 0.6in; }
:root { --ink: #000; --mid: #555; --rule: #999; --bg: #fff; }
* { box-sizing: border-box; }
html, body { background: var(--bg); color: var(--ink); }
body { margin: 0; font: 10pt/1.35 Georgia, "Times New Roman", serif; }
.screen { max-width: 7.3in; margin: 0 auto; padding: 0.3in 16px; }
@media print { .screen { max-width: none; padding: 0; } }
h1 { font-size: 18pt; margin: 0 0 4pt; }
h2 { font-size: 13pt; margin: 12pt 0 4pt; border-bottom: 1.5pt solid var(--ink); padding-bottom: 2pt; }
h3 { font-size: 11pt; margin: 8pt 0 3pt; }
p { margin: 0 0 6pt; }
.sub { color: var(--mid); font-style: italic; margin-bottom: 8pt; }
table.sheet { width: 100%; border-collapse: collapse; }
table.sheet > tbody > tr > td, table.sheet > tfoot > tr > td { padding: 0; }
table.sheet + table.sheet { break-before: page; page-break-before: always; }
.footer { font: 6.5pt/1.3 Arial, Helvetica, sans-serif; color: var(--mid); border-top: 0.5pt solid var(--rule);
          padding-top: 3pt; margin-top: 8pt; }
.mono { font-family: "Courier New", Courier, monospace; }
dl.gloss { margin: 0; font-size: 9.5pt; line-height: 1.3; }
dl.gloss dt { font-weight: bold; margin-top: 3pt; break-after: avoid; page-break-after: avoid; }
dl.gloss dt .num { font-family: "Courier New", Courier, monospace; font-weight: normal; margin-right: 6pt; }
dl.gloss dd { margin: 0 0 0 1.2em; break-inside: avoid; page-break-inside: avoid; }
.cols { column-count: 3; column-gap: 14pt; font-size: 8pt; line-height: 1.3; }
.cols4 { column-count: 4; }
.cols div { break-inside: avoid; page-break-inside: avoid; }
.cols .num { font-family: "Courier New", Courier, monospace; display: inline-block; min-width: 5.2em; }
@media (max-width: 600px) { .cols, .cols4 { column-count: 2; } }
table.cards { width: 100%; border-collapse: collapse; font-size: 8.5pt; margin-bottom: 4pt; }
table.cards th { text-align: left; border-bottom: 1pt solid var(--ink); padding: 2pt 4pt; font-size: 8pt; }
table.cards td { border-bottom: 0.5pt solid var(--rule); padding: 1.2pt 4pt; vertical-align: top; }
table.cards tr { break-inside: avoid; page-break-inside: avoid; }
table.cards td.n { width: 1.6em; text-align: right; font-weight: bold; }
table.cards td.cost { white-space: nowrap; font-family: "Courier New", Courier, monospace; }
table.cards td.txt { font-size: 7.5pt; color: #222; }
table.cards td.pt { white-space: nowrap; text-align: center; }
.curve { font-size: 8.5pt; margin: 2pt 0 6pt; }
.curve span { display: inline-block; border: 0.5pt solid var(--ink); padding: 0 4pt; margin-right: 3pt; }
.box { border: 1pt solid var(--ink); padding: 6pt 8pt; margin: 6pt 0; }
"""


def page(title, sheets):
    """Each sheet is wrapped in a table whose tfoot repeats on every printed page."""
    body = []
    for s in sheets:
        body.append(
            '<table class="sheet"><tbody><tr><td>' + s + '</td></tr></tbody>'
            '<tfoot><tr><td><div class="footer">' + e(FOOTER) + '</div></td></tr></tfoot></table>')
    return ("<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            f"<title>{e(title)}</title><style>{CSS}</style></head><body><div class=\"screen\">"
            + "\n".join(body) + "</div></body></html>\n")


def gloss_dl(rows):
    out = ['<dl class="gloss">']
    for num, name, text in rows:
        out.append(f'<dt><span class="num">{e(num)}</span>{e(name)}</dt><dd>{e(text)}</dd>')
    out.append("</dl>")
    return "\n".join(out)


def index_cols(rows, extra_cls=""):
    return (f'<div class="cols {extra_cls}">' +
            "".join(f'<div><span class="num">{e(n)}</span>{e(t)}</div>' for n, t in rows) + "</div>")


g1 = (
    "<h1>Magic Keyword Glossary</h1>"
    '<p class="sub">The keywords and keyword actions a new player meets first, in plain English, with the '
    "Comprehensive Rules (CR) number for each. Every number was checked against the CR effective September 25, "
    "2026. The CR is the final word; these summaries leave out edge cases.</p>"
    "<h2>Keyword abilities (CR 702)</h2>" + gloss_dl(ABILITIES) +
    "<h2>Keyword actions (CR 701)</h2>" +
    "<p class=\"sub\">Verbs with a fixed game meaning. When a card says to do one of these, this is what it means.</p>"
    + gloss_dl(ACTIONS) +
    '<div class="box"><b>Ability words (CR 207.2c).</b> Italic words at the start of some abilities, such as '
    "<i>landfall</i> or <i>threshold</i>, group similar cards together but have no rules meaning of their own. "
    "Just read the text that follows them.</div>"
)
g2 = (
    "<h2>Index: every other keyword ability in CR 702</h2>"
    f'<p class="sub">Number and name only, in CR order ({len(other_702)} entries). Look up the full rule by '
    "number. Many of these are from older or one-off sets; you can learn them when you meet them.</p>"
    + index_cols(other_702) +
    "<h2>Index: every other keyword action in CR 701</h2>"
    f'<p class="sub">Number and name only ({len(other_701)} entries).</p>' + index_cols(other_701)
)
(HERE / "keyword-glossary.html").write_text(page("Keyword Glossary", [g1, g2]), encoding="utf-8")

# ------------------------------------------------------------------ decks
oracle = {}
with gzip.open(ORACLE, "rt", encoding="utf-8") as f:
    for line in f:
        line = line.strip().rstrip(",")
        if not line or line in ("[", "]"):
            continue
        c = json.loads(line)
        if c.get("layout") in SKIP_LAYOUTS:
            continue
        oracle.setdefault(c["name"], c)

decks = json.loads((HERE / "decks.json").read_text(encoding="utf-8"))

ABOUT = {
    "W/G Big Friends": (
        "Play a land every turn, and use Llanowar Elves and Rampant Growth to get ahead on mana so your creatures "
        "are bigger than your opponent's. Attack when your creatures are bigger; block when theirs are. Hold Giant "
        "Growth and Titanic Growth until a block or attack happens, then cast them to win the fight. "
        "<b>Teaches:</b> mana and ramp, the combat basics (power against toughness, attacking and blocking), pump "
        "spells as combat tricks, reach against flying (Giant Spider), vigilance (Serra Angel), fight "
        "(Prey Upon), and Auras with enchant (Pacifism)."),
    "R/W Aggro": (
        "Play cheap creatures early and attack every turn; your opponent's life total is the target. Raging Goblin "
        "and Valley Dasher have haste and can attack the turn they arrive. Lightning Bolt, Shock and Lightning "
        "Strike hit “any target”: clear a blocker, or aim at the opponent to finish the game. Fireball is "
        "an X spell: pay X extra for X damage (it can be split between targets, but costs 1 more per extra "
        "target). <b>Teaches:</b> tempo, life as a resource, when to burn a creature and when to burn a player, "
        "haste, X costs, and lifelink (Moment of Heroism)."),
    "U/B Control": (
        "Survive the early turns, answer every real threat, and win late with fliers and extra cards. Leave "
        "Counterspell or Cancel mana open on your opponent's turn and counter what matters. Discard (Duress, "
        "Mind Rot, Ravenous Rats) takes cards before they're cast. Mulldrifter can be cast for its evoke cost, "
        "{2}{U}, just to draw two cards; it is then sacrificed. <b>Teaches:</b> the stack and responding, instants "
        "against sorceries, card advantage (Divination, Sign in Blood, Gravedigger), deathtouch (Typhoid Rats), "
        "and evasion (Phantom Warrior can't be blocked)."),
    "B/G Graveyard": (
        "Your graveyard is a second hand. Satyr Wayfinder, Grapple with the Past and Corpse Churn put cards into "
        "the graveyard (mill), then Gravedigger, Cadaver Imp and Raise Dead bring the best creatures back. "
        "Deathtouch blockers (Typhoid Rats, Deadly Recluse) make attacking into you painful. "
        "<b>Teaches:</b> zones (library, hand, graveyard), mill, enters-the-battlefield triggers, deathtouch, and "
        "reading removal carefully: Doom Blade can't hit black creatures, Plummet hits only fliers, and Naturalize "
        "hits artifacts and enchantments."),
    "U/R Spells": (
        "Cast instants and sorceries to power up your creatures: Jeskai Windscout and Bloodfire Expert have "
        "prowess, Elusive Spellfist gets in unblocked, and Wee Dragonauts hits hard after an instant or sorcery. "
        "Keep mana up on your opponent's turn to counter, bounce (Unsummon, Man-o'-War) or burn at instant "
        "speed. <b>Teaches:</b> instant speed and responses, the stack (last in, first out), prowess, scry (Opt), "
        "and choosing what to counter and what to let through."),
}


def cost(c):
    return (c.get("mana_cost", "") or "—").replace("}{", "").strip("{}")


def oracle_text(c):
    t = re.sub(r"\s*\([^)]*\)", "", c.get("oracle_text", "")).strip()
    return t.replace("\n", " · ")


def kind(c):
    t = c["type_line"]
    return "land" if "Land" in t else "creature" if "Creature" in t else "spell"


COLOR_NAMES = {"W": "white", "U": "blue", "B": "black", "R": "red", "G": "green"}

deck_sheets = []
intro = (
    "<h1>Five Starter Decks</h1>"
    '<p class="sub">Five 60-card two-color teaching decks, every card Pauper-legal (legal in Pauper per Scryfall '
    "Oracle data of 2026-10-04, which means each has been printed at common).</p>"
    '<div class="box"><b>For a playgroup.</b> Five decks means a pod of 4 or 5 players can each take one and play '
    "straight away. They are meant to be proxied (write or print the card name and text on a basic land or a "
    "card sleeve insert) or built from a bulk commons box; a combined pull list is on the last page. Each deck is "
    "24 basic lands, 16 creatures and 20 noncreature spells, with simple cards and a low curve.</div>"
    "<h2>How to read a deck page</h2>"
    "<p>Cost is the mana cost: a number is generic mana (any color), and W, U, B, R, G are white, blue, black, red "
    "and green mana. X is a number you choose when you cast the spell. MV is mana value (the total). The curve "
    "line counts nonland cards by mana value, so you can see what you can do on each turn.</p>"
    "<h2>The decks</h2><ul>"
    + "".join(f"<li><b>{e(name)}</b>: {e(re.sub('<[^>]+>', '', ABOUT[name]).split('. ')[0])}.</li>" for name in decks)
    + "</ul>"
    "<p>Reminder text has been left off the card lines below; the keyword glossary explains each keyword.</p>"
)
deck_sheets.append(intro)

for name, cards in decks.items():
    cols = name.split()[0].split("/")
    rows = {"creature": [], "spell": [], "land": []}
    curve = Counter()
    for cn, n in cards.items():
        c = oracle[cn]
        rows[kind(c)].append((n, cn, c))
        if kind(c) != "land":
            curve[int(c.get("cmc", 0))] += n
    for k in rows:
        rows[k].sort(key=lambda r: (r[2].get("cmc", 0), r[1]))
    curve_html = '<div class="curve"><b>Curve (nonland, by MV):</b> ' + "".join(
        f"<span>{mv}: {curve[mv]}</span>" for mv in range(0, max(curve) + 1) if curve[mv]) + "</div>"

    def tbl(label, rs, show_pt):
        total = sum(r[0] for r in rs)
        h = f"<h3>{label} ({total})</h3><table class=\"cards\"><tr><th></th><th>Card</th><th>Cost</th><th>MV</th>"
        h += "<th>Type</th>" + ("<th>P/T</th>" if show_pt else "") + "<th>Text</th></tr>"
        for n, cn, c in rs:
            pt = f"{c.get('power')}/{c.get('toughness')}" if show_pt else None
            h += (f'<tr><td class="n">{n}</td><td>{e(cn)}</td><td class="cost">{e(cost(c))}</td>'
                  f'<td class="pt">{int(c.get("cmc", 0))}</td><td>{e(c["type_line"])}</td>'
                  + (f'<td class="pt">{e(pt)}</td>' if show_pt else "")
                  + f'<td class="txt">{e(oracle_text(c))}</td></tr>')
        return h + "</table>"

    land_line = ", ".join(f"{n} {cn}" for n, cn, _ in rows["land"])
    sheet = (
        f"<h1>{e(name)}</h1>"
        f'<p class="sub">{" and ".join(COLOR_NAMES[x] for x in cols)} · 60 cards · '
        f"{sum(r[0] for r in rows['creature'])} creatures, {sum(r[0] for r in rows['spell'])} spells, "
        f"{sum(r[0] for r in rows['land'])} lands</p>"
        f"<p>{ABOUT[name]}</p>" + curve_html
        + tbl("Creatures", rows["creature"], True)
        + tbl("Spells", rows["spell"], False)
        + f"<h3>Lands ({sum(r[0] for r in rows['land'])})</h3><p>{e(land_line)} (basic lands)</p>"
    )
    deck_sheets.append(sheet)

# combined pull list
pull = Counter()
for cards in decks.values():
    pull.update(cards)
pull_rows = sorted(pull.items(), key=lambda kv: kv[0])
basics = {"Plains", "Island", "Swamp", "Mountain", "Forest"}
pl = ('<h1>Pull List: all five decks</h1><p class="sub">Total copies needed to build all five decks at once, '
      "alphabetical. Lands are basics.</p>" + index_cols(
          [(str(n), cn) for cn, n in pull_rows if cn not in basics], "cols") +
      "<h3>Basic lands</h3><p>" + ", ".join(f"{pull[b]} {b}" for b in sorted(basics) if pull[b]) + "</p>"
      f"<p>{sum(n for cn, n in pull_rows if cn not in basics)} nonland cards ({len([1 for cn, _ in pull_rows if cn not in basics])} "
      f"distinct) and {sum(pull[b] for b in basics)} basic lands.</p>")
deck_sheets.append(pl)

(HERE / "starter-decks.html").write_text(page("Five Starter Decks", deck_sheets), encoding="utf-8")

print(f"glossary: {len(ABILITIES)} abilities, {len(ACTIONS)} actions, index {len(other_702)} x 702 + "
      f"{len(other_701)} x 701")
print("unverified CR numbers:", unverified or "none")
sys.exit(1 if unverified else 0)

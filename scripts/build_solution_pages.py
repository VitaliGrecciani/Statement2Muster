"""Regenerate the four static guides from the live home page and the German copy.

Run python scripts/build_solution_pages.py after editing either input.
The deployment serves plain HTML. It needs no runtime template requests.
"""
from __future__ import annotations

import argparse
import json
from html import escape
from pathlib import Path
import re
from textwrap import indent

ROOT = Path(__file__).resolve().parents[1]
LANDING = ROOT / "landing"
BASE = "https://www.statement2muster.com/"


def between(text: str, start: str, end: str) -> str:
    first = text.index(start)
    return text[first:text.index(end, first)]


def replace_one(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise ValueError(f"Expected one template marker {old!r}")
    return text.replace(old, new)


def render_head(home, slug, page, faq):
    head = home[:home.index("  <!-- Structured Data")]
    title = page["title"] + " • Statement2Muster"
    url = BASE + slug
    head = re.sub(r"<title>.*?</title>", f"<title>{escape(title)}</title>", head)
    for field, content in (
        ("description", page["description"]), ("og:description", page["description"]),
        ("twitter:description", page["description"]), ("og:title", title),
        ("twitter:title", title), ("og:url", url),
    ):
        head, count = re.subn(
            rf'((?:name|property)="{re.escape(field)}" content=")[^"]*',
            lambda m: m[1] + escape(content), head,
        )
        if count != 1:
            raise ValueError(f"Missing or duplicate meta tag {field}")
    head = replace_one(head, f'rel="canonical" href="{BASE}"', f'rel="canonical" href="{url}"')
    graph = json.loads(between(home, '<script type="application/ld+json">', '</script>').split('>', 1)[1])
    app = next(item for item in graph["@graph"] if item["@type"] == "WebApplication")
    app.update({"@id": url + "#software", "url": url, "name": title, "description": page["description"]})
    questions = [
        {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}}
        for q, a in faq
    ]
    graph["@graph"] = [app, {"@type": "FAQPage", "@id": url + "#faq", "mainEntity": questions}]
    schema = json.dumps(graph, indent=2, ensure_ascii=False).replace("<", r"\u003c")
    return head + '  <script type="application/ld+json">\n' + indent(schema, "  ") + '\n  </script>\n</head>\n'


def illustration(home, page):
    source = between(home, '        <!-- Illustration: Saldenabgleich -->', '    </section>')
    icons = re.findall(r"<svg .*?</svg>", source)
    rows = []
    for pos, (label, value) in enumerate(page["rows"]):
        modifier = " s2m-row--total" if pos == len(page["rows"]) - 1 else ""
        rows.append(f'              <div class="s2m-row{modifier}"><span>{escape(label)}</span>'
                    f'<span class="s2m-num">{escape(value)}</span></div>')
    return f"""        <div class="s2m-panel s2m-panel--{escape(page['color'])}">
          <div class="s2m-scene s2m-scene--lg" role="group" aria-label="Beispiel mit Musterdaten">
            <div class="s2m-chip">{icons[0]}{escape(page['file'])}</div>
            <div class="s2m-float">
              <div class="s2m-float__title">{escape(page['sample'])}<small>Beispiel</small></div>
{chr(10).join(rows)}
            </div>
            <div class="s2m-chip s2m-chip--success">{icons[-1]}{escape(page['chip'])}</div>
          </div>
        </div>
      </div>
    </section>

"""


def render_guide(page):
    cards = []
    for i, (title, body) in enumerate(page["steps"], 1):
        cards.append(f"""          <div class="s2m-info">
            <span class="s2m-eyebrow">Schritt 0{i}</span>
            <h3>{escape(title)}</h3>
            <p>{escape(body)}</p>
          </div>""")
    return f"""    <section id="anleitung" class="s2m-section">
      <div class="s2m-container">
        <div class="s2m-section-head">
          <span class="s2m-eyebrow">Anleitung</span>
          <h2 class="s2m-h2">{escape(page['section'])}</h2>
        </div>
        <div class="s2m-info-grid" id="vorteile">
{chr(10).join(cards)}
        </div>
        <a class="s2m-btn s2m-btn--secondary" href="#demo">Zum Konverter</a>
      </div>
    </section>

"""


def render_faq(faq):
    items = []
    for question, answer in faq:
        items.append(f"""          <div class="faq-item">
            <button type="button" class="faq-question"><span>{escape(question)}</span><span class="faq-arrow" aria-hidden="true"></span></button>
            <div class="faq-answer"><p>{escape(answer)}</p></div>
          </div>""")
    return f"""    <section id="faq" class="s2m-section s2m-section--sunk">
      <div class="s2m-container">
        <div class="s2m-section-head s2m-section-head--center">
          <span class="s2m-eyebrow">Fragen und Antworten</span>
          <h2 class="s2m-h2">Häufige Fragen</h2>
        </div>
        <div class="s2m-faq">
{chr(10).join(items)}
        </div>
      </div>
    </section>
  </main>

"""


def render(home, slug, page):
    faq = page["faq"] + [
        ("Kann ich den Konverter ohne Konto ausprobieren?",
         "Ja. Mit „Muster-Auszug laden“ sehen Sie 14 Beispielbuchungen ohne Anmeldung. Für eigene Auszüge melden Sie sich an. Die ersten drei Auszüge sind kostenlos."),
        ("Wo werden eigene Auszüge verarbeitet?",
         "Die Online-Verarbeitung erfolgt im Arbeitsspeicher auf einem Server in Nürnberg. Das Ergebnis ist bis zu zehn Minuten verfügbar. Kontoinformationen und technische Protokolle haben eigene Speicherfristen."),
        ("Was mache ich, wenn mein Tarif nach der Zahlung nicht aktiv ist?",
         "Ihr Tarif wird automatisch freigeschaltet, sobald Stripe die Zahlung bestätigt. Melden Sie sich mit der bei Stripe verwendeten E-Mail-Adresse an. Fehlt der Tarif trotzdem, zahlen Sie bitte nicht erneut. Kontaktieren Sie support@statement2muster.com ohne Auszüge, Anmeldecodes oder Zahlungsdaten."),
    ]
    body = between(home, "<body>", "        <!-- Illustration: Saldenabgleich -->")
    body = replace_one(body, "<body>", '<body class="s2m-guide">')
    body = replace_one(body, '<a href="#features">Funktionen</a>', '<a href="/">Startseite</a>')
    body = replace_one(body, '<a href="#calculator">Ersparnis</a>', '<a href="#anleitung">Anleitung</a>')
    body = replace_one(body, 'href="#security"', 'href="/#security"')
    body = replace_one(body, 'href="#pricing"', 'href="/#pricing"')
    body = replace_one(body, 'href="#features"', 'href="#anleitung"')
    body = replace_one(body, 'So wird geprüft', 'Zur Anleitung')
    body = replace_one(body, 'Aufbereiten · Prüfen · Exportieren', escape(page["topic"]))
    headline = escape(page["headline"]).replace("&lt;em&gt;", "<em>").replace("&lt;/em&gt;", "</em>")
    body = re.sub(r'<h1 class="s2m-h1">.*?</h1>', f'<h1 class="s2m-h1">{headline}</h1>', body)
    body = re.sub(r'<p class="s2m-lead">.*?</p>', f'<p class="s2m-lead">{escape(page["intro"])}</p>', body)
    converter = between(home, '    <!-- Live demo -->', '    <!-- Export formats -->')
    if slug == "bmd-konverter":
        for tag in ("input", "option"):
            token = "checked" if tag == "input" else "selected"
            converter = replace_one(converter, f'value="datev" {token}', 'value="datev"')
            prefix = 'input type="radio" name="landing-export-format"' if tag == 'input' else 'option'
            marker = f'<{prefix} value="bmd_bankauszug"'
            converter = replace_one(converter, marker, marker + " " + token)
        converter = replace_one(converter, "DATEV CSV herunterladen", "BMD Bankauszug (22 Sp.) laden")
    tail = home[home.index("  <!-- Account sign-in -->"):]
    for section in ("features", "calculator", "pricing"):
        tail = tail.replace(f'href="#{section}"', f'href="/#{section}"')
    tail = replace_one(tail, f'href="/{slug}"', f'href="/{slug}" aria-current="page"')
    return (render_head(home, slug, page, faq) + body + illustration(home, page) +
            converter + render_guide(page) + render_faq(faq) + tail)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Fail if any guide is out of sync")
    args = parser.parse_args()
    home = (LANDING / "index.html").read_text(encoding="utf-8")
    pages = json.loads(Path(__file__).with_name("solutions.de.json").read_text(encoding="utf-8-sig"))
    routes = {"amex-datev", "wise-datev", "paypal-datev", "bmd-konverter"}
    if pages.keys() != routes:
        raise ValueError("Unexpected guide routes")
    changes = []
    for slug, page in pages.items():
        dest = LANDING / f"{slug}.html"
        content = render(home, slug, page)
        if not dest.exists() or dest.read_text(encoding="utf-8") != content:
            changes.append(dest.name)
            if not args.check:
                dest.write_text(content, encoding="utf-8", newline="\n")
    if changes and args.check:
        raise SystemExit("Run python scripts/build_solution_pages.py to update " + ", ".join(changes))
    print("Synchronized", len(pages), "solution pages")


if __name__ == "__main__":
    main()

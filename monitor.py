#!/usr/bin/env python3
"""Daily monitor for MPZP Osielsko IV (12 MNW) across BIP XML/HTML and e-mapa."""

from __future__ import annotations

import datetime
import hashlib
import html
import json
import os
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Warsaw")
ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "state.json"
INDEX_FILE = ROOT / "index.html"
REPORT_FILE = ROOT / "report.md"

BIP_XML_URLS = [
    "https://bip.osielsko.pl/artykuly/1431/xml",
    "https://bip.osielsko.pl/artykuly/1431/osielsko-iv/xml",
]
BIP_HTML_URL = "https://bip.osielsko.pl/artykuly/1431"
EMAPA_11942_URL = "https://osielsko.e-mapa.net/legislacja/mpzp/11942.html"
EMAPA_WYKAZ_URL = "https://osielsko.e-mapa.net/wykazplanow/"

USER_AGENT = "Mozilla/5.0 (compatible; MPZP-Osielsko-IV-Monitor/1.0)"
MONTHS_PL_GEN = [
    "stycznia", "lutego", "marca", "kwietnia", "maja", "czerwca",
    "lipca", "sierpnia", "września", "października", "listopada", "grudnia",
]


def fetch_text(url: str, timeout: int = 25) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
        return data.decode(charset, errors="replace")


def normalize_date(raw: str, fallback: str) -> str:
    raw = (raw or "").strip()
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", raw)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", raw)
    if m:
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    return fallback


def format_date_pl(dt: datetime.datetime) -> str:
    return f"{dt.day} {MONTHS_PL_GEN[dt.month - 1]} {dt.year}"


def format_date_dot(iso: str) -> str:
    parts = iso.split("-")
    if len(parts) == 3:
        return f"{parts[2]}.{parts[1]}.{parts[0]}"
    return iso


def parse_bip_xml(today_iso: str) -> tuple[dict[str, dict], str | None]:
    last_err = None
    for url in BIP_XML_URLS:
        try:
            raw = fetch_text(url)
            # Fix malformed <?phpxml header used by BIP Osielsko
            cleaned = re.sub(r"^\s*<\?phpxml", "<?xml", raw, count=1, flags=re.IGNORECASE)
            # Strip any leading BOM or garbage before <?xml or <
            first_tag = cleaned.find("<")
            if first_tag > 0:
                cleaned = cleaned[first_tag:]
            root = ET.fromstring(cleaned)
            articles: dict[str, dict] = {}
            for elem in root.iter():
                tag = elem.tag.lower().split("}")[-1]
                if tag in ("item", "artykul", "article", "entry"):
                    title = ""
                    link = ""
                    date_str = ""
                    art_id = ""
                    for child in elem:
                        ctag = child.tag.lower().split("}")[-1]
                        text = (child.text or "").strip()
                        if ctag in ("title", "tytul", "nazwa") and text:
                            title = html.unescape(text)
                        elif ctag in ("link", "url", "adres") and text:
                            link = text
                        elif ctag in ("pubdate", "date", "data", "data_publikacji", "updated") and text:
                            date_str = text
                        elif ctag in ("id", "guid") and text:
                            art_id = text
                    m = re.search(r"/artykul/1431/(\d+)", link)
                    if m:
                        aid = m.group(1)
                    elif art_id.isdigit():
                        aid = art_id
                    else:
                        continue
                    if link and not link.startswith("http"):
                        link = f"https://bip.osielsko.pl/{link.lstrip('/')}"
                    articles[aid] = {
                        "date": normalize_date(date_str, today_iso),
                        "title": title or f"Wpis BIP #{aid}",
                        "url": link or f"https://bip.osielsko.pl/artykul/1431/{aid}",
                    }
            return articles, None
        except Exception as exc:
            last_err = f"{url}: {exc}"
    return {}, last_err


def parse_bip_html(today_iso: str) -> tuple[dict[str, dict], str | None]:
    try:
        page = fetch_text(BIP_HTML_URL)
    except Exception as exc:
        return {}, f"{BIP_HTML_URL}: {exc}"

    articles: dict[str, dict] = {}
    pattern = re.compile(
        r'href=["\']((?:https?://bip\.osielsko\.pl)?/artykul/1431/(\d+)[^"\']*)["\'][^>]*>(.*?)</a>',
        re.IGNORECASE | re.DOTALL,
    )
    for m in pattern.finditer(page):
        href, aid, raw_title = m.group(1), m.group(2), m.group(3)
        title = re.sub(r"<[^>]+>", " ", raw_title)
        title = re.sub(r"\s+", " ", html.unescape(title)).strip()
        if not title or len(title) < 3:
            continue
        url = href if href.startswith("http") else f"https://bip.osielsko.pl{href}"
        # Try to find a nearby date in the surrounding snippet
        snippet = page[max(0, m.start() - 200):min(len(page), m.end() + 200)]
        date_iso = normalize_date(snippet, today_iso)
        if aid not in articles:
            articles[aid] = {"date": date_iso, "title": title, "url": url}
    return articles, None


def check_emapa(url: str, filter_keyword: str | None = None) -> tuple[str, str | None]:
    try:
        page = fetch_text(url)
    except Exception as exc:
        return "", f"{url}: {exc}"

    # Strip scripts, styles, and volatile whitespace/timestamps
    cleaned = re.sub(r"<script[^>]*>.*?</script>", "", page, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"<style[^>]*>.*?</style>", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<[^>]+>", "\n", cleaned)
    lines = [re.sub(r"\s+", " ", html.unescape(line)).strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    if filter_keyword:
        matched = [line for line in lines if filter_keyword.lower() in line.lower() or "11942" in line]
        payload = "\n".join(matched) if matched else "\n".join(lines[:50])
    else:
        payload = "\n".join(lines)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return digest, None


def update_index_html(now: datetime.datetime, auto_events: list[dict]) -> None:
    if not INDEX_FILE.exists():
        return
    content = INDEX_FILE.read_text(encoding="utf-8")

    # 1. Update verified date
    verified_pl = format_date_pl(now)
    content = re.sub(
        r"<!-- AUTO_VERIFIED_DATE_START -->.*?<!-- AUTO_VERIFIED_DATE_END -->",
        f"<!-- AUTO_VERIFIED_DATE_START -->{verified_pl}<!-- AUTO_VERIFIED_DATE_END -->",
        content,
        flags=re.DOTALL,
    )

    # 2. Update AUTO_BIP_DOCS section
    doc_blocks = []
    for ev in auto_events:
        if ev.get("source") == "bip":
            safe_url = html.escape(ev["url"], quote=True)
            safe_title = html.escape(ev["title"])
            dot_date = format_date_dot(ev["date"])
            doc_blocks.append(
                f'        <a href="{safe_url}" target="_blank" rel="noopener noreferrer"\n'
                f'           class="p-2.5 rounded-lg bg-[var(--primary)]/10 border border-[var(--primary)]/40 hover:border-[var(--primary)] transition flex items-center justify-between gap-2">\n'
                f'          <span class="truncate"><span class="font-mono text-[var(--primary)] mr-1.5">{dot_date}</span>{safe_title}</span>\n'
                f'          <span class="text-[var(--link)] shrink-0">↗</span>\n'
                f'        </a>'
            )
    docs_inner = ("\n" + "\n".join(doc_blocks) + "\n        ") if doc_blocks else "\n        "
    content = re.sub(
        r"<!-- AUTO_BIP_DOCS_START -->.*?<!-- AUTO_BIP_DOCS_END -->",
        f"<!-- AUTO_BIP_DOCS_START -->{docs_inner}<!-- AUTO_BIP_DOCS_END -->",
        content,
        flags=re.DOTALL,
    )

    # 3. Update AUTO_EVENTS in JS (feeds calendar + timeline)
    js_items = []
    for ev in auto_events:
        js_obj = {
            "date": ev["date"],
            "title": ev["title"],
            "desc": ev.get("desc", "Nowy wpis wykryty przez automatyczny monitoring."),
            "type": ev.get("type", "bip"),
            "badge": ev.get("badge", "Nowy wpis"),
            "url": ev.get("url", ""),
        }
        js_items.append("      " + json.dumps(js_obj, ensure_ascii=False))
    events_inner = ("\n" + ",\n".join(js_items) + "\n      ") if js_items else "\n      "
    content = re.sub(
        r"/\* AUTO_EVENTS_START \*/.*?/\* AUTO_EVENTS_END \*/",
        f"/* AUTO_EVENTS_START */{events_inner}/* AUTO_EVENTS_END */",
        content,
        flags=re.DOTALL,
    )

    INDEX_FILE.write_text(content, encoding="utf-8")


def main() -> int:
    now = datetime.datetime.now(TZ)
    today_iso = now.strftime("%Y-%m-%d")

    if STATE_FILE.exists():
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    else:
        state = {"bip_articles": {}, "auto_events": [], "emapa_11942_hash": "", "emapa_wykaz_hash": ""}

    known_bip: dict[str, dict] = state.get("bip_articles", {})
    auto_events: list[dict] = state.get("auto_events", [])

    changes: list[str] = []
    errors: list[str] = []

    # 1. BIP XML & HTML
    xml_articles, xml_err = parse_bip_xml(today_iso)
    if xml_err:
        errors.append(f"BIP XML: {xml_err}")

    html_articles, html_err = parse_bip_html(today_iso)
    if html_err:
        errors.append(f"BIP HTML: {html_err}")

    merged_bip = {**html_articles, **xml_articles}
    for aid, info in sorted(merged_bip.items(), key=lambda kv: int(kv[0]), reverse=True):
        if aid not in known_bip:
            known_bip[aid] = info
            changes.append(f"- **Nowy wpis BIP ({info['date']})**: [{info['title']}]({info['url']})")
            auto_events.insert(0, {
                "date": info["date"],
                "title": info["title"],
                "desc": "Nowy dokument wykryty automatycznie w BIP Gminy Osielsko.",
                "type": "bip",
                "badge": "Nowy BIP",
                "url": info["url"],
                "source": "bip",
            })

    # 2. e-mapa 11942.html
    h11942, err11942 = check_emapa(EMAPA_11942_URL)
    if err11942:
        errors.append(f"e-mapa 11942: {err11942}")
    elif h11942:
        prev_h = state.get("emapa_11942_hash", "")
        if prev_h and prev_h != h11942:
            changes.append(f"- **Zmiana na e-mapa (11942.html)**: zaktualizowano treść karty APP ([11942.html]({EMAPA_11942_URL}))")
            auto_events.insert(0, {
                "date": today_iso,
                "title": "Aktualizacja karty legislacyjnej APP (11942) w e-mapa",
                "desc": "Wykryto zmianę treści na stronie osielsko.e-mapa.net/legislacja/mpzp/11942.html.",
                "type": "bip",
                "badge": "e-mapa",
                "url": EMAPA_11942_URL,
                "source": "emapa",
            })
        state["emapa_11942_hash"] = h11942

    # 3. e-mapa wykazplanow/
    hwykaz, errwykaz = check_emapa(EMAPA_WYKAZ_URL, filter_keyword="osielsko iv")
    if errwykaz:
        errors.append(f"e-mapa wykazplanow: {errwykaz}")
    elif hwykaz:
        prev_w = state.get("emapa_wykaz_hash", "")
        if prev_w and prev_w != hwykaz:
            changes.append(f"- **Zmiana w rejestrze planów e-mapa**: zaktualizowano wpis dla Osielsko IV ([wykazplanow/]({EMAPA_WYKAZ_URL}))")
            auto_events.insert(0, {
                "date": today_iso,
                "title": "Aktualizacja wpisu MPZP Osielsko IV w rejestrze e-mapa",
                "desc": "Wykryto zmianę na stronie osielsko.e-mapa.net/wykazplanow/.",
                "type": "bip",
                "badge": "Rejestr e-mapa",
                "url": EMAPA_WYKAZ_URL,
                "source": "emapa",
            })
        state["emapa_wykaz_hash"] = hwykaz

    state["last_checked"] = now.isoformat(timespec="seconds")
    state["bip_articles"] = known_bip
    state["auto_events"] = auto_events

    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    update_index_html(now, auto_events)

    changed = len(changes) > 0
    if changed:
        header = f"🔔 ZMIANA w MPZP Osielsko IV (12 MNW) — {now.strftime('%d.%m.%Y %H:%M')} Europe/Warsaw"
        body_lines = [header, "", "Wykryte zmiany:", *changes]
    else:
        header = f"✅ Brak zmian w MPZP Osielsko IV (12 MNW) — {now.strftime('%d.%m.%Y %H:%M')} Europe/Warsaw"
        body_lines = [header, "", f"Sprawdzono: BIP XML ({len(xml_articles)} wpisów), BIP HTML ({len(html_articles)} wpisów), e-mapa (11942.html i wykazplanow/)."]

    if errors:
        body_lines += ["", "⚠️ Uwagi techniczne podczas pobierania:", *[f"- {e}" for e in errors]]

    report = "\n".join(body_lines) + "\n"
    REPORT_FILE.write_text(report, encoding="utf-8")
    print(report)

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(report + "\n")

    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as fh:
            fh.write(f"changed={'true' if changed else 'false'}\n")
            fh.write(f"date={today_iso}\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

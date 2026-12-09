#!/usr/bin/env python3
"""
Monitor recensioni app HeyLight - App Store (iOS) e Google Play (Android).

Ogni esecuzione:
  1. scarica le recensioni più recenti dai due store
  2. le aggiunge allo storico locale (reviews.json)
  3. invia un alert per ogni NUOVA recensione sotto la soglia di stelle
  4. rigenera la dashboard (dashboard.html)

Uso:
  python monitor_recensioni.py            # esecuzione normale
  python monitor_recensioni.py --test-alert   # invia un alert di prova
  python monitor_recensioni.py --demo         # dati di esempio, senza rete
"""
import argparse
import datetime as dt
import json
import os
import platform
import subprocess
import sys
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG_FILE = BASE / "config.json"
STORE_FILE = BASE / "reviews.json"
DASHBOARD_FILE = BASE / "dashboard.html"
TEMPLATE_FILE = BASE / "dashboard_template.html"
LOG_FILE = BASE / "monitor.log"

DEFAULT_CONFIG = {
    "ios_app_id": "6466825865",
    "android_package": "it.compass.pagolight",
    "country": "it",
    "lang": "it",
    "soglia_stelle": 4,              # alert se voto < soglia
    "ios_pagine_rss": 10,            # max 10 pagine x 50 recensioni
    "android_max_recensioni": 300,
    "notifica_desktop": True,
    "teams_webhook_url": "",         # facoltativo: URL webhook/Workflow Teams
    "apri_dashboard_su_alert": False,
}

UA = {"User-Agent": "Mozilla/5.0 (HeyLight review monitor)"}


# ----------------------------------------------------------------- utility
def log(msg):
    line = f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


IN_GITHUB = bool(os.environ.get("GITHUB_ACTIONS"))


def load_config():
    if not CONFIG_FILE.exists():
        CONFIG_FILE.write_text(json.dumps(DEFAULT_CONFIG, indent=2, ensure_ascii=False), encoding="utf-8")
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    if IN_GITHUB:
        cfg["notifica_desktop"] = False
        cfg["apri_dashboard_su_alert"] = False
    if os.environ.get("TEAMS_WEBHOOK_URL"):
        cfg["teams_webhook_url"] = os.environ["TEAMS_WEBHOOK_URL"]
    return cfg


def http_json(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


# ----------------------------------------------------------------- iOS
def fetch_ios(cfg):
    """Feed RSS pubblico Apple: fino a 500 recensioni più recenti, con voto."""
    out = []
    app_id, cc = cfg["ios_app_id"], cfg["country"]
    for page in range(1, int(cfg["ios_pagine_rss"]) + 1):
        url = (f"https://itunes.apple.com/{cc}/rss/customerreviews/"
               f"page={page}/id={app_id}/sortby=mostrecent/json")
        try:
            data = http_json(url)
        except Exception as e:
            log(f"iOS pagina {page}: {e}")
            break
        entries = data.get("feed", {}).get("entry", [])
        if isinstance(entries, dict):
            entries = [entries]
        entries = [e for e in entries if "im:rating" in e]
        if not entries:
            break
        for e in entries:
            out.append({
                "id": "ios-" + e["id"]["label"],
                "store": "iOS",
                "autore": e.get("author", {}).get("name", {}).get("label", ""),
                "data": e.get("updated", {}).get("label", "")[:19],
                "voto": int(e["im:rating"]["label"]),
                "titolo": e.get("title", {}).get("label", ""),
                "testo": e.get("content", {}).get("label", ""),
                "versione": e.get("im:version", {}).get("label", ""),
                "risposta": "",
            })
    summary = {}
    try:
        lk = http_json(f"https://itunes.apple.com/lookup?id={app_id}&country={cc}")
        if lk.get("results"):
            r = lk["results"][0]
            summary = {"voto_medio": r.get("averageUserRating"),
                       "n_valutazioni": r.get("userRatingCount"),
                       "versione": r.get("version")}
    except Exception as e:
        log(f"iOS lookup: {e}")
    return out, summary


# ----------------------------------------------------------------- Android
def fetch_android(cfg):
    try:
        from google_play_scraper import Sort, app, reviews
    except ImportError:
        log("Manca google-play-scraper: esegui  pip install google-play-scraper")
        return [], {}
    pkg, cc, lang = cfg["android_package"], cfg["country"], cfg["lang"]
    out = []
    try:
        res, _ = reviews(pkg, lang=lang, country=cc, sort=Sort.NEWEST,
                         count=int(cfg["android_max_recensioni"]))
        for r in res:
            at = r.get("at")
            out.append({
                "id": "and-" + r["reviewId"],
                "store": "Android",
                "autore": r.get("userName", ""),
                "data": at.strftime("%Y-%m-%dT%H:%M:%S") if at else "",
                "voto": int(r.get("score") or 0),
                "titolo": "",
                "testo": r.get("content") or "",
                "versione": r.get("reviewCreatedVersion") or r.get("appVersion") or "",
                "risposta": r.get("replyContent") or "",
            })
    except Exception as e:
        log(f"Android recensioni: {e}")
    summary = {}
    try:
        a = app(pkg, lang=lang, country=cc)
        summary = {"voto_medio": a.get("score"), "n_valutazioni": a.get("ratings"),
                   "versione": a.get("version")}
    except Exception as e:
        log(f"Android dettagli app: {e}")
    return out, summary


# ----------------------------------------------------------------- alert
def notify_desktop(title, msg):
    system = platform.system()
    try:
        if system == "Windows":
            ps = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] > $null;"
                "$t=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
                "$x=$t.GetElementsByTagName('text');"
                f"$x.Item(0).AppendChild($t.CreateTextNode({ps_quote(title)}))>$null;"
                f"$x.Item(1).AppendChild($t.CreateTextNode({ps_quote(msg)}))>$null;"
                "$n=[Windows.UI.Notifications.ToastNotification]::new($t);"
                "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Monitor recensioni HeyLight').Show($n);"
            )
            subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, timeout=30)
        elif system == "Darwin":
            script = f'display notification {as_quote(msg)} with title {as_quote(title)} sound name "Glass"'
            subprocess.run(["osascript", "-e", script], capture_output=True, timeout=30)
        else:
            subprocess.run(["notify-send", title, msg], capture_output=True, timeout=30)
    except Exception as e:
        log(f"Notifica desktop non inviata: {e}")


def ps_quote(s):
    return "'" + s.replace("'", "''")[:250] + "'"


def as_quote(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"')[:250] + '"'


def notify_teams(url, rev):
    stars = "★" * rev["voto"] + "☆" * (5 - rev["voto"])
    body = {
        "type": "message",
        "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": {
                "type": "AdaptiveCard", "version": "1.4",
                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                "body": [
                    {"type": "TextBlock", "weight": "Bolder", "size": "Medium",
                     "text": f"Recensione {rev['voto']}★ su {rev['store']} - HeyLight"},
                    {"type": "TextBlock", "text": f"{stars}  ·  {rev['autore']}  ·  {rev['data'][:10]}  ·  v{rev['versione'] or 'n.d.'}",
                     "isSubtle": True, "wrap": True},
                    {"type": "TextBlock", "text": rev["titolo"], "weight": "Bolder", "wrap": True},
                    {"type": "TextBlock", "text": rev["testo"][:1500], "wrap": True},
                ],
            },
        }],
    }
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=30)
    except Exception as e:
        log(f"Teams non inviato: {e}")


def notify_github_issue(rev):
    """Apre una issue nel repository: GitHub la notifica via email e app mobile."""
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not (token and repo):
        return
    stars = "★" * rev["voto"] + "☆" * (5 - rev["voto"])
    title = f"{rev['voto']}★ {rev['store']} – {(rev['titolo'] or rev['testo'])[:70]}"
    body = (f"**{stars}** · {rev['store']} · {rev['autore']} · {rev['data'][:10]} · versione {rev['versione'] or 'n.d.'}\n\n"
            + (f"### {rev['titolo']}\n\n" if rev["titolo"] else "")
            + f"{rev['testo']}\n\n"
            + (f"> Risposta sviluppatore: {rev['risposta']}\n" if rev.get("risposta") else ""))
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/issues",
        data=json.dumps({"title": title, "body": body,
                         "labels": [f"{rev['voto']} stelle", rev["store"]]}).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json", **UA})
    try:
        urllib.request.urlopen(req, timeout=30)
    except Exception as e:
        log(f"Issue GitHub non creata: {e}")


def send_alerts(cfg, new_bad):
    if not new_bad:
        return
    for r in new_bad:
        log(f"ALERT {r['store']} {r['voto']}★ {r['autore']}: {r['testo'][:120]}")
        if cfg.get("teams_webhook_url"):
            notify_teams(cfg["teams_webhook_url"], r)
        if IN_GITHUB:
            notify_github_issue(r)
    if cfg.get("notifica_desktop"):
        if len(new_bad) == 1:
            r = new_bad[0]
            notify_desktop(f"HeyLight: recensione {r['voto']}★ su {r['store']}",
                           (r["titolo"] + " - " if r["titolo"] else "") + r["testo"])
        else:
            n_ios = sum(r["store"] == "iOS" for r in new_bad)
            notify_desktop(f"HeyLight: {len(new_bad)} nuove recensioni sotto {cfg['soglia_stelle']}★",
                           f"iOS {n_ios} · Android {len(new_bad) - n_ios}. Apri la dashboard per i dettagli.")
    if cfg.get("apri_dashboard_su_alert"):
        import webbrowser
        webbrowser.open(DASHBOARD_FILE.as_uri())


# ----------------------------------------------------------------- storico
def load_store():
    if STORE_FILE.exists():
        return json.loads(STORE_FILE.read_text(encoding="utf-8"))
    return {"reviews": {}, "summary": {}, "snapshots": [], "first_run_done": False}


def save_store(store):
    tmp = STORE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(store, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, STORE_FILE)


def merge(store, fetched, soglia):
    now = dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    new_bad = []
    for r in fetched:
        old = store["reviews"].get(r["id"])
        if old is None:
            r["visto_il"] = now
            store["reviews"][r["id"]] = r
            if r["voto"] and r["voto"] < soglia:
                new_bad.append(r)
        else:  # aggiorna risposta / testo modificato
            for k in ("risposta", "testo", "voto", "titolo"):
                if r.get(k):
                    old[k] = r[k]
    return sorted(new_bad, key=lambda x: x["data"])


def build_dashboard(store, cfg):
    tpl = TEMPLATE_FILE.read_text(encoding="utf-8")
    payload = {
        "generato": dt.datetime.now().strftime("%d/%m/%Y %H:%M"),
        "soglia": cfg["soglia_stelle"],
        "summary": store.get("summary", {}),
        "snapshots": store.get("snapshots", [])[-400:],
        "reviews": sorted(store["reviews"].values(), key=lambda x: x["data"], reverse=True),
    }
    data = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    html = tpl.replace("/*__DATA__*/null", data)
    DASHBOARD_FILE.write_text(html, encoding="utf-8")
    (BASE / "index.html").write_text(html, encoding="utf-8")  # pagina GitHub Pages


# ----------------------------------------------------------------- main
def demo_data():
    import random
    random.seed(7)
    temi = [
        ("Errore tecnico all'accesso", "Dopo l'aggiornamento l'app mostra errore tecnico e non riesco ad entrare.", 1),
        ("Login in loop", "Inserisco il PIN e torna alla schermata iniziale, impossibile accedere.", 1),
        ("Assistenza inutile", "Ho chiamato l'assistenza ma non hanno risolto nulla.", 2),
        ("Rate poco chiare", "Non si capisce quali rate ho pagato e quali mancano.", 3),
        ("Carta digitale", "Attivare la carta nel wallet è stato complicato.", 3),
        ("Ottima", "App semplice e veloce, pago a rate senza problemi.", 5),
        ("Comoda", "Tengo traccia di tutti i pagamenti, molto utile.", 5),
        ("Buona", "Funziona bene, qualche lentezza.", 4),
    ]
    out = []
    now = dt.datetime.now()
    for i in range(160):
        t, txt, v = random.choice(temi)
        store = random.choice(["iOS", "Android"])
        if store == "Android" and v >= 4 and random.random() < .45:
            t, txt, v = temi[random.randint(0, 2)]
        d = now - dt.timedelta(days=random.randint(0, 120), hours=random.randint(0, 23))
        out.append({"id": f"demo-{i}", "store": store, "autore": f"Utente {i}",
                    "data": d.strftime("%Y-%m-%dT%H:%M:%S"), "voto": v,
                    "titolo": t if store == "iOS" else "", "testo": txt,
                    "versione": random.choice(["1.0.27", "1.0.28", "1.0.29"]), "risposta": ""})
    return out, {"iOS": {"voto_medio": 4.5, "n_valutazioni": 530, "versione": "1.0.29"},
                 "Android": {"voto_medio": 3.2, "n_valutazioni": 840, "versione": "1.0.29"}}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-alert", action="store_true")
    ap.add_argument("--demo", action="store_true")
    args = ap.parse_args()
    cfg = load_config()

    if args.test_alert:
        send_alerts(cfg, [{"store": "Android", "voto": 2, "autore": "Test", "data": dt.datetime.now().isoformat(),
                           "versione": "test", "titolo": "Alert di prova",
                           "testo": "Se vedi questo messaggio gli alert funzionano."}])
        return

    store = load_store()
    if args.demo:
        fetched, summ = demo_data()
        store["summary"] = summ
    else:
        ios, s_ios = fetch_ios(cfg)
        android, s_and = fetch_android(cfg)
        log(f"Scaricate {len(ios)} recensioni iOS e {len(android)} Android")
        fetched = ios + android
        if s_ios:
            store["summary"]["iOS"] = s_ios
        if s_and:
            store["summary"]["Android"] = s_and

    new_bad = merge(store, fetched, cfg["soglia_stelle"])
    snap = {"ts": dt.datetime.now().strftime("%Y-%m-%dT%H:%M")}
    for k in ("iOS", "Android"):
        if store["summary"].get(k, {}).get("voto_medio") is not None:
            snap[k] = round(float(store["summary"][k]["voto_medio"]), 3)
    store.setdefault("snapshots", []).append(snap)

    if not store.get("first_run_done"):
        # Primo avvio: carica lo storico senza inondare di alert
        log(f"Primo avvio: importate {len(store['reviews'])} recensioni nello storico, nessun alert inviato")
        store["first_run_done"] = True
        new_bad = []

    save_store(store)
    build_dashboard(store, cfg)
    send_alerts(cfg, new_bad)
    log(f"Fatto. Nuove recensioni sotto soglia: {len(new_bad)}. Dashboard: {DASHBOARD_FILE}")


if __name__ == "__main__":
    sys.exit(main())

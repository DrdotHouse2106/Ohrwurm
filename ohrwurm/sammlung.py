"""Kern: Abgleich, Wunschliste und Einsortieren. Alle Zugriffe auf die Datenbank laufen unter einer Sperre.
Anfragen an den Apple-Katalog (Netz, bis 30 s) laufen nie unter der Sperre, sonst ist der Dienst so lange taub."""
import http.client, json, os, re, shutil, sqlite3, threading, time, urllib.error, urllib.parse
from . import abgleich, apple, bestand, eingang

STAENDE = ("offen", "in_arbeit", "fehlgeschlagen", "erledigt")
APPLE_GRENZE = 20000   # Lieder je Konto
APPLE_JE_NACHT = int(os.environ.get("APPLE_JE_NACHT", "20"))         # so viele fehlende Lieder werden je Nacht und Konto gewünscht
APPLE_STUNDE = int(os.environ.get("APPLE_STUNDE", "2"))              # in dieser Stunde (Serverzeit)
APPLE_MIN_FREI_GB = int(os.environ.get("APPLE_MIN_FREI_GB", "200"))  # darunter wird nichts gewünscht (es kommen oft ganze Alben)


FASSUNGEN = {"drumless", "instrumental", "remix", "remixes", "live", "karaoke", "acapella", "acoustic", "demo"}


def _flach(t: str | None) -> str:
    """Albumname zum genauen Vergleich: „(10th Anniversary Edition)“ zählt, anders als bei abgleich.einfach."""
    return re.sub(r"[^a-z0-9]+", "", (t or "").lower())


class Sammlung:
    def __init__(self, daten: str, musik: list[str], ablage: str | None = None, eingang_ordner: str | None = None, land: str = "de"):
        os.makedirs(daten, exist_ok=True)
        self.db = sqlite3.connect(os.path.join(daten, "ohrwurm.db"), check_same_thread=False)
        self.sperre = threading.RLock()
        self.ablage_sperre = threading.Lock()   # eine Datei nach der anderen; immer vor `sperre` nehmen
        self.musik, self.ablage, self.eingang = musik, ablage or musik[0], eingang_ordner
        self.ersetzen = os.environ.get("ERSETZEN", "aus").lower() in ("an", "ja", "1", "true")
        self.katalog = apple.Katalog(self.db, land, sperre=self.sperre)
        self.bei_neuem_wunsch = []   # Rückrufe (Anschlüsse, Meldung nach außen)
        bestand.vorbereiten(self.db)
        self.db.execute("""CREATE TABLE IF NOT EXISTS wunsch (id INTEGER PRIMARY KEY, isrc TEXT, stand TEXT, text TEXT,
            anschluss TEXT, erstellt INTEGER, geaendert INTEGER, pfad TEXT, daten TEXT)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS folge (kid TEXT PRIMARY KEY, name TEXT, seit INTEGER,
            automatisch INTEGER, bekannt TEXT)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS neuheit (album_id TEXT PRIMARY KEY, kid TEXT, kuenstler TEXT, name TEXT,
            art TEXT, datum TEXT, cover TEXT, gefunden INTEGER, gesehen INTEGER DEFAULT 0)""")
        # Apple-Music-Mediathek (Schritt 5): Lieder aus der App, Stand nach dem Abgleich (offen, da, fehlt, gewuenscht, unklar)
        # Je Konto getrennt. Zeilen aus der Zeit davor gehören zum leeren Konto, das über den Wunsch-Dienst niemand sieht.
        spalten = [z[1] for z in self.db.execute("PRAGMA table_info(apple_lied)")]
        if spalten and "konto" not in spalten:
            self.db.execute("ALTER TABLE apple_lied RENAME TO apple_lied_alt")
        self.db.execute("""CREATE TABLE IF NOT EXISTS apple_lied (konto TEXT, schluessel TEXT, daten TEXT, listen TEXT,
            stand TEXT DEFAULT 'offen', info TEXT, pfad TEXT, PRIMARY KEY (konto, schluessel))""")
        if spalten and "konto" not in spalten:
            self.db.execute("INSERT INTO apple_lied SELECT '', schluessel, daten, listen, stand, info, pfad FROM apple_lied_alt")
            self.db.execute("DROP TABLE apple_lied_alt")
        # Wer Fehlendes nach und nach laden lässt, und wann zuletzt gewünscht wurde
        self.db.execute("CREATE TABLE IF NOT EXISTS apple_konto (konto TEXT PRIMARY KEY, laden INTEGER, zuletzt TEXT)")
        self.db.commit()
        self._apple_lauf = None

    # MARK: Katalog

    def lied_info(self, titel: dict, album: dict) -> dict:
        a, al = titel["attributes"], album["attributes"]
        genre = next((g for g in al.get("genreNames", []) if g not in ("Musik", "Music")), None)
        return {"apple_id": titel["id"], "isrc": a.get("isrc"), "titel": a["name"], "kuenstler": a.get("artistName", ""),
                "album": al["name"], "album_id": album["id"], "albumkuenstler": al.get("artistName"), "upc": al.get("upc"),
                "dauer": a.get("durationInMillis", 0) / 1000,
                "art": "single" if al.get("isSingle") else "zusammenstellung" if al.get("isCompilation") else "album",
                "jahr": (al.get("releaseDate") or "")[:4] or None, "nummer": a.get("trackNumber"), "cd": a.get("discNumber"),
                "genre": genre, "cover": (al.get("artwork") or {}).get("url", "").replace("{w}", "1000").replace("{h}", "1000") or None}

    def heimat(self, isrc: str, album: str | None = None) -> dict | None:
        """Veröffentlichung mit diesem ISRC: zuerst die mit gleichem Albumnamen wie in der Datei,
        sonst die früheste (keine Zusammenstellung), bei gleichem Datum die mit dem kürzesten Namen (keine „Edition“)."""
        k = self.katalog
        kandidaten = []
        for t in k.alle(f"/v1/catalog/{k.land}/songs?filter[isrc]={isrc}"):
            for ref in t.get("relationships", {}).get("albums", {}).get("data", []):
                j = k.hole(f"/v1/catalog/{k.land}/albums/{ref['id']}")
                if j:
                    al = j["data"][0]
                    a = al["attributes"]
                    kandidaten.append(((album is not None and _flach(a["name"]) != _flach(album), a.get("isCompilation", False),
                                        a.get("releaseDate") or "9999", len(a["name"])), t, al))
        return self.lied_info(*min(kandidaten, key=lambda x: x[0])[1:]) if kandidaten else None

    def erkennen(self, t: dict) -> dict | None:
        """Datei-Tags → Katalog-Lied (ISRC, sonst Suche: Titel, Künstler und, falls bekannt, Dauer müssen passen)."""
        if re.fullmatch(r"[A-Z0-9]{12}", t.get("isrc") or "") and (h := self.heimat(t["isrc"], t.get("album"))):
            return h
        if not t.get("titel"):
            return None
        k = self.katalog
        j = k.hole(f"/v1/catalog/{k.land}/search?" + urllib.parse.urlencode({"term": f"{t.get('kuenstler') or ''} {t['titel']}", "types": "songs", "limit": 10}))
        passend = [s["attributes"] for s in (j or {}).get("results", {}).get("songs", {}).get("data", [])
                   if abgleich.einfach(s["attributes"]["name"]) == abgleich.einfach(t["titel"])
                   and abgleich.kuenstler_passt(t.get("kuenstler"), s["attributes"]["name"], s["attributes"].get("artistName"))
                   and (not t.get("dauer") or abs(s["attributes"].get("durationInMillis", 0) / 1000 - t["dauer"]) <= 3)]
        # Gleiche Länge heißt nicht gleiche Fassung (z. B. Drumless): Albumname der Datei zuerst, Sonderfassungen zuletzt.
        erlaubt = set(re.split(r"[^a-z0-9]+", f"{t['titel']} {t.get('album') or ''}".lower()))
        def rang(a):
            woerter = set(re.split(r"[^a-z0-9]+", f"{a['name']} {a.get('albumName', '')}".lower()))
            return (bool(t.get("album")) and _flach(a.get("albumName")) != _flach(t["album"]), bool((FASSUNGEN & woerter) - erlaubt))
        a = min(passend, key=rang, default=None)
        return (a and a.get("isrc") and self.heimat(a["isrc"], a.get("albumName"))) or None

    def kuenstler_abgleich(self, kid: str):
        k = self.katalog
        kuenstler = k.kuenstler(kid)
        ansichten = {v: k.ansicht(kid, v) for v in abgleich.ART}
        veroeff = [(v, al, k.lieder(al["id"])) for v in abgleich.HEIMAT + ("compilation-albums", "live-albums") for al in ansichten[v]]
        name = abgleich.einfach(kuenstler["attributes"]["name"])
        lieder = [l for l in abgleich.lieder_sammeln(veroeff) if name in abgleich.einfach(l.kuenstler)]
        # Dateien des Künstlers (auch „feat.“, „Nachname, Vorname“) und alle mit passendem ISRC, z. B. auf Samplern.
        n = kuenstler["attributes"]["name"]
        muster = [f"%{n}%"] + ([f"%{n.split()[-1]}, {' '.join(n.split()[:-1])}%"] if " " in n else [])
        bedingung = " OR ".join(["kuenstler LIKE ? OR albumkuenstler LIKE ?"] * len(muster))
        isrcs = [l.isrc for l in lieder if l.isrc]
        dateien = {d["pfad"]: d for d in self._dateien(bedingung, tuple(m for m in muster for _ in (0, 1)))}
        for i in range(0, len(isrcs), 500):
            teil = isrcs[i:i + 500]
            dateien.update({d["pfad"]: d for d in self._dateien(f"isrc IN ({','.join('?' * len(teil))})", tuple(teil))})
        rest = abgleich.zuordnen(lieder, list(dateien.values()))
        return kuenstler, ansichten, lieder, rest

    # MARK: Bestand

    def _dateien(self, bedingung: str, werte: tuple) -> list[dict]:
        spalten = [s.strip() for s in bestand.SPALTEN.split(",")]
        with self.sperre:
            return [dict(zip(spalten, z)) for z in self.db.execute(f"SELECT {bestand.SPALTEN} FROM bestand WHERE {bedingung}", werte)]

    def vorhanden(self, info: dict) -> list[dict]:
        if info.get("isrc") and (d := self._dateien("isrc = ?", (info["isrc"],))):
            return d
        titel = abgleich.einfach(info["titel"])
        return [d for d in self._dateien("kuenstler LIKE ?", (f"%{info['kuenstler'].split(',')[0].split('&')[0].strip()}%",))
                if abgleich.einfach(d["titel"]) == titel and (not d["dauer"] or abs(d["dauer"] - info["dauer"]) <= 3)]

    # MARK: Apple-Music-Mediathek

    def apple_lieder(self, lieder: list[dict], konto: str = "") -> dict:
        """Lieder aus der Apple-Music-Mediathek übernehmen (Stapel bis 1000) und den Abgleich im Hintergrund starten.
        Schlüssel ist Titel|Künstler|Album; ein zweiter Lauf ergänzt nur Neues und die Wiedergabelisten."""
        with self.sperre:
            if self.db.execute("SELECT COUNT(*) FROM apple_lied WHERE konto = ?", (konto,)).fetchone()[0] + len(lieder) > APPLE_GRENZE:
                raise ValueError(f"mehr als {APPLE_GRENZE} Lieder")
            for l in lieder[:1000]:
                t = {"titel": str(l.get("titel") or "")[:300], "kuenstler": str(l.get("kuenstler") or "")[:300],
                     "album": str(l.get("album") or "")[:300] or None, "isrc": (str(l.get("isrc") or "").upper() or None),
                     "dauer": float(l["dauer"]) if isinstance(l.get("dauer"), (int, float)) else None}
                if not t["titel"]:
                    continue
                key = "|".join(abgleich.einfach(t[k] or "") for k in ("titel", "kuenstler", "album"))
                alt = self.db.execute("SELECT listen FROM apple_lied WHERE konto = ? AND schluessel = ?", (konto, key)).fetchone()
                listen = json.dumps(sorted(set(json.loads(alt[0]) if alt else []) | {str(x)[:200] for x in l.get("listen") or []}))
                self.db.execute("INSERT INTO apple_lied (konto, schluessel, daten, listen) VALUES (?,?,?,?) "
                                "ON CONFLICT(konto, schluessel) DO UPDATE SET listen = excluded.listen", (konto, key, json.dumps(t), listen))
            self.db.commit()
        self.apple_starten()
        return self.apple_stand(listen=False, konto=konto)

    def apple_starten(self):
        """Abgleich im Hintergrund starten, falls Lieder offen sind und er nicht schon läuft."""
        with self.sperre:
            if not (self._apple_lauf and self._apple_lauf.is_alive()) and self.db.execute("SELECT 1 FROM apple_lied WHERE stand = 'offen'").fetchone():
                self._apple_lauf = threading.Thread(target=self.apple_pruefen, daemon=True)
                self._apple_lauf.start()

    def apple_loeschen(self, konto: str = ""):
        with self.sperre:
            self.db.execute("DELETE FROM apple_lied WHERE konto = ?", (konto,))
            self.db.execute("DELETE FROM apple_konto WHERE konto = ?", (konto,))
            self.db.commit()

    def apple_laden(self, an: bool, konto: str = "") -> dict:
        """Fehlende Lieder dieses Kontos jede Nacht in kleinen Mengen wünschen (oder nicht mehr)."""
        with self.sperre:
            self.db.execute("INSERT INTO apple_konto (konto, laden) VALUES (?,?) ON CONFLICT(konto) DO UPDATE SET laden = excluded.laden", (konto, int(an)))
            self.db.commit()
        return self.apple_stand(listen=False, konto=konto)

    def apple_nacht(self, jetzt: time.struct_time | None = None):
        """Einmal je Nacht für jedes Konto, das es eingeschaltet hat, die nächsten fehlenden Lieder wünschen."""
        jetzt = jetzt or time.localtime()
        heute = time.strftime("%Y-%m-%d", jetzt)
        if jetzt.tm_hour != APPLE_STUNDE:
            return
        with self.sperre:
            konten = [z[0] for z in self.db.execute("SELECT konto FROM apple_konto WHERE laden = 1 AND COALESCE(zuletzt, '') != ?", (heute,))]
        for konto in konten:
            frei = shutil.disk_usage(self.ablage).free / 1e9
            if frei < APPLE_MIN_FREI_GB:
                print(f"Apple-Mediathek: nur {frei:.0f} GB frei, heute wird nichts gewünscht", flush=True)
            else:
                print(f"Apple-Mediathek: {len(self.apple_wuenschen(konto))} fehlende Lieder gewünscht", flush=True)
            with self.sperre:
                self.db.execute("UPDATE apple_konto SET zuletzt = ? WHERE konto = ?", (heute, konto))
                self.db.commit()

    def apple_wuenschen(self, konto: str, anzahl: int | None = None) -> list[dict]:
        """Die nächsten fehlenden Lieder wünschen, zuerst die aus Wiedergabelisten."""
        anzahl = APPLE_JE_NACHT if anzahl is None else anzahl
        with self.sperre:
            zeilen = self.db.execute("SELECT info FROM apple_lied WHERE konto = ? AND stand = 'fehlt' ORDER BY listen = '[]', rowid", (konto,)).fetchall()
        infos = []
        for (i,) in zeilen:
            if len(infos) >= anzahl:
                break
            info = json.loads(i)
            if da := self.vorhanden(info):   # inzwischen auf anderem Weg gekommen
                self._apple_melden(info, "da", da[0]["pfad"])
                continue
            with self.sperre:
                schon = self.db.execute("SELECT 1 FROM wunsch WHERE isrc = ?", (info["isrc"],)).fetchone()
            if schon:
                self._apple_melden(info, "gewuenscht")
                continue
            infos.append(info)
        return self._anlegen(infos)

    def _apple_melden(self, info: dict, stand: str, pfad: str | None = None):
        """Stand eines Liedes in den übertragenen Mediatheken nachführen."""
        if not info.get("isrc"):
            return
        with self.sperre:
            self.db.execute("UPDATE apple_lied SET stand = ?, pfad = ? WHERE stand IN ('fehlt', 'gewuenscht') AND json_extract(info, '$.isrc') = ?",
                            (stand, pfad, info["isrc"]))
            self.db.commit()

    def apple_pruefen(self):
        """Offene Lieder einzeln gegen Apple-Katalog und Bestand prüfen (langsam, wegen der Katalog-Abfragen)."""
        while True:
            with self.sperre:
                z = self.db.execute("SELECT konto, schluessel, daten FROM apple_lied WHERE stand = 'offen' LIMIT 1").fetchone()
            if not z:
                return
            try:
                info = self.erkennen(json.loads(z[2]))
            except Exception as f:
                print(f"Apple-Mediathek: {type(f).__name__}: {f}", flush=True)
                if isinstance(f, (OSError, http.client.IncompleteRead, sqlite3.Error)) and getattr(f, "code", 0) not in (400, 404):
                    return   # Katalog nicht erreichbar: apple_starten versucht es später erneut
                info = None   # liegt an diesem Lied: unklar, weiter mit dem nächsten
            with self.sperre:
                stand, pfad = "unklar", None
                if info:
                    da = self.vorhanden(info)
                    gewuenscht = info.get("isrc") and self.db.execute(
                        "SELECT 1 FROM wunsch WHERE isrc = ? AND stand != 'erledigt'", (info["isrc"],)).fetchone()
                    stand, pfad = ("da", da[0]["pfad"]) if da else ("gewuenscht", None) if gewuenscht else ("fehlt", None)
                self.db.execute("UPDATE apple_lied SET stand = ?, info = ?, pfad = ? WHERE konto = ? AND schluessel = ?",
                                (stand, json.dumps(info) if info else None, pfad, z[0], z[1]))
                self.db.commit()

    def radios_schreiben(self):
        """Konten „radio:<Name>“ sind Radiolisten: Was davon da ist, steht als Wiedergabeliste in <Ablage>/_radio (liest Navidrome ein)."""
        with self.sperre:
            zeilen = self.db.execute("SELECT konto, schluessel, info, pfad FROM apple_lied WHERE konto LIKE 'radio:%' AND stand = 'da' ORDER BY rowid").fetchall()
        listen = {}
        for konto, schluessel, info, pfad in zeilen:
            if not os.path.exists(pfad):   # ersetzt oder umbenannt
                pfad = next((d["pfad"] for d in self.vorhanden(json.loads(info)) if os.path.exists(d["pfad"])), None)
                if not pfad:
                    continue
                with self.sperre:
                    self.db.execute("UPDATE apple_lied SET pfad = ? WHERE konto = ? AND schluessel = ?", (pfad, konto, schluessel))
                    self.db.commit()
            listen.setdefault(konto[6:], {})[pfad] = None
        ordner = os.path.join(self.ablage, "_radio")
        for name, pfade in listen.items():
            text = "\n".join(["#EXTM3U", f"#PLAYLIST:{name}", *(os.path.relpath(p, ordner) for p in pfade)]) + "\n"
            ziel = os.path.join(ordner, eingang.sauber(name) + ".m3u8")
            if os.path.exists(ziel) and open(ziel, encoding="utf-8").read() == text:
                continue
            os.makedirs(ordner, exist_ok=True)
            with open(ziel + ".neu", "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(ziel + ".neu", ziel)
            print(f"Radio {name}: {len(pfade)} Lieder", flush=True)

    def apple_stand(self, listen: bool = True, konto: str = "") -> dict:
        """Zahlen je Stand; mit `listen` auch die fehlenden und unklaren Lieder und die Wiedergabelisten."""
        with self.sperre:
            zeilen = self.db.execute("SELECT daten, listen, stand, info FROM apple_lied WHERE konto = ?", (konto,)).fetchall()
            laden = self.db.execute("SELECT 1 FROM apple_konto WHERE konto = ? AND laden = 1", (konto,)).fetchone()
        zahlen = {s: 0 for s in ("offen", "da", "fehlt", "gewuenscht", "unklar")}
        for z in zeilen:
            zahlen[z[2]] = zahlen.get(z[2], 0) + 1
        d = {"gesamt": len(zeilen), **zahlen, "laeuft": bool(zahlen["offen"] and self._apple_lauf and self._apple_lauf.is_alive()),
             "laden": bool(laden), "je_nacht": APPLE_JE_NACHT}
        if listen:
            lied = lambda z: {k: v for k, v in json.loads(z[0]).items() if k in ("titel", "kuenstler", "album")}
            d["fehlende_lieder"] = [lied(z) for z in zeilen if z[2] == "fehlt"]
            d["unklare_lieder"] = [lied(z) for z in zeilen if z[2] == "unklar"]
            pl = {}
            for z in zeilen:
                for n in json.loads(z[1]):
                    p = pl.setdefault(n, {"name": n, "gesamt": 0, "da": 0})
                    p["gesamt"] += 1
                    p["da"] += z[2] == "da"
            d["wiedergabelisten"] = sorted(pl.values(), key=lambda p: p["name"].lower())
        return d

    # MARK: Wunschliste

    def _wunsch(self, z) -> dict:
        return {**json.loads(z[8]), "id": z[0], "stand": z[2], "text": z[3], "anschluss": z[4], "erstellt": z[5], "geaendert": z[6], "pfad": z[7]}

    def wuensche(self, stand: str | None = None) -> list[dict]:
        with self.sperre:
            zeilen = self.db.execute("SELECT * FROM wunsch" + (" WHERE stand = ?" if stand else "") + " ORDER BY id", (stand,) if stand else ())
            return [self._wunsch(z) for z in zeilen]

    def wunsch(self, id: int) -> dict | None:
        with self.sperre:
            z = self.db.execute("SELECT * FROM wunsch WHERE id = ?", (id,)).fetchone()
            return self._wunsch(z) if z else None

    def wuenschen(self, art: str, apple_id: str) -> list[dict]:
        """art: lied | album | kuenstler. Legt je fehlendem Lied einen Wunsch an (ohne Doppelte)."""
        k = self.katalog
        if art == "lied":
            t = k.hole(f"/v1/catalog/{k.land}/songs/{apple_id}")["data"][0]
            info = t["attributes"].get("isrc") and self.heimat(t["attributes"]["isrc"])
            if not info:
                al = k.hole(f"/v1/catalog/{k.land}/albums/{t['relationships']['albums']['data'][0]['id']}")["data"][0]
                info = self.lied_info(t, al)
            infos = [info]
        elif art == "album":
            al = k.hole(f"/v1/catalog/{k.land}/albums/{apple_id}")["data"][0]
            infos = [self.lied_info(t, al) for t in k.lieder(apple_id)]
        elif art == "kuenstler":
            _, _, lieder, _ = self.kuenstler_abgleich(apple_id)
            infos = [self.lied_info(l.roh, l.heimat) for l in lieder if not l.dateien and not l.fassungen]
        else:
            raise ValueError("art muss lied, album oder kuenstler sein")
        return self._anlegen(infos)

    def _anlegen(self, infos: list[dict]) -> list[dict]:
        """Wünsche speichern (ohne Vorhandenes und Doppelte) und an die Anschlüsse geben."""
        with self.sperre:
            offen = {w["isrc"] or w["apple_id"] for w in self.wuensche() if w["stand"] != "fehlgeschlagen"}
            neu, jetzt = [], int(time.time())
            for info in infos:
                if (info["isrc"] or info["apple_id"]) in offen or self.vorhanden(info):
                    continue
                offen.add(info["isrc"] or info["apple_id"])
                c = self.db.execute("INSERT INTO wunsch (isrc, stand, erstellt, geaendert, daten) VALUES (?,?,?,?,?)",
                                    (info["isrc"], "offen", jetzt, jetzt, json.dumps(info)))
                neu.append(c.lastrowid)
                self._apple_melden(info, "gewuenscht")
            self.db.commit()
            neu = [self.wunsch(i) for i in neu]
        for r in self.bei_neuem_wunsch:
            r(neu)
        return neu

    def stand(self, id: int, stand: str, text: str = "", anschluss: str | None = None, pfad: str | None = None):
        if stand not in STAENDE:
            raise ValueError(f"stand muss eins von {STAENDE} sein")
        with self.sperre:
            self.db.execute("UPDATE wunsch SET stand=?, text=?, anschluss=COALESCE(?, anschluss), pfad=COALESCE(?, pfad), geaendert=? WHERE id=?",
                            (stand, text, anschluss, pfad, int(time.time()), id))
            self.db.commit()

    def loeschen(self, id: int):
        with self.sperre:
            self.db.execute("DELETE FROM wunsch WHERE id = ?", (id,))
            self.db.commit()

    # MARK: Folgen

    def _veroeffentlichungen(self, kid: str) -> list[tuple[str, dict]]:
        """Alben und Singles, die schon erschienen sind (frisch vom Katalog)."""
        heute = time.strftime("%Y-%m-%d")
        return [(v, a) for v in abgleich.HEIMAT for a in self.katalog.ansicht(kid, v, frisch=True)
                if (a["attributes"].get("releaseDate") or "9999") <= heute]

    def folgen(self, kid: str, automatisch: bool = False) -> dict:
        """Ab jetzt zählt nur, was neu erscheint; das Bisherige gilt als bekannt."""
        name = self.katalog.kuenstler(kid)["attributes"]["name"]
        bekannt = [a["id"] for _, a in self._veroeffentlichungen(kid)]
        with self.sperre:
            alt = self.db.execute("SELECT bekannt FROM folge WHERE kid = ?", (kid,)).fetchone()
            self.db.execute("REPLACE INTO folge VALUES (?,?,?,?,?)", (kid, name, int(time.time()), int(automatisch),
                            alt[0] if alt else json.dumps(bekannt)))
            self.db.commit()
            return {"apple_id": kid, "name": name, "automatisch": automatisch}

    def entfolgen(self, kid: str):
        with self.sperre:
            self.db.execute("DELETE FROM folge WHERE kid = ?", (kid,))
            self.db.commit()

    def gefolgt(self) -> list[dict]:
        with self.sperre:
            return [{"apple_id": k, "name": n, "seit": s, "automatisch": bool(a)}
                    for k, n, s, a in self.db.execute("SELECT kid, name, seit, automatisch FROM folge ORDER BY name")]

    def neuheiten(self, alle: bool = False) -> list[dict]:
        with self.sperre:
            spalten = ["album_id", "kuenstler_id", "kuenstler", "name", "art", "datum", "cover", "gefunden", "gesehen"]
            return [dict(zip(spalten, z)) for z in self.db.execute(
                "SELECT * FROM neuheit" + ("" if alle else " WHERE gesehen = 0") + " ORDER BY datum DESC")]

    def gesehen(self, album_ids: list[str] | None = None):
        with self.sperre:
            if album_ids is None:
                self.db.execute("UPDATE neuheit SET gesehen = 1")
            else:
                self.db.executemany("UPDATE neuheit SET gesehen = 1 WHERE album_id = ?", [(i,) for i in album_ids])
            self.db.commit()

    def pruefen(self) -> list[dict]:
        """Neuerscheinungen aller gefolgten Künstler suchen. Bei „automatisch“ gleich wünschen."""
        neu, beginn, gefolgt = [], time.time(), self.gefolgt()
        print(f"Neuheiten: Start, {len(gefolgt)} Künstler", flush=True)
        for f in gefolgt:
            try:
                jetzt = self._veroeffentlichungen(f["apple_id"])
                with self.sperre:
                    bekannt = set(json.loads(self.db.execute("SELECT bekannt FROM folge WHERE kid = ?", (f["apple_id"],)).fetchone()[0]))
                    for v, a in jetzt:
                        if a["id"] in bekannt:
                            continue
                        at = a["attributes"]
                        cover = (at.get("artwork") or {}).get("url", "").replace("{w}", "600").replace("{h}", "600")
                        self.db.execute("INSERT OR IGNORE INTO neuheit VALUES (?,?,?,?,?,?,?,?,0)",
                                        (a["id"], f["apple_id"], f["name"], at["name"], abgleich.ART[v], at.get("releaseDate"), cover, int(time.time())))
                        neu.append({"album_id": a["id"], "kuenstler": f["name"], "name": at["name"], "art": abgleich.ART[v], "automatisch": f["automatisch"]})
                    self.db.execute("UPDATE folge SET bekannt = ? WHERE kid = ?", (json.dumps(sorted(bekannt | {a["id"] for _, a in jetzt})), f["apple_id"]))
                    self.db.commit()
            except Exception as fehler:
                print(f"Neuerscheinungen {f['name']}: {fehler}", flush=True)
        print(f"Neuheiten: Ende, {len(neu)} neu, {time.time() - beginn:.0f} s", flush=True)
        for n in neu:
            print(f"Neu: {n['kuenstler']} – {n['name']} ({n['art']})", flush=True)
            if n["automatisch"]:
                try:
                    self.wuenschen("album", n["album_id"])
                except Exception as fehler:
                    print(f"Wunsch {n['name']}: {fehler}", flush=True)
        return neu

    # MARK: Einsortieren

    def einsortieren(self, pfad: str, wunsch_id: int | None = None) -> str | None:
        """Erkennen, taggen, ablegen. Gibt den neuen Pfad zurück, None wenn unklar oder doppelt."""
        neben = os.path.join(self.eingang or os.path.dirname(pfad), "")
        t = bestand.lies(pfad)
        if not t.get("titel"):   # ohne Tags: …/Künstler/Album/01 - Titel.flac
            teile = os.path.normpath(pfad).split(os.sep)
            t["titel"] = re.sub(r"^\s*\d+\s*[-._ ]\s*", "", os.path.splitext(teile[-1])[0]).replace("_", " ").strip()
            if not t.get("kuenstler") and len(teile) >= 3 and not os.path.normpath(teile[-3]) == os.path.normpath(self.eingang or ""):
                t["kuenstler"] = teile[-3]
        w = self.wunsch(wunsch_id) if wunsch_id else None
        info = w or self.erkennen(t)
        with self.ablage_sperre:   # Dateien und Cover können dauern: die Datenbank bleibt dabei frei
            if not w and info and info.get("isrc"):   # Ein Wunsch legt die Fassung fest (z. B. Original statt Jubiläumsausgabe).
                with self.sperre:
                    z = self.db.execute("SELECT * FROM wunsch WHERE isrc = ? AND stand != 'erledigt' ORDER BY id LIMIT 1", (info["isrc"],)).fetchone()
                info = self._wunsch(z) if z else info
            if not info:
                eingang.beiseite(pfad, neben + "_unklar")
                print(f"Nicht erkannt: {pfad} → _unklar", flush=True)
                return None
            alt = self.vorhanden(info)
            if alt and max(eingang.qualitaet(d) for d in alt) >= eingang.qualitaet(t):
                eingang.beiseite(pfad, neben + "_doppelt")
                print(f"Schon vorhanden: {alt[0]['pfad']} ({pfad} → _doppelt)", flush=True)
                self._erledigt(info, w, alt[0]["pfad"])
                return None
            # Dateien, die Ohrwurm selbst für einen Wunsch abgelegt hat (z. B. von YouTube), dürfen immer verbessert werden.
            with self.sperre:
                eigene = all(self.db.execute("SELECT 1 FROM wunsch WHERE pfad = ?", (d["pfad"],)).fetchone() for d in alt)
            if alt and not self.ersetzen and not eigene:   # Aus der Sammlung wird nichts entfernt: bessere Fassung nur melden.
                eingang.beiseite(pfad, neben + "_besser")
                print(f"Bessere Fassung von {alt[0]['pfad']}: {pfad} → _besser (ERSETZEN ist aus)", flush=True)
                self._erledigt(info, w, alt[0]["pfad"])
                return None
            ziel = eingang.ziel_pfad(self.ablage, info, os.path.splitext(pfad)[1].lower())
            eingang.schreiben(pfad, ziel, info)
            os.remove(pfad)
            for d in alt:   # schlechtere Fassung aus der Sammlung nehmen, nicht löschen
                if os.path.exists(d["pfad"]):
                    eingang.beiseite(d["pfad"], neben + "_doppelt")
            st = os.stat(ziel)
            n = bestand.lies(ziel)
            with self.sperre:
                for d in alt:
                    self.db.execute("DELETE FROM bestand WHERE pfad = ?", (d["pfad"],))
                    self.db.execute("UPDATE wunsch SET pfad = ? WHERE pfad = ?", (ziel, d["pfad"]))
                self.db.execute(f"REPLACE INTO bestand ({bestand.SPALTEN}) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                (ziel, st.st_size, int(st.st_mtime), info.get("isrc") or n["isrc"], n["kuenstler"], n["albumkuenstler"],
                                 n["titel"], n["album"], n["dauer"], n["format"], n["bitrate"]))
                self._erledigt(info, w, ziel)
            return ziel

    def _erledigt(self, info: dict, w: dict | None, pfad: str):
        ids = {w["id"]} if w else set()
        with self.sperre:
            if info.get("isrc"):
                ids |= {z[0] for z in self.db.execute("SELECT id FROM wunsch WHERE isrc = ? AND stand != 'erledigt'", (info["isrc"],))}
            for i in ids:
                self.stand(i, "erledigt", pfad=pfad)
            self._apple_melden(info, "da", pfad)
            self.db.commit()

"""HTTP-Schnittstelle (für Ohrregal und eigene Anschlüsse) und Eingangsordner."""
import hmac, json, os, re, threading, time, traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote
from . import abgleich, bestand


def eingang_ueberwachen(s, alle: int = 30, ruhe: int = 60):
    """Neue Dateien im Eingang einsortieren, sobald sie eine Minute nicht mehr geändert wurden."""
    while True:
        for wurzel, ordner, dateien in os.walk(s.eingang):
            ordner[:] = [o for o in ordner if not o.startswith(("_", "."))]
            for d in dateien:
                p = os.path.join(wurzel, d)
                if os.path.splitext(d)[1].lower() in bestand.ENDUNGEN and time.time() - os.path.getmtime(p) > ruhe:
                    try:
                        if ziel := s.einsortieren(p):
                            print(f"Eingang: {d} → {ziel}", flush=True)
                    except Exception:
                        print(f"Eingang: {d}\n{traceback.format_exc()}", flush=True)
        # Leer gewordene Unterordner aufräumen (nicht die mit „_“).
        for wurzel, ordner, dateien in os.walk(s.eingang, topdown=False):
            if wurzel != s.eingang and not ordner and not dateien and not os.path.basename(wurzel).startswith(("_", ".")):
                try: os.rmdir(wurzel)
                except OSError: pass
        time.sleep(alle)


def neuheiten_pruefen(s, stunden: int = 24):
    time.sleep(300)   # nach dem Start kurz warten
    while True:
        try:
            s.pruefen()
        except Exception:
            traceback.print_exc()
        time.sleep(stunden * 3600)


def apple_fortsetzen(s, alle: int = 600):
    """Unterbrochenen Mediathek-Abgleich (Neustart, Netzfehler) wieder aufnehmen, nachts Fehlendes wünschen."""
    while True:
        try:
            s.apple_starten()
            s.apple_nacht()
            s.radios_schreiben()
        except Exception:
            traceback.print_exc()
        time.sleep(alle)


def kuenstler_json(s, kid: str) -> dict:
    k, ansichten, lieder, rest = s.kuenstler_abgleich(kid)   # Katalog ohne Sperre, Datenbank sperrt selbst
    gewuenscht = {w["isrc"] or w["apple_id"]: w["stand"] for w in s.wuensche()}
    folge = next((f for f in s.gefolgt() if f["apple_id"] == kid), None)
    je_album = {}
    for l in lieder:
        je_album.setdefault(l.heimat["id"], []).append(l)
    def album(a, art):
        at = a["attributes"]
        return {"id": a["id"], "name": at["name"], "jahr": (at.get("releaseDate") or "")[:4], "lieder_gesamt": at.get("trackCount"),
                "cover": (at.get("artwork") or {}).get("url", "").replace("{w}", "600").replace("{h}", "600"),
                "lieder": [{"apple_id": l.roh.get("id"), "isrc": l.isrc, "titel": l.titel, "dauer": l.dauer, "vorhanden": bool(l.dateien), "andere_fassung": bool(l.fassungen) and not l.dateien,
                            "wunsch": gewuenscht.get(l.isrc or l.roh.get("id"))} for l in je_album.get(a["id"], [])] if art in abgleich.HEIMAT else None}
    return {"id": k["id"], "name": k["attributes"]["name"], "gefolgt": bool(folge), "automatisch": bool(folge and folge["automatisch"]),
            "zahlen": {"lieder": len(lieder), "vorhanden": sum(1 for l in lieder if l.dateien), "andere_fassung": sum(1 for l in lieder if l.fassungen and not l.dateien),
                       "doppelt": sum(1 for l in lieder if len(l.dateien) > 1), "nicht_zugeordnet": len(rest)},
            "abschnitte": [{"art": v, "titel": t, "veroeffentlichungen": [album(a, v) for a in sorted(ansichten[v], key=lambda a: a["attributes"].get("releaseDate") or "", reverse=True)]}
                           for v, t in abgleich.ART.items() if ansichten.get(v)]}


def starten(s, port: int, zugang: str, adresse: str = "127.0.0.1"):
    class Anfrage(BaseHTTPRequestHandler):
        def antwort(self, code: int, j):
            text = json.dumps(j, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(text)))
            self.end_headers()
            self.wfile.write(text)

        def bearbeiten(self, methode: str):
            if not hmac.compare_digest(self.headers.get("Authorization", ""), f"Bearer {zugang}"):
                return self.antwort(401, {"text": "Zugang fehlt"})
            pfad, _, abfrage = self.path.partition("?")
            werte = dict(p.split("=", 1) for p in abfrage.split("&") if "=" in p)
            laenge = int(self.headers.get("Content-Length") or 0)
            if not 0 <= laenge <= 1_000_000:
                return self.antwort(413, {"text": "Anfrage zu groß"})
            koerper = json.loads(self.rfile.read(laenge) or b"{}") if laenge else {}
            konto = unquote(self.headers.get("X-Ohrwurm-Konto", ""))   # setzt der Wunsch-Dienst nach der Anmeldung
            try:
                if methode == "GET" and pfad == "/api/status":
                    return self.antwort(200, {"wuensche": {st: len(s.wuensche(st)) for st in ("offen", "in_arbeit", "fehlgeschlagen", "erledigt")}})
                if methode == "GET" and pfad == "/api/suche":
                    from urllib.parse import unquote_plus
                    return self.antwort(200, [{"id": k["id"], "name": k["attributes"]["name"]} for k in s.katalog.suche_kuenstler(unquote_plus(werte.get("name", "")))])
                if methode == "GET" and (m := re.fullmatch(r"/api/kuenstler/(\d+)", pfad)):
                    return self.antwort(200, kuenstler_json(s, m[1]))
                if methode == "GET" and pfad == "/api/wuensche":
                    return self.antwort(200, s.wuensche(werte.get("stand") or werte.get("status")))
                if methode == "POST" and pfad == "/api/wuensche":
                    if not str(koerper.get("apple_id") or "").strip():
                        raise ValueError("apple_id fehlt")
                    return self.antwort(200, s.wuenschen(koerper["art"], str(koerper["apple_id"])))
                if (m := re.fullmatch(r"/api/wuensche/(\d+)/treffer", pfad)) and (a := getattr(s, "anschluesse", None)):
                    if methode == "GET":
                        return self.antwort(200, a.treffer(int(m[1])))
                    if methode == "POST":
                        a.nehmen(int(m[1]), koerper["anschluss"], koerper["kennung"]); return self.antwort(200, {"status": "ok"})
                if methode == "DELETE" and (m := re.fullmatch(r"/api/wuensche/(\d+)", pfad)):
                    s.loeschen(int(m[1])); return self.antwort(200, {"status": "ok"})
                if methode == "POST" and (m := re.fullmatch(r"/api/wuensche/(\d+)/stand", pfad)):
                    s.stand(int(m[1]), koerper["stand"], koerper.get("text", ""), koerper.get("anschluss")); return self.antwort(200, {"status": "ok"})
                if methode == "GET" and pfad == "/api/apple-mediathek":
                    return self.antwort(200, s.apple_stand(werte.get("kurz") != "1", konto))
                if methode == "POST" and pfad == "/api/apple-mediathek":
                    if isinstance(koerper.get("laden"), bool):
                        return self.antwort(200, s.apple_laden(koerper["laden"], konto))
                    if not isinstance(koerper.get("lieder"), list):
                        raise ValueError("lieder fehlt")
                    return self.antwort(200, s.apple_lieder(koerper["lieder"], konto))
                if methode == "DELETE" and pfad == "/api/apple-mediathek":
                    s.apple_loeschen(konto); return self.antwort(200, {"status": "ok"})
                if methode == "GET" and pfad == "/api/folgen":
                    return self.antwort(200, s.gefolgt())
                if methode == "POST" and pfad == "/api/folgen":
                    return self.antwort(200, s.folgen(str(koerper["apple_id"]), bool(koerper.get("automatisch"))))
                if methode == "DELETE" and (m := re.fullmatch(r"/api/folgen/(\d+)", pfad)):
                    s.entfolgen(m[1]); return self.antwort(200, {"status": "ok"})
                if methode == "GET" and pfad == "/api/neuheiten":
                    return self.antwort(200, s.neuheiten(werte.get("alle") == "1"))
                if methode == "POST" and pfad == "/api/neuheiten/gesehen":
                    s.gesehen(koerper.get("album_ids")); return self.antwort(200, {"status": "ok"})
                if methode == "POST" and pfad == "/api/eingang":
                    p = os.path.realpath(koerper["pfad"])
                    if not s.eingang or not p.startswith(os.path.realpath(s.eingang) + os.sep):
                        raise ValueError("pfad liegt nicht im Eingangsordner")
                    return self.antwort(200, {"pfad": s.einsortieren(p, koerper.get("wunsch"))})
                return self.antwort(404, {"text": "Unbekannt"})
            except (KeyError, ValueError, StopIteration) as f:
                return self.antwort(400, {"text": f"Ungültige Anfrage: {f}"})
            except Exception as f:
                traceback.print_exc()
                return self.antwort(500, {"text": f"{type(f).__name__}: {f}"})

        def do_GET(self): self.bearbeiten("GET")
        def do_POST(self): self.bearbeiten("POST")
        def do_DELETE(self): self.bearbeiten("DELETE")
        def log_message(self, *a): pass

    print(f"Ohrwurm hört auf {adresse}:{port}", flush=True)
    ThreadingHTTPServer((adresse, port), Anfrage).serve_forever()

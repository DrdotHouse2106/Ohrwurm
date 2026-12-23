"""Abgleich der Apple-Music-Mediathek (Schritt 5) mit nachgebautem Katalog."""
import json, os, sqlite3, tempfile, threading, time, unittest, urllib.error, urllib.request
from unittest import mock
from ohrwurm import dienst, sammlung
from ohrwurm.sammlung import Sammlung


class Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.makedirs(self.tmp.name + "/m")
        self.s = Sammlung(self.tmp.name + "/d", [self.tmp.name + "/m"])
        katalog = {"Bad": {"isrc": "A", "titel": "Bad", "kuenstler": "Michael Jackson", "dauer": 247},
                   "Thriller": {"isrc": "B", "titel": "Thriller", "kuenstler": "Michael Jackson", "dauer": 357},
                   "Beat It": {"isrc": "C", "titel": "Beat It", "kuenstler": "Michael Jackson", "dauer": 258}}
        self.s.erkennen = lambda t: katalog.get(t["titel"])
        self.s.vorhanden = lambda info: [{"pfad": "/m/Bad.flac"}] if info["isrc"] == "A" else []
        self.s.db.execute("INSERT INTO wunsch (isrc, stand, erstellt, geaendert, daten) VALUES ('C', 'offen', 0, 0, '{}')")

    def tearDown(self):
        self.tmp.cleanup()

    def warten(self):
        for _ in range(100):
            if not self.s.apple_stand(listen=False)["laeuft"]:
                return
            time.sleep(0.05)

    def test_abgleich(self):
        lied = lambda t, listen=(): {"titel": t, "kuenstler": "Michael Jackson", "album": "X", "dauer": 250, "listen": list(listen)}
        self.s.apple_lieder([lied("Bad", ["Pop"]), lied("Thriller", ["Pop"]), lied("Beat It"), lied("Unbekannt"), {"titel": ""}])
        self.warten()
        d = self.s.apple_stand()
        self.assertEqual((d["gesamt"], d["da"], d["fehlt"], d["gewuenscht"], d["unklar"], d["offen"]), (4, 1, 1, 1, 1, 0))
        self.assertEqual([l["titel"] for l in d["fehlende_lieder"]], ["Thriller"])
        self.assertEqual(d["wiedergabelisten"], [{"name": "Pop", "gesamt": 2, "da": 1}])
        # Zweiter Lauf: nichts doppelt, Wiedergabelisten werden ergänzt, Stand bleibt
        self.s.apple_lieder([lied("Bad", ["Lieblinge"])])
        self.warten()
        d = self.s.apple_stand()
        self.assertEqual((d["gesamt"], d["da"]), (4, 1))
        self.assertEqual([p["name"] for p in d["wiedergabelisten"]], ["Lieblinge", "Pop"])

    def test_konten_getrennt(self):
        self.s.apple_lieder([{"titel": "Bad", "listen": ["Geheim"]}], "nd:a")
        self.s.apple_lieder([{"titel": "Bad"}, {"titel": "Thriller"}], "nd:b")
        self.warten()
        a, b = self.s.apple_stand(konto="nd:a"), self.s.apple_stand(konto="nd:b")
        self.assertEqual((a["gesamt"], b["gesamt"], self.s.apple_stand()["gesamt"]), (1, 2, 0))
        self.assertEqual(([p["name"] for p in a["wiedergabelisten"]], b["wiedergabelisten"]), (["Geheim"], []))
        self.s.apple_loeschen("nd:a")
        self.assertEqual((self.s.apple_stand(konto="nd:a")["gesamt"], self.s.apple_stand(konto="nd:b")["gesamt"]), (0, 2))

    def test_grenze(self):
        with mock.patch.object(sammlung, "APPLE_GRENZE", 1), self.assertRaises(ValueError):
            self.s.apple_lieder([{"titel": "Bad"}, {"titel": "Thriller"}])

    def test_kaputtes_lied_haelt_nicht_an(self):
        def erkennen(t):
            if t["titel"] == "Kaputt": raise KeyError("data")
            if t["titel"] == "Abgelehnt": raise urllib.error.HTTPError("", 400, "", None, None)
        self.s.erkennen = erkennen
        self.s.apple_lieder([{"titel": "Kaputt"}, {"titel": "Abgelehnt"}, {"titel": "Gut"}])
        self.s._apple_lauf.join(5)
        self.assertEqual(self.s.apple_stand()["unklar"], 3)

    def test_netzfehler_laesst_offen_und_setzt_fort(self):
        def weg(t): raise urllib.error.URLError("weg")
        gut, self.s.erkennen = self.s.erkennen, weg
        self.s.apple_lieder([{"titel": "Bad"}])
        self.s._apple_lauf.join(5)
        self.assertEqual(self.s.apple_stand()["offen"], 1)
        self.s.erkennen = gut
        self.s.apple_starten()
        self.s._apple_lauf.join(5)
        self.assertEqual(self.s.apple_stand()["da"], 1)

    def test_isrc_wird_geprueft(self):
        s = Sammlung(self.tmp.name + "/d2", [self.tmp.name + "/m"])
        s.heimat = lambda *a: self.fail("ungültige ISRC ging an Apple")
        s.katalog.hole = lambda *a: None
        self.assertIsNone(s.erkennen({"titel": "x", "isrc": "X&limit=1#"}))

    def test_alte_tabelle(self):
        os.makedirs(self.tmp.name + "/alt")
        v = sqlite3.connect(self.tmp.name + "/alt/ohrwurm.db")
        v.execute("CREATE TABLE apple_lied (schluessel TEXT PRIMARY KEY, daten TEXT, listen TEXT, stand TEXT DEFAULT 'offen', info TEXT, pfad TEXT)")
        v.execute("INSERT INTO apple_lied VALUES ('k', '{\"titel\": \"T\"}', '[]', 'fehlt', NULL, NULL)"); v.commit(); v.close()
        for _ in range(2):   # auch der zweite Start lässt alles stehen
            s = Sammlung(self.tmp.name + "/alt", [self.tmp.name + "/m"])
            self.assertEqual((s.apple_stand()["fehlt"], s.apple_stand(konto="nd:a")["gesamt"]), (1, 0))
            s.db.close()

    def test_schnittstelle(self):
        """Konto kommt aus dem Kopf, „kurz“ nur Zahlen, Eingang nimmt nur Dateien aus dem Eingangsordner."""
        fertig = threading.Event()
        class Server(dienst.ThreadingHTTPServer):
            def serve_forever(server): self.server = server; fertig.set(); super().serve_forever()
        self.s.eingang = self.tmp.name + "/e"
        with mock.patch.object(dienst, "ThreadingHTTPServer", Server):
            threading.Thread(target=dienst.starten, args=(self.s, 0, "z"), daemon=True).start()
            self.assertTrue(fertig.wait(5))
        def frage(methode, pfad, konto="", j=None):
            r = urllib.request.Request(f"http://127.0.0.1:{self.server.server_port}{pfad}", method=methode, data=j and json.dumps(j).encode(),
                                       headers={"Authorization": "Bearer z", "X-Ohrwurm-Konto": konto})
            try:
                with urllib.request.urlopen(r, timeout=5) as a: return a.status, json.load(a)
            except urllib.error.HTTPError as f: return f.code, None
        try:
            self.assertEqual(frage("POST", "/api/apple-mediathek", "nd%3AJ%C3%B6rg", {"lieder": [{"titel": "Bad"}]})[0], 200)
            self.assertEqual(self.s.apple_stand(konto="nd:Jörg")["gesamt"], 1)
            self.assertEqual(frage("GET", "/api/apple-mediathek", "nd%3Aanna")[1]["gesamt"], 0)
            self.assertNotIn("fehlende_lieder", frage("GET", "/api/apple-mediathek?kurz=1")[1])
            self.assertEqual(frage("DELETE", "/api/apple-mediathek", "nd%3AJ%C3%B6rg")[0], 200)
            self.assertEqual(self.s.apple_stand(konto="nd:Jörg")["gesamt"], 0)
            for p in ("/etc/passwd", self.s.eingang + "/../m/x.mp3", "http://example.com/x.mp3"):
                self.assertEqual(frage("POST", "/api/eingang", j={"pfad": p})[0], 400)
        finally:
            self.server.shutdown(); self.server.server_close()


if __name__ == "__main__":
    unittest.main()

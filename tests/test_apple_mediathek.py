"""Abgleich der Apple-Music-Mediathek (Schritt 5) mit nachgebautem Katalog."""
import json, os, tempfile, time, unittest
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


if __name__ == "__main__":
    unittest.main()

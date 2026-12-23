"""Ohrwurm bleibt erreichbar, während Katalog-Anfragen laufen (Abgleich, Neuheiten, einzelne Anfrage)."""
import io, os, tempfile, threading, unittest
from unittest import mock
from ohrwurm.sammlung import Sammlung


class Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.makedirs(self.tmp.name + "/m")
        self.s = Sammlung(self.tmp.name + "/d", [self.tmp.name + "/m"])
        self.los, self.drin = threading.Event(), threading.Event()
        self.faeden = []

    def nebenher(self, ziel, *args):
        f = threading.Thread(target=ziel, args=args, daemon=True)
        self.faeden.append(f)
        f.start()

    def tearDown(self):
        self.los.set()
        for f in self.faeden + [self.s._apple_lauf]:   # enden lassen, bevor die Datenbank verschwindet
            f and f.join(5)
        self.tmp.cleanup()

    def langsam(self, ergebnis=None):
        """Steht für eine Katalog-Anfrage, die hängt, bis der Test sie freigibt."""
        def f(*a, **k):
            self.drin.set()
            self.los.wait(10)
            return ergebnis
        return f

    def antwortet(self):
        """Wie ein Handler: Wunschliste und Stand müssen sofort kommen."""
        self.assertTrue(self.drin.wait(5), "Katalog-Anfrage wurde nie gestellt")
        fertig = threading.Event()
        self.nebenher(lambda: (self.s.wuensche(), self.s.apple_stand(), fertig.set()))
        self.assertTrue(fertig.wait(2), "Handler wartet auf die Sperre")

    def test_abgleich(self):
        self.s.erkennen = self.langsam()
        self.nebenher(self.s.apple_lieder, [{"titel": "Bad", "kuenstler": "Michael Jackson"}])
        self.antwortet()

    def test_neuheiten(self):
        self.s.db.execute("INSERT INTO folge VALUES ('1', 'X', 0, 0, '[]')")
        self.s._veroeffentlichungen = self.langsam([])
        self.nebenher(self.s.pruefen)
        self.antwortet()

    def test_einsortieren(self):
        """Cover und Schreiben dürfen hängen, ohne den Dienst aufzuhalten."""
        lied = {"titel": "Bad", "kuenstler": "X", "album": "Y", "isrc": "A", "dauer": 1}
        self.s.erkennen = lambda t: lied
        with mock.patch("ohrwurm.bestand.lies", lambda p: {"titel": "Bad"}), mock.patch("ohrwurm.eingang.schreiben", self.langsam()):
            def lauf():
                try: self.s.einsortieren(self.tmp.name + "/x.mp3")
                except FileNotFoundError: pass   # die Datei gibt es nicht, hier zählt nur die Sperre
            self.nebenher(lauf)
            self.antwortet()

    def test_katalog(self):
        class Antwort(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): pass
        k = self.s.katalog
        k._token = "t"
        with mock.patch("urllib.request.urlopen", self.langsam(Antwort(b'{"data": []}'))):
            self.nebenher(k.hole, "/v1/catalog/de/songs/1")
            self.antwortet()


if __name__ == "__main__":
    unittest.main()

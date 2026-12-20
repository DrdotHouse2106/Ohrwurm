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

    def tearDown(self):
        self.los.set()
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
        threading.Thread(target=lambda: (self.s.wuensche(), self.s.apple_stand(), fertig.set()), daemon=True).start()
        self.assertTrue(fertig.wait(2), "Handler wartet auf die Sperre")

    def test_abgleich(self):
        self.s.erkennen = self.langsam()
        threading.Thread(target=self.s.apple_lieder, args=([{"titel": "Bad", "kuenstler": "Michael Jackson"}],), daemon=True).start()
        self.antwortet()

    def test_neuheiten(self):
        self.s.db.execute("INSERT INTO folge VALUES ('1', 'X', 0, 0, '[]')")
        self.s._veroeffentlichungen = self.langsam([])
        threading.Thread(target=self.s.pruefen, daemon=True).start()
        self.antwortet()

    def test_katalog(self):
        class Antwort(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): pass
        k = self.s.katalog
        k._token = "t"
        with mock.patch("urllib.request.urlopen", self.langsam(Antwort(b'{"data": []}'))):
            threading.Thread(target=k.hole, args=("/v1/catalog/de/songs/1",), daemon=True).start()
            self.antwortet()


if __name__ == "__main__":
    unittest.main()

import unittest

from pdf_worker import _extract_text_page


class FakePage:
    """Halaman PDF sintetis dengan kata dan posisi x/y yang sudah ditentukan."""

    def __init__(self, words):
        self.words = words

    def extract_words(self):
        return [
            {"text": text, "x0": x0, "top": top}
            for text, x0, top in self.words
        ]


class TextPageAlignmentTest(unittest.TestCase):
    def test_keterangan_di_atas_dan_bawah_menempel_ke_anchor_terdekat(self):
        page = FakePage(
            [
                # Kop halaman: jauh dari transaksi pertama, harus diabaikan.
                ("Rincian", 244, 10),
                ("Tanggal", 47, 85),
                # Transaksi tanpa keterangan.
                ("01-10-2026", 23, 100),
                ("15.000,00", 286, 101.5),
                ("0,00", 392, 100),
                ("3.187.112.214,00", 433, 100),
                ("000064377", 533, 100),
                # Keterangan 3 baris mengapit transaksi berikutnya.
                ("TRF", 100, 115.4),
                ("DR", 116, 115.4),
                ("CENAIDJA", 129, 115.4),
                ("01-10-2026", 23, 125),
                ("6245023697", 100, 125),
                ("BIFAST", 146, 125),
                ("0,00", 306, 126.5),
                ("2.150.000,00", 362, 125),
                ("3.189.262.285,00", 433, 125),
                ("278922437", 533, 125),
                ("BIFOTH", 100, 134.6),
                ("KR", 130, 134.6),
                ("CENAIDJA", 142, 134.6),
            ]
        )

        rows = _extract_text_page(page)

        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0], "01-10-2026")
        self.assertEqual(rows[0][1], "")
        self.assertEqual(rows[0][2:], ["15.000,00", "0,00", "3.187.112.214,00", "000064377"])
        self.assertEqual(rows[1][0], "01-10-2026")
        self.assertEqual(
            rows[1][1],
            "TRF DR CENAIDJA\n6245023697 BIFAST\nBIFOTH KR CENAIDJA",
        )
        self.assertEqual(rows[1][2:], ["0,00", "2.150.000,00", "3.189.262.285,00", "278922437"])


if __name__ == "__main__":
    unittest.main()

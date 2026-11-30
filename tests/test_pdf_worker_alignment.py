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


HEADER = [("Tanggal", 47, 85), ("Keterangan", 146, 85)]


class TextPageAlignmentTest(unittest.TestCase):
    def test_keterangan_di_atas_dan_bawah_menempel_ke_tanggal_terdekat(self):
        page = FakePage(
            [
                # Kop halaman: jauh di atas judul kolom, harus diabaikan.
                ("Rincian", 244, 10),
                ("LADANG", 119, 50),
                ("KARYA", 151, 50),
                ("HUSADA", 177, 50),
                *HEADER,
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
        self.assertEqual(
            rows[0][2:],
            ["15.000,00", "0,00", "3.187.112.214,00", "000064377"],
        )
        self.assertEqual(rows[1][0], "01-10-2026")
        self.assertEqual(
            rows[1][1],
            "TRF DR CENAIDJA\n6245023697 BIFAST\nBIFOTH KR CENAIDJA",
        )
        self.assertEqual(
            rows[1][2:],
            ["0,00", "2.150.000,00", "3.189.262.285,00", "278922437"],
        )

    def test_blok_keterangan_tinggi_tidak_kehilangan_baris(self):
        # Meniru halaman 130: sel keterangan 4 baris dengan tanggal di tengah,
        # sehingga baris pertama/terakhir berjarak ~14,5 px dari tanggal.
        page = FakePage(
            [
                *HEADER,
                ("01-10-2026", 23, 99.50),
                ("10.000,00", 286, 99.50),
                ("0,00", 392, 99.50),
                ("3.200.000.000,00", 433, 99.50),
                ("111", 533, 99.50),
                ("TRF", 100, 115.51),
                ("DR", 116, 115.51),
                ("BRINIDJA", 129, 115.51),
                ("SECILIA", 168, 115.51),
                ("ANGGRAINI", 100, 125.17),
                ("662101007374537", 146, 125.17),
                ("01-10-2026", 23, 130.00),
                ("0,00", 306, 130.00),
                ("2.250.000,00", 362, 130.00),
                ("3.202.250.000,00", 433, 130.00),
                ("222", 533, 130.00),
                ("BIFAST", 100, 134.82),
                ("BIF", 146, 134.82),
                ("542589", 174, 134.82),
                ("BIFOTH", 200, 134.82),
                ("KR", 240, 134.82),
                ("BRINIDJA", 100, 144.48),
                ("9001900012481541", 100, 156.67),
                ("SD", 172, 156.67),
                ("NEGERI", 185, 156.67),
                ("078", 215, 156.67),
                ("01-10-2026", 23, 161.50),
                ("0,00", 306, 161.50),
                ("10.000,00", 362, 161.50),
                ("3.202.260.000,00", 433, 161.50),
                ("333", 533, 161.50),
            ]
        )

        rows = _extract_text_page(page)

        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0][1], "")
        self.assertEqual(
            rows[1][1],
            "TRF DR BRINIDJA SECILIA\n"
            "ANGGRAINI 662101007374537\n"
            "BIFAST BIF 542589 BIFOTH KR\n"
            "BRINIDJA",
        )
        self.assertEqual(rows[2][1], "9001900012481541 SD NEGERI 078")


if __name__ == "__main__":
    unittest.main()
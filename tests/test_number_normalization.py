import unittest

from flask_app.services.converter import _to_number, _to_number_from_token


class TrailingZeroCentsTest(unittest.TestCase):
    def test_empat_format_pecahan_nol_dibuang(self):
        cases = {
            "150.000,00": 150000,
            "150.000.00": 150000,
            "150,000,00": 150000,
            "150,000.00": 150000,
            "3.700.000,00": 3700000,
            "3.700.000.00": 3700000,
            "3,700,000,00": 3700000,
            "3,700,000.00": 3700000,
            "0,00": 0,
            "0.00": 0,
        }

        for token, expected in cases.items():
            with self.subTest(token=token):
                self.assertEqual(_to_number_from_token(token), expected)

    def test_pecahan_tidak_nol_tidak_disentuh(self):
        # Perilaku lama tetap dipertahankan untuk nilai desimal non-nol.
        self.assertEqual(_to_number_from_token("1.234,56"), 1234.56)
        self.assertEqual(_to_number_from_token("1,50"), 150)

    def test_token_bukan_angka_tidak_berubah(self):
        self.assertIsNone(_to_number_from_token(""))
        self.assertIsNone(_to_number_from_token(",00"))
        self.assertIsNone(_to_number_from_token(".00"))
        self.assertEqual(_to_number("000064377"), 64377)

    def test_notasi_ilmiah_tidak_terpengaruh(self):
        self.assertEqual(_to_number_from_token("1.5e3"), 1500)


if __name__ == "__main__":
    unittest.main()

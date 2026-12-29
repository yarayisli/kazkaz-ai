import io
import unittest

from openpyxl import Workbook

from api.banka_ekstresi import kategori_ata
from api.excel_import import _anahtar, dosya_dogrula


def _kodlar(sonuc):
    return [hata["kod"] for hata in sonuc["hatalar"]]


BORC_ALACAK_EKSTRE = (
    "Hesap Hareketleri;;;;\n"
    "Müşteri No: 123456;;;;\n"
    "IBAN: TR00 0000 0000 0000 0000 0000 00;;;;\n"
    ";;;;\n"
    "Tarih;Açıklama;Borç;Alacak;Bakiye\n"
    "02.12.2026 09:14;POS SATIŞ TAHSİLATI;;12.500,00;112.500,00\n"
    "03.12.2026;KASIM MAAŞ ÖDEMESİ;40.000,00;;72.500,00\n"
    "04.12.2026;SGK PRİM TAHAKKUK ÖDEMESİ;9.000,00;;63.500,00\n"
    "05.12.2026;HESAP İŞLETİM ÜCRETİ VE BSMV;150,00;;63.350,00\n"
    "06.12.2026;KREDİ TAKSİT TAHSİLATI;20.000,00;;43.350,00\n"
    "07.12.2026;GELEN EFT ABC TİCARET;;30.000,00;73.350,00\n"
    ";TOPLAM;69.150,00;42.500,00;\n"
).encode("utf-8")


class TestBankaEkstresi(unittest.TestCase):
    def test_borc_alacak_ekstresi_gelir_gidere_cevrilir(self):
        sonuc = dosya_dogrula(BORC_ALACAK_EKSTRE, "ekstre.csv")
        ekstre = sonuc["banka_ekstresi"]

        self.assertIsNotNone(ekstre)
        self.assertEqual(ekstre["duzen"], "borc_alacak")
        # Kredi taksidi gelir/gider değildir; işlem listesine girmez.
        self.assertEqual(sonuc["ozet"]["islem_satirlari"], 5)
        self.assertEqual(sonuc["ozet"]["toplam_gelir"], 42_500)
        self.assertEqual(sonuc["ozet"]["toplam_gider"], 49_150)
        self.assertEqual(ekstre["finansman_hareketleri"], [
            {"kategori": "Kredi anapara / taksit ödemesi", "adet": 1, "giris": 0.0, "cikis": 20_000.0},
        ])
        self.assertTrue(ekstre["bakiye_dogrulandi"])
        self.assertEqual(ekstre["satir_sirasi"], "eskiden_yeniye")
        self.assertEqual(ekstre["acilis_bakiyesi"], 100_000)
        self.assertEqual(ekstre["kapanis_bakiyesi"], 73_350)
        self.assertEqual(ekstre["atlanan_toplam_satirlari"], 1)
        kategoriler = [satir["kategori"] for satir in sonuc["zaman_serisi"]]
        self.assertEqual(kategoriler, [
            "POS / kart satış tahsilatı", "Personel / maaş", "SGK primi",
            "Banka masraf ve komisyonu", "Gelen EFT / havale",
        ])
        self.assertIn("finansman_hareketi_ayrildi", _kodlar(sonuc))
        self.assertNotIn("ara_toplam_reddedildi", _kodlar(sonuc))
        self.assertFalse(sonuc["veri_kalitesi"]["aktarim_bloke"])

    def test_yeniden_eskiye_sirali_isaretli_tutar(self):
        icerik = (
            "İşlem Tarihi;Açıklama;Tutar;Bakiye\n"
            "2026-12-05;ELEKTRİK FATURASI ENERJİSA;-1.200,00;48.800,00\n"
            "2026-12-04;KİRA ÖDEMESİ;-10.000,00;50.000,00\n"
            "2026-12-03;FAST GELEN XYZ LTD;60.000,00;60.000,00\n"
        ).encode("utf-8")
        sonuc = dosya_dogrula(icerik, "ekstre.csv")
        ekstre = sonuc["banka_ekstresi"]

        self.assertEqual(ekstre["duzen"], "isaretli_tutar")
        self.assertEqual(ekstre["satir_sirasi"], "yeniden_eskiye")
        self.assertTrue(ekstre["bakiye_dogrulandi"])
        self.assertEqual(ekstre["acilis_bakiyesi"], 0)
        self.assertEqual(ekstre["kapanis_bakiyesi"], 48_800)
        self.assertEqual(sonuc["ozet"]["toplam_gelir"], 60_000)
        self.assertEqual(sonuc["ozet"]["toplam_gider"], 11_200)
        self.assertEqual(
            {s["kategori"] for s in sonuc["zaman_serisi"]},
            {"Elektrik, su, iletişim", "Kira", "Gelen EFT / havale"},
        )

    def test_tutar_ve_yon_sutunu(self):
        icerik = (
            "Tarih;Açıklama;İşlem Tutarı;B/A\n"
            "01.12.2026;Virman kendi hesabına;5.000,00;B\n"
            "02.12.2026;Akaryakıt OPET;2.000,00;B\n"
            "03.12.2026;Tahsilat müşteri;7.500,00;A\n"
        ).encode("utf-8")
        sonuc = dosya_dogrula(icerik, "ekstre.csv")

        self.assertEqual(sonuc["banka_ekstresi"]["duzen"], "tutar_yon")
        self.assertEqual(sonuc["ozet"]["toplam_gelir"], 7_500)
        self.assertEqual(sonuc["ozet"]["toplam_gider"], 2_000)
        self.assertIn("ekstre_bakiye_yok", _kodlar(sonuc))
        self.assertIn("ekstre_kategorisiz", _kodlar(sonuc))

    def test_kopuk_bakiye_zinciri_uyari_uretir(self):
        icerik = (
            "Tarih;Açıklama;Borç;Alacak;Bakiye\n"
            "01.12.2026;Gelen havale;;1.000,00;11.000,00\n"
            "02.12.2026;Giden havale;500,00;;10.500,00\n"
            "04.12.2026;Gelen havale;;2.000,00;15.000,00\n"
        ).encode("utf-8")
        sonuc = dosya_dogrula(icerik, "ekstre.csv")

        self.assertFalse(sonuc["banka_ekstresi"]["bakiye_dogrulandi"])
        self.assertIn("ekstre_bakiye_kopuk", _kodlar(sonuc))

    def test_tarihi_okunamayan_hareket_reddedilir(self):
        icerik = (
            "Tarih;Açıklama;Borç;Alacak;Bakiye\n"
            "01.12.2026;Gelen havale;;1.000,00;1.000,00\n"
            "bilinmiyor;Giden havale;500,00;;500,00\n"
        ).encode("utf-8")
        sonuc = dosya_dogrula(icerik, "ekstre.csv")

        self.assertEqual(sonuc["ozet"]["reddedilen_satirlar"], 1)
        self.assertIn("ekstre_tarih_okunamadi", _kodlar(sonuc))
        self.assertTrue(sonuc["veri_kalitesi"]["aktarim_bloke"])

    def test_xlsx_uzun_banka_onsozu_atlanir(self):
        kitap = Workbook()
        sayfa = kitap.active
        sayfa.title = "Hesap Hareketleri"
        for satir in range(18):
            sayfa.append([f"Bilgi satırı {satir}"])
        sayfa.append(["Tarih", "Açıklama", "Borç", "Alacak", "Bakiye"])
        sayfa.append(["01.12.2026", "POS satış", None, 3_000, 3_000])
        sayfa.append(["02.12.2026", "Muhtasar vergi", 1_000, None, 2_000])
        tampon = io.BytesIO()
        kitap.save(tampon)

        sonuc = dosya_dogrula(tampon.getvalue(), "ekstre.xlsx")

        self.assertEqual(sonuc["ozet"]["islem_satirlari"], 2)
        self.assertEqual(sonuc["finansal_veri"]["vergi_gideri"], 1_000)
        self.assertTrue(sonuc["banka_ekstresi"]["bakiye_dogrulandi"])

    def test_standart_islem_dosyasi_ekstre_sayilmaz(self):
        icerik = "Tarih;Kategori;Gelir;Gider\n01.01.2026;Satış;100;0\n".encode("utf-8")
        sonuc = dosya_dogrula(icerik, "islemler.csv")

        self.assertIsNone(sonuc["banka_ekstresi"])
        self.assertEqual(sonuc["ozet"]["toplam_gelir"], 100)

    def test_kayitli_esleme_ekstre_algilamasini_ezer(self):
        icerik = (
            "Tarih;Açıklama;Borç;Alacak\n"
            "01.12.2026;Satış;0;1.000\n"
        ).encode("utf-8")
        sonuc = dosya_dogrula(icerik, "ozel.csv", {"borc": "gider", "alacak": "gelir"})

        self.assertIsNone(sonuc["banka_ekstresi"])
        self.assertEqual(sonuc["ozet"]["toplam_gelir"], 1_000)

    def test_kategori_kurallari_ek_ve_kisa_kokleri_ayirir(self):
        self.assertEqual(kategori_ata("ATM nakit çekim", False, _anahtar), ("Diğer ödeme", False))
        self.assertEqual(kategori_ata("Çek tahsilatı", True, _anahtar), ("Çek tahsilatı", False))
        self.assertEqual(kategori_ata("Kredi kartı satış blokesi", True, _anahtar),
                         ("POS / kart satış tahsilatı", False))
        self.assertEqual(kategori_ata("Ofis kirası Aralık", False, _anahtar), ("Kira", False))
        self.assertEqual(kategori_ata("Kredi kullandırım", True, _anahtar), ("Kredi kullanımı", True))


    def test_cikisi_girisinden_fazla_ekstre_aktarimi_engellemez(self):
        # Tek hesapta maaş/vergi/tedarikçi ödemeleri başka hesaptan gelen
        # parayla yapılabilir; nakit bazlı farkı kâr marjı hatası değildir.
        icerik = (
            "Tarih;Açıklama;Tutar;Bakiye\n"
            "01.12.2026;GELEN EFT ALFA GIDA;100.000,00;400.000,00\n"
            "05.12.2026;MAAŞ ÖDEMESİ ARALIK;-210.000,00;190.000,00\n"
            "10.12.2026;GİB KDV ÖDEMESİ;-95.000,00;95.000,00\n"
        ).encode("utf-8")
        sonuc = dosya_dogrula(icerik, "ekstre.csv")
        self.assertFalse(sonuc["veri_kalitesi"]["aktarim_bloke"], sonuc["veri_kalitesi"]["bloke_nedenleri"])
        marj = [b for b in sonuc["veri_kalitesi"]["anomali_bulgulari"] if b["kod"] == "olağandışı_marj"]
        self.assertEqual(len(marj), 1)
        self.assertEqual(marj[0]["seviye"], "uyari")

    def test_tutarda_tl_eki_okunur(self):
        icerik = (
            "Tarih;Açıklama;Tutar;Bakiye\n"
            "01.12.2026;POS TAHSİLAT;1.250,50 TL;11.250,50 TL\n"
            "02.12.2026;KİRA ÖDEMESİ;-3.000,00 TL;8.250,50 TL\n"
        ).encode("utf-8")
        sonuc = dosya_dogrula(icerik, "ekstre.csv")
        self.assertEqual(sonuc["ozet"]["toplam_gelir"], 1_250.50)
        self.assertEqual(sonuc["ozet"]["toplam_gider"], 3_000)
        self.assertTrue(sonuc["banka_ekstresi"]["bakiye_dogrulandi"])


if __name__ == "__main__":
    unittest.main()

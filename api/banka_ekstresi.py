"""Banka hesap ekstresini (hesap hareketleri) işlem satırlarına çevirir.

KOBİ'lerin elindeki en güncel ve en güvenilir veri çoğu zaman bankanın
indirdiği hesap hareketleri dosyasıdır. Bu dosyalarda "Gelir/Gider" sütunu
yoktur; bunun yerine üç yaygın düzen görülür:

  1. Ayrı ``Borç`` ve ``Alacak`` sütunları. Müşteri ekstresinde Borç para
     çıkışı (gider), Alacak para girişidir (gelir).
  2. Tek, işaretli ``Tutar`` sütunu: eksi değer çıkış, artı değer giriş.
  3. ``Tutar`` + ``B/A`` (borç/alacak) yön sütunu.

Kurallar KazKaz'ın veri sözleşmesine uyar: hiçbir tutar tahmin edilmez,
belirsiz satırlar görünür uyarı üretir, AI kullanılmaz.

  - Kategori açıklamadaki anahtar kelimelerden deterministik olarak atanır;
    eşleşmeyen satırlar "Diğer tahsilat / Diğer ödeme" olarak kalır.
  - Kredi anaparası ve hesaplar arası virman gelir/gider değildir. Bu
    hareketler işlem listesine alınmaz; ayrı toplam olarak raporlanır ve her
    satır kullanıcıya uyarı olarak gösterilir.
  - Bakiye sütunu varsa ardışık satırların bakiye zinciri doğrulanır;
    kopukluk eksik satır veya kısmi dışa aktarım işaretidir.
"""

from __future__ import annotations

import math
from typing import Any, Callable, Dict, List, Optional, Tuple

# Ekstre başlık eş anlamlıları (normalize edilmiş: küçük harf, ASCII, "_").
EKSTRE_ALANLARI: Dict[str, str] = {
    "tarih": "tarih", "islem_tarihi": "tarih", "date": "tarih",
    "aciklama": "aciklama", "islem_aciklamasi": "aciklama", "aciklamalar": "aciklama",
    "islem": "aciklama", "description": "aciklama", "detay": "aciklama",
    "borc": "borc", "borc_tutari": "borc", "cikis": "borc", "para_cikisi": "borc",
    "alacak": "alacak", "alacak_tutari": "alacak", "giris": "alacak", "para_girisi": "alacak",
    "tutar": "tutar", "islem_tutari": "tutar", "amount": "tutar",
    "borc_alacak": "yon", "b_a": "yon", "ba": "yon", "yon": "yon",
    "bakiye": "bakiye", "kalan_bakiye": "bakiye", "balance": "bakiye",
}

# Standart işlem dosyasının gelir/gider başlıkları. Bunlardan biri varsa dosya
# ekstre değildir; standart yol kullanılır.
STANDART_TUTAR_BASLIKLARI = {"gelir", "gider", "income", "expense", "tahsilat", "odeme"}

BASLIK_ARAMA_SATIRI = 30
BAKIYE_TOLERANSI = 0.01

# (anahtar kelimeler, giriş kategorisi, çıkış kategorisi). Sıra önemlidir:
# "kredi kartı satış" POS kuralına, "kredi taksit" finansman kuralına düşmeli.
KATEGORI_KURALLARI: List[Tuple[Tuple[str, ...], str, str]] = [
    (("pos", "uye_isyeri", "sanal_pos", "kredi_karti_satis", "kart_satis"),
     "POS / kart satış tahsilatı", "Kartlı harcama"),
    (("maas", "ucret_odeme", "personel", "avans_odeme"),
     "Personel kaynaklı giriş", "Personel / maaş"),
    (("sgk", "ssk", "bagkur", "sosyal_guvenlik"),
     "SGK iadesi", "SGK primi"),
    (("vergi", "kdv", "muhtasar", "gelir_idaresi", "gib", "damga", "mtv"),
     "Vergi iadesi", "Vergi ödemesi"),
    (("kira",), "Kira geliri", "Kira"),
    (("komisyon", "masraf", "bsmv", "hesap_isletim", "kart_aidat", "eft_ucreti", "havale_ucreti"),
     "Banka masraf iadesi", "Banka masraf ve komisyonu"),
    (("faiz",), "Faiz geliri", "Faiz gideri"),
    (("elektrik", "dogalgaz", "dogal_gaz", "su_fatura", "enerjisa", "igdas",
      "turkcell", "vodafone", "turk_telekom", "superonline", "internet"),
     "Fatura iadesi", "Elektrik, su, iletişim"),
    (("akaryakit", "yakit", "opet", "shell", "petrol_ofisi", "aytemiz"),
     "Akaryakıt iadesi", "Akaryakıt"),
    (("cek",), "Çek tahsilatı", "Çek ödemesi"),
    (("eft", "havale", "fast"), "Gelen EFT / havale", "Giden EFT / havale"),
]

# Gelir/gider olmayan finansman ve iç transfer hareketleri.
FINANSMAN_KELIMELERI: Tuple[Tuple[str, str], ...] = (
    ("virman", "Hesaplar arası virman"),
    ("hesaplar_arasi", "Hesaplar arası virman"),
    ("kendi_hesab", "Hesaplar arası virman"),
    ("kredi_kullandirim", "Kredi kullanımı"),
    ("kredi_kullanim", "Kredi kullanımı"),
    ("kredi_taksit", "Kredi anapara / taksit ödemesi"),
    ("kredi_odeme", "Kredi anapara / taksit ödemesi"),
    ("kredi_anapara", "Kredi anapara / taksit ödemesi"),
    ("kmh", "Kredili mevduat hareketi"),
    ("doviz_alis", "Döviz alım-satım"),
    ("doviz_satis", "Döviz alım-satım"),
)

TOPLAM_SATIRI_KELIMELERI = ("toplam", "devreden", "devir", "acilis_bakiye", "kapanis_bakiye", "onceki_bakiye")

Normalleyici = Callable[[Any], str]
SayiOkuyucu = Callable[[Any, Optional[float]], Optional[float]]
TarihOkuyucu = Callable[[Any], Any]
HataEkleyici = Callable[..., None]


# Türkçe ekler ("maaşı", "kirası", "vergisi") yakalansın diye kelimeler token
# başından önek olarak aranır. Kısa ve başka kelimelerin öneki olabilen
# kökler ("çek" → "çekim", "pos" → "posta") yalnızca tam token olarak eşleşir.
TAM_TOKEN_KELIMELER = {"cek", "pos", "gib", "mtv", "kmh", "fast", "eft", "su"}


def _icerir(normal: str, kelime: str) -> bool:
    """Normalize açıklamada kelimeyi token sınırına saygı göstererek arar."""
    if kelime in TAM_TOKEN_KELIMELER:
        return f"_{kelime}_" in f"_{normal}_"
    return f"_{kelime}" in f"_{normal}_"


def ekstre_basligi_bul(
    satirlar: List[List[Any]],
    anahtar: Normalleyici,
    taban: Callable[[str], str] = lambda metin: metin,
) -> Optional[Tuple[int, Dict[int, str]]]:
    """Ekstre başlık satırını bulur; ekstre değilse ``None`` döner.

    Dönen satır numarası 1 tabanlıdır. Sütun eşlemesi indeks → ekstre alanı.
    """
    for sira, satir in enumerate(satirlar[:BASLIK_ARAMA_SATIRI], start=1):
        normal = {indeks: anahtar(deger) for indeks, deger in enumerate(satir) if deger not in (None, "")}
        if any(taban(ad) in STANDART_TUTAR_BASLIKLARI for ad in normal.values()):
            return None
        esleme: Dict[int, str] = {}
        for indeks, ad in normal.items():
            alan = EKSTRE_ALANLARI.get(ad) or EKSTRE_ALANLARI.get(taban(ad))
            if alan and alan not in esleme.values():
                esleme[indeks] = alan
        alanlar = set(esleme.values())
        tutar_var = {"borc", "alacak"}.issubset(alanlar) or "tutar" in alanlar
        if {"tarih", "aciklama"}.issubset(alanlar) and tutar_var:
            return sira, esleme
    return None


def _yon(deger: Any, anahtar: Normalleyici) -> Optional[str]:
    metin = anahtar(deger)
    if metin in {"b", "borc", "cikis"} or str(deger or "").strip() == "-":
        return "cikis"
    if metin in {"a", "alacak", "giris"} or str(deger or "").strip() == "+":
        return "giris"
    return None


def kategori_ata(aciklama: str, giris: bool, anahtar: Normalleyici) -> Tuple[str, bool]:
    """(kategori, finansman_mi) döner. Finansman hareketi gelir/gider değildir."""
    normal = anahtar(aciklama)
    for kelime, kategori in FINANSMAN_KELIMELERI:
        if _icerir(normal, kelime):
            return kategori, True
    for kelimeler, giris_kategorisi, cikis_kategorisi in KATEGORI_KURALLARI:
        if any(_icerir(normal, kelime) for kelime in kelimeler):
            return (giris_kategorisi if giris else cikis_kategorisi), False
    return ("Diğer tahsilat" if giris else "Diğer ödeme"), False


def _tarih_metni(deger: Any) -> Any:
    """"18.12.2026 14:35" gibi saatli metinlerden tarih kısmını ayırır."""
    if isinstance(deger, str) and " " in deger.strip():
        return deger.strip().split()[0]
    return deger


def _bakiye_zinciri(kayitlar: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Ardışık bakiyeleri her iki sırada dener; uyumsuz satırları döndürür."""
    bakiyeli = [k for k in kayitlar if k.get("_bakiye") is not None]
    if len(bakiyeli) < 2:
        return {"dogrulandi": False, "sira": None, "kopukluklar": []}

    def kopukluklar(artan: bool) -> List[int]:
        sorunlu: List[int] = []
        for onceki, sonraki in zip(bakiyeli, bakiyeli[1:]):
            if artan:
                beklenen = onceki["_bakiye"] + sonraki["_net"]
                gercek = sonraki["_bakiye"]
            else:
                beklenen = sonraki["_bakiye"] + onceki["_net"]
                gercek = onceki["_bakiye"]
            if abs(beklenen - gercek) > BAKIYE_TOLERANSI:
                sorunlu.append(sonraki["_satir"])
        return sorunlu

    artan_sorun = kopukluklar(True)
    azalan_sorun = kopukluklar(False)
    artan = len(artan_sorun) <= len(azalan_sorun)
    sorunlu = artan_sorun if artan else azalan_sorun
    return {
        "dogrulandi": not sorunlu,
        "sira": "eskiden_yeniye" if artan else "yeniden_eskiye",
        "kopukluklar": sorunlu,
    }


def ekstre_satirlari(
    satirlar: List[List[Any]],
    sayfa_adi: str,
    baslik: Tuple[int, Dict[int, str]],
    *,
    anahtar: Normalleyici,
    sayi: SayiOkuyucu,
    tarih: TarihOkuyucu,
    hata: HataEkleyici,
    hatalar: List[Dict[str, Any]],
    onizleme: List[Dict[str, Any]],
    maksimum_satir: int,
) -> Tuple[List[Dict[str, Any]], int, Dict[str, Any]]:
    """Ekstre satırlarını KazKaz işlem sözleşmesine çevirir.

    Dönüş ``excel_import._islem_satirlari`` ile aynıdır:
    (işlemler, reddedilen satır sayısı, sütun raporu). Rapor ayrıca
    ``banka_ekstresi`` özetini taşır.
    """
    baslik_no, esleme = baslik
    ham_basliklar = satirlar[baslik_no - 1] if baslik_no - 1 < len(satirlar) else []
    alan_indeksi = {alan: indeks for indeks, alan in esleme.items()}
    duzen = "borc_alacak" if {"borc", "alacak"}.issubset(alan_indeksi) else (
        "tutar_yon" if "yon" in alan_indeksi else "isaretli_tutar"
    )

    def hucre(hucreler: List[Any], alan: str) -> Any:
        indeks = alan_indeksi.get(alan)
        return hucreler[indeks] if indeks is not None and indeks < len(hucreler) else None

    islemler: List[Dict[str, Any]] = []
    tum_kayitlar: List[Dict[str, Any]] = []
    finansman: Dict[str, Dict[str, float]] = {}
    reddedilen = atlanan_toplam = 0
    gorulen: Dict[Tuple[Any, ...], int] = {}

    for satir_no, hucreler in enumerate(satirlar[baslik_no:], start=baslik_no + 1):
        if len(islemler) >= maksimum_satir:
            hata(hatalar, sayfa_adi, satir_no, "satir", f"{maksimum_satir:,} satır sınırından sonrası alınmadı.".replace(",", "."), "uyari", "satir_siniri")
            break
        if not any(deger not in (None, "") for deger in hucreler):
            continue
        aciklama = str(hucre(hucreler, "aciklama") or "").strip()
        ham_tarih = hucre(hucreler, "tarih")
        try:
            gun = tarih(_tarih_metni(ham_tarih))
        except (ValueError, TypeError):
            gun = None
        if gun is None:
            normal = anahtar(aciklama) or anahtar(ham_tarih)
            if any(_icerir(normal, kelime) for kelime in TOPLAM_SATIRI_KELIMELERI) or not aciklama:
                # Bankaların dipnot/devir/toplam satırları: işlem değildir.
                atlanan_toplam += 1
                continue
            reddedilen += 1
            hata(hatalar, sayfa_adi, satir_no, "tarih", "Ekstre satırının tarihi okunamadı.", "hata", "ekstre_tarih_okunamadi")
            continue
        try:
            if duzen == "borc_alacak":
                cikis = abs(sayi(hucre(hucreler, "borc"), 0) or 0)
                giris = abs(sayi(hucre(hucreler, "alacak"), 0) or 0)
            else:
                tutar = sayi(hucre(hucreler, "tutar"), 0) or 0
                if duzen == "tutar_yon":
                    yon = _yon(hucre(hucreler, "yon"), anahtar)
                    if yon is None:
                        raise ValueError("Borç/alacak yönü okunamadı (B veya A bekleniyor)")
                    giris, cikis = (abs(tutar), 0.0) if yon == "giris" else (0.0, abs(tutar))
                else:
                    giris, cikis = (tutar, 0.0) if tutar >= 0 else (0.0, -tutar)
            bakiye = sayi(hucre(hucreler, "bakiye"), None)
        except (ValueError, TypeError) as exc:
            reddedilen += 1
            hata(hatalar, sayfa_adi, satir_no, "tutar", str(exc), "hata", "ekstre_tutar_okunamadi")
            continue
        if giris and cikis:
            reddedilen += 1
            hata(hatalar, sayfa_adi, satir_no, "tutar", "Aynı satırda hem borç hem alacak var; satır bölünmeden aktarılamaz.", "hata", "ekstre_cift_yon")
            continue
        tum_kayitlar.append({"_satir": satir_no, "_net": giris - cikis, "_bakiye": bakiye})
        if not giris and not cikis:
            continue
        kategori, finansman_mi = kategori_ata(aciklama, giris > 0, anahtar)
        if finansman_mi:
            toplam = finansman.setdefault(kategori, {"giris": 0.0, "cikis": 0.0, "adet": 0})
            toplam["giris"] += giris
            toplam["cikis"] += cikis
            toplam["adet"] += 1
            hata(
                hatalar, sayfa_adi, satir_no, "kategori",
                f"\"{aciklama[:80]}\" {kategori.lower()} olarak tanındı; gelir/gider sayılmadı.",
                "uyari", "finansman_hareketi_ayrildi",
            )
            continue
        kayit = {
            "tarih": gun.isoformat(), "kategori": kategori,
            "gelir": giris, "gider": cikis,
        }
        parmak_izi = (kayit["tarih"], aciklama, giris, cikis, bakiye)
        if bakiye is None and parmak_izi in gorulen:
            hata(
                hatalar, sayfa_adi, satir_no, "satir",
                f"Satır {gorulen[parmak_izi]} ile aynı hareket; bakiye sütunu olmadığı için mükerrer olup olmadığını doğrulayın.",
                "uyari", "olasi_mukerrer_islem",
            )
        else:
            gorulen.setdefault(parmak_izi, satir_no)
        islemler.append(kayit)
        if len(onizleme) < 30:
            onizleme.append({"sayfa": sayfa_adi, "satir": satir_no, "aciklama": aciklama[:120], **kayit})

    zincir = _bakiye_zinciri(tum_kayitlar)
    if zincir["kopukluklar"]:
        ilkler = ", ".join(str(no) for no in zincir["kopukluklar"][:5])
        hata(
            hatalar, sayfa_adi, zincir["kopukluklar"][0], "bakiye",
            f"Bakiye zinciri {len(zincir['kopukluklar'])} noktada kopuk (satır {ilkler}). "
            "Ekstre eksik veya kısmi dışa aktarılmış olabilir; tam dönemi yeniden indirin.",
            "uyari", "ekstre_bakiye_kopuk",
        )
    elif "bakiye" not in alan_indeksi:
        hata(
            hatalar, sayfa_adi, baslik_no, "bakiye",
            "Ekstrede bakiye sütunu yok; satırların eksiksiz olduğu doğrulanamadı.",
            "uyari", "ekstre_bakiye_yok",
        )
    diger = sum(1 for k in islemler if k["kategori"] in {"Diğer tahsilat", "Diğer ödeme"})
    if diger:
        hata(
            hatalar, sayfa_adi, baslik_no, "kategori",
            f"{diger} hareketin açıklaması tanınmadı ve 'Diğer tahsilat/ödeme' olarak sınıflandı.",
            "uyari", "ekstre_kategorisiz",
        )

    bakiyeler = [k["_bakiye"] for k in tum_kayitlar if k["_bakiye"] is not None]
    acilis = kapanis = None
    if bakiyeler and zincir["sira"]:
        ilk = next(k for k in tum_kayitlar if k["_bakiye"] is not None)
        son = next(k for k in reversed(tum_kayitlar) if k["_bakiye"] is not None)
        if zincir["sira"] == "eskiden_yeniye":
            acilis, kapanis = ilk["_bakiye"] - ilk["_net"], son["_bakiye"]
        else:
            acilis, kapanis = son["_bakiye"] - son["_net"], ilk["_bakiye"]
    elif len(bakiyeler) == 1:
        tek = next(k for k in tum_kayitlar if k["_bakiye"] is not None)
        acilis, kapanis = tek["_bakiye"] - tek["_net"], tek["_bakiye"]

    def yuvarla(deger: Optional[float]) -> Optional[float]:
        return None if deger is None or not math.isfinite(deger) else round(deger, 2)

    taninan = [
        {"indeks": indeks, "baslik": str(ham_basliklar[indeks]) if indeks < len(ham_basliklar) else alan,
         "normalize": anahtar(ham_basliklar[indeks]) if indeks < len(ham_basliklar) else alan,
         "alan": alan}
        for indeks, alan in sorted(esleme.items())
    ]
    rapor: Dict[str, Any] = {
        "taninan_sutunlar": taninan,
        "cozulemeyen_sutunlar": [],
        "tam_eslesme": True,
        "banka_ekstresi": {
            "duzen": duzen,
            "hareket_sayisi": len(tum_kayitlar),
            "gelir_gider_islem_sayisi": len(islemler),
            "atlanan_toplam_satirlari": atlanan_toplam,
            "acilis_bakiyesi": yuvarla(acilis),
            "kapanis_bakiyesi": yuvarla(kapanis),
            "bakiye_dogrulandi": zincir["dogrulandi"],
            "satir_sirasi": zincir["sira"],
            "finansman_hareketleri": [
                {"kategori": kategori, "adet": int(toplam["adet"]),
                 "giris": round(toplam["giris"], 2), "cikis": round(toplam["cikis"], 2)}
                for kategori, toplam in sorted(finansman.items())
            ],
            "not": "Bakiye yalnız bu banka hesabını yansıtır; şirketin toplam nakdi değildir.",
        },
    }
    return islemler, reddedilen, rapor

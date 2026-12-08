"""Isolated sample data and lifecycle helpers for the public 24-hour demo."""

import uuid
from decimal import Decimal
from datetime import timedelta

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.utils import timezone

from .inventory_services import ensure_inventory_locations
from .models import (
    Bidhaa,
    BusinessSubscription,
    DemoSession,
    Duka,
    Mteja,
    ProductStock,
    Profile,
)
from .tenant import reset_current_duka, set_current_duka_id


_DEMO_PRODUCTS = {
    "FASHION": {
        "sw": ["T-shirt ya pamba", "Shati la mikono mirefu", "Suruali ya jeans", "Gauni la kawaida", "Sketi ya kitenge", "Kanga ya pamba", "Sweta jepesi", "Viatu vya ngozi", "Sandali za wazi", "Mkoba wa bega", "Mkanda wa ngozi", "Shati la polo"],
        "en": ["Cotton T-shirt", "Long-sleeve shirt", "Denim jeans", "Everyday dress", "Kitenge skirt", "Cotton kanga", "Light sweater", "Leather shoes", "Open sandals", "Shoulder bag", "Leather belt", "Polo shirt"],
    },
    "COMPUTERS": {
        "sw": ["Kompyuta mpakato 14 inch", "Kibodi isiyotumia waya", "Kipanya cha kompyuta", "Skrini ya kompyuta 22 inch", "Printa ya ofisi", "Diski ya SSD 512GB", "Kumbukumbu ya RAM 8GB", "Diski ya USB 64GB", "Ruta ya Wi-Fi", "Chaja ya kompyuta", "Kamera ya CCTV", "Kebo ya HDMI"],
        "en": ["14-inch laptop", "Wireless keyboard", "Computer mouse", "22-inch monitor", "Office printer", "512GB SSD drive", "8GB RAM module", "64GB USB drive", "Wi-Fi router", "Laptop charger", "CCTV camera", "HDMI cable"],
    },
    "SUPERMARKET": {
        "sw": ["Sukari 1kg", "Mchele 1kg", "Unga wa mahindi 2kg", "Mafuta ya kupikia 1L", "Maji ya kunywa 1.5L", "Maziwa 500ml", "Chumvi 1kg", "Sabuni ya kufulia", "Biskuti za chai", "Mkate wa kawaida", "Juisi ya matunda 1L", "Soda 500ml"],
        "en": ["Sugar 1kg", "Rice 1kg", "Maize flour 2kg", "Cooking oil 1L", "Drinking water 1.5L", "Milk 500ml", "Table salt 1kg", "Laundry soap", "Tea biscuits", "White bread", "Fruit juice 1L", "Soda 500ml"],
    },
    "COSMETICS": {
        "sw": ["Krimu ya mwili 400ml", "Shampuu ya nywele 500ml", "Mafuta ya nywele 250ml", "Manukato 50ml", "Sabuni ya uso", "Krimu ya kulainisha ngozi", "Rangi ya midomo", "Wigi la kati", "Kucha bandia", "Mafuta ya kuondoa vipodozi", "Brashi ya vipodozi", "Manukato ya kwapa 150ml"],
        "en": ["Body lotion 400ml", "Hair shampoo 500ml", "Hair oil 250ml", "Perfume 50ml", "Facial cleansing soap", "Skin moisturiser", "Everyday lipstick", "Medium-length wig", "Artificial nails", "Makeup remover", "Makeup brush", "Deodorant 150ml"],
    },
    "PHARMACY": {
        "sw": ["Paracetamol 500mg", "Vidonge vya vitamin C", "Dawa ya kikohozi", "Plasta za jeraha", "Kipimajoto cha mwili", "Dawa ya kusafisha kidonda", "Glovu za uchunguzi", "Barakoa za uso", "Dawa ya mzio", "ORS ya kurejesha maji", "Dawa ya tumbo", "Pamba ya hospitali"],
        "en": ["Paracetamol 500mg", "Vitamin C tablets", "Cough mixture", "Adhesive wound plasters", "Digital thermometer", "Wound antiseptic", "Examination gloves", "Medical face masks", "Allergy relief tablets", "Oral rehydration salts", "Antacid tablets", "Medical cotton wool"],
    },
    "HARDWARE": {
        "sw": ["Mfuko wa saruji 50kg", "Misumari ya inchi 2", "Rangi nyeupe 4L", "Bomba la maji nusu inchi", "Nondo ya chuma 10mm", "Kufuli la mlango", "Nyundo ya chuma", "Waya wa umeme 10m", "Gundi ya vigae 5kg", "Seti ya spana", "Bomba la PVC 3m", "Glovu za kazi"],
        "en": ["Cement bag 50kg", "2-inch nails", "White paint 4L", "Half-inch water pipe", "10mm steel bar", "Door padlock", "Steel claw hammer", "Electrical wire 10m", "Tile adhesive 5kg", "Spanner set", "PVC pipe 3m", "Work gloves"],
    },
    "RESTAURANT": {
        "sw": ["Chipsi mayai", "Wali wa kuku", "Ugali na nyama", "Pilau ya nyama", "Samaki na wali", "Chai ya maziwa", "Kahawa ya moto", "Juisi ya embe", "Soda 500ml", "Sambusa ya nyama", "Saladi ya mboga", "Chapati ya ngano"],
        "en": ["Chips and eggs", "Chicken and rice", "Ugali and beef", "Beef pilau", "Fish and rice", "Milk tea", "Hot coffee", "Mango juice", "Soda 500ml", "Meat samosa", "Garden salad", "Wheat chapati"],
    },
    "STATIONERY": {
        "sw": ["Daftari la mazoezi", "Daftari la kawaida", "Kalamu ya wino wa bluu", "Penseli ya HB", "Kifutio cheupe", "Rula ya sentimita 30", "Karatasi ya A4", "Jalada la nyaraka", "Kalamu ya kuchorea", "Kikokotoo cha mfukoni", "Gundi ya karatasi", "Bahasha ya A4"],
        "en": ["Exercise book", "Ruled notebook", "Blue ink pen", "HB pencil", "White eraser", "30cm ruler", "A4 paper pack", "Document folder", "Marker pen", "Pocket calculator", "Paper glue stick", "A4 envelope"],
    },
    "PHONES": {
        "sw": ["Simu ya kisasa ya Android", "Kava la simu", "Kinga ya kioo cha simu", "Chaja ya USB-C", "Kebo ya USB-C", "Betri ya akiba 10000mAh", "Sikilizia masikioni za waya", "Kadi ya kumbukumbu 64GB", "Saa janja", "Betri ya simu", "Kipaza sauti cha Bluetooth", "Adapta ya umeme"],
        "en": ["Android smartphone", "Phone protective case", "Phone screen protector", "USB-C charger", "USB-C cable", "10000mAh power bank", "Wired earphones", "64GB memory card", "Smart watch", "Phone battery", "Bluetooth speaker", "Power adapter"],
    },
    "AUTOPARTS": {
        "sw": ["Chujio la mafuta", "Pedi za breki", "Betri ya gari 12V", "Vifutio vya kioo cha gari", "Mafuta ya injini 1L", "Taa ya mbele ya gari", "Mkanda wa injini", "Plagi ya cheche", "Kioo cha pembeni", "Chujio la hewa", "Bomba la kupoza injini", "Kofia ya vali ya tairi"],
        "en": ["Oil filter", "Brake pads", "12V car battery", "Windscreen wipers", "Engine oil 1L", "Car headlamp", "Engine drive belt", "Spark plug", "Side mirror", "Air filter", "Radiator hose", "Tyre valve cap"],
    },
    "FURNITURE": {
        "sw": ["Kiti cha mbao", "Meza ya chakula", "Kitanda cha mtu mmoja", "Kabati la nguo", "Sofa ya viti vitatu", "Rafu ya vitabu", "Godoro la povu", "Dawati la ofisi", "Kiti cha plastiki", "Meza ya pembeni", "Kioo cha ukutani", "Kabati la jikoni"],
        "en": ["Wooden chair", "Dining table", "Single bed frame", "Clothes wardrobe", "Three-seat sofa", "Bookshelf", "Foam mattress", "Office desk", "Plastic chair", "Side table", "Wall mirror", "Kitchen cabinet"],
    },
    "GENERAL": {
        "sw": ["Sabuni ya kuogea", "Mafuta ya kupikia 1L", "Maji ya kunywa 1.5L", "Kebo ya kuchajia simu", "T-shirt ya pamba", "Sukari 1kg", "Daftari la mazoezi", "Taa ya LED", "Begi la matumizi", "Chupa ya maji", "Kikombe cha chai", "Sponji ya kuoshea"],
        "en": ["Bathing soap", "Cooking oil 1L", "Drinking water 1.5L", "Phone charging cable", "Cotton T-shirt", "Sugar 1kg", "Exercise book", "LED bulb", "Shopping bag", "Water bottle", "Tea mug", "Washing sponge"],
    },
}

_DEMO_PRICE_BASE = {
    "FASHION": 18000,
    "COMPUTERS": 45000,
    "SUPERMARKET": 2500,
    "COSMETICS": 7000,
    "PHARMACY": 2500,
    "HARDWARE": 5000,
    "RESTAURANT": 4000,
    "STATIONERY": 800,
    "PHONES": 5000,
    "AUTOPARTS": 6000,
    "FURNITURE": 15000,
    "GENERAL": 3500,
}


def cleanup_expired_demo_sessions(now=None):
    """Expire demo logins while preserving any business data still referenced."""
    now = now or timezone.now()
    expired = DemoSession.objects.filter(
        expires_at__lte=now,
        user__isnull=False,
    ).only("pk", "user_id")
    for row in expired.iterator(chunk_size=100):
        try:
            with transaction.atomic():
                demo = (
                    DemoSession.objects.select_for_update()
                    .filter(pk=row.pk, expires_at__lte=now, user__isnull=False)
                    .first()
                )
                if not demo:
                    continue
                user_id = demo.user_id
                demo.user = None
                demo.save(update_fields=["user"])
                User.objects.filter(pk=user_id).delete()
        except ProtectedError:
            # Keep linked sales, stock, and other business history intact.
            # The demo session is still detached so it cannot block every
            # landing-page request on the next cleanup pass.
            with transaction.atomic():
                demo = (
                    DemoSession.objects.select_for_update()
                    .filter(pk=row.pk, expires_at__lte=now, user__isnull=False)
                    .first()
                )
                if not demo:
                    continue
                user_id = demo.user_id
                demo.user = None
                demo.save(update_fields=["user"])
                User.objects.filter(pk=user_id).update(is_active=False)


def create_guided_demo(username, business_name, business_type, language="sw"):
    """Create one isolated owner, store, catalogue, sample customers and sales."""
    token = uuid.uuid4()
    now = timezone.now()
    safe_language = "en" if str(language).lower().startswith("en") else "sw"
    generated_username = f"tc-demo-{token.hex[:20]}"
    display_names = {
        "sw": ["Juma wa Mfano", "Asha wa Mfano", "Neema wa Mfano", "Baraka wa Mfano"],
        "en": ["Juma Sample", "Asha Sample", "Neema Sample", "Baraka Sample"],
    }

    with transaction.atomic():
        user = User.objects.create_user(
            username=generated_username,
            email="",
            password=None,
        )
        user.first_name = username[:30]
        user.save(update_fields=["first_name"])

        profile, _ = Profile.objects.get_or_create(user=user)
        profile.ni_admin = True
        profile.ni_cashier = False
        profile.ni_stoo = False
        profile.ruhusa_mauzo = True
        profile.ruhusa_stoo = True
        profile.ruhusa_wateja = True
        profile.ruhusa_matumizi = True
        profile.ruhusa_ripoti = True
        profile.ruhusa_mawasiliano = True
        profile.save(update_fields=[
            "ni_admin", "ni_cashier", "ni_stoo", "ruhusa_mauzo", "ruhusa_stoo",
            "ruhusa_wateja", "ruhusa_matumizi", "ruhusa_ripoti", "ruhusa_mawasiliano",
        ])

        store = Duka.objects.create(
            mwenye_duka=user,
            jina_la_duka=business_name,
            business_type=business_type,
            currency="TZS",
            inventory_location_mode=True,
            terminal_name="JARIBIO" if safe_language == "sw" else "TRIAL",
            simu="",
            email=None,
        )
        profile.duka = store
        profile.save(update_fields=["duka"])

        # The existing subscription gate expires at the same 24-hour mark.
        subscription = BusinessSubscription.objects.get(user=user)
        subscription.plan_type = "TRIAL"
        subscription.is_active = True
        subscription.trial_start_date = now - timedelta(days=29)
        subscription.save(update_fields=["plan_type", "is_active", "trial_start_date"])

        demo = DemoSession.objects.create(
            token=token,
            user=user,
            username=username,
            business_name=business_name,
            business_type=business_type,
            language_code=safe_language,
            expires_at=now + timedelta(hours=24),
        )

        tenant_token = set_current_duka_id(store.pk)
        try:
            _, sales_location = ensure_inventory_locations(store)
            products = _DEMO_PRODUCTS.get(business_type, _DEMO_PRODUCTS["GENERAL"])[safe_language]
            base_price = _DEMO_PRICE_BASE.get(business_type, _DEMO_PRICE_BASE["GENERAL"])
            created_products = []
            for index, product_name in enumerate(products):
                selling_price = Decimal(base_price + (index % 6) * max(base_price // 4, 100))
                product = Bidhaa.all_objects.create(
                    duka=store,
                    jina_la_bidhaa=product_name,
                    bei_ya_kununulia=(selling_price * Decimal("0.70")).quantize(Decimal("0.01")),
                    bei_ya_kuuzia=selling_price,
                    idadi_stoo=12 + (index % 7),
                )
                ProductStock.all_objects.create(
                    bidhaa=product,
                    location=sales_location,
                    quantity=12 + (index % 7),
                )
                created_products.append(product)

            customers = []
            for index, customer_name in enumerate(display_names[safe_language]):
                customers.append(Mteja.all_objects.create(
                    duka=store,
                    majina_kamili=customer_name,
                    namba_ya_simu=f"07120000{index + 1:02d}",
                    whatsapp_no="",
                    aina="binafsi",
                    marketing_opt_in=False,
                ))

        finally:
            reset_current_duka(tenant_token)

    return user, demo

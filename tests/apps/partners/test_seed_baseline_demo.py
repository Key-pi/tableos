"""Demo data used by Docker and for manual testing (`seed_baseline_demo`).

Four venues set up differently (owner, 2026-11-07): Night Owl · Поділ with
everything on, Night Owl · Оболонь in its network, Riverstone Cafe and the
plant shop «Зелена полиця»."""

import re
import shutil
import tempfile
from datetime import datetime, time, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.analytics.models import TrafficSource
from apps.bonuses.models import BonusProgram, BonusTransaction
from apps.bonuses.services import get_bonus_ledger_balance
from apps.employees.models import EmployeeProfile
from apps.menu.models import (
    MenuCategory,
    MenuItem,
    MenuItemVariant,
    Modifier,
    ModifierGroup,
    StockMovement,
)
from apps.menu.options import choices_for, needs_choice
from apps.menu.stock import LOW_STOCK, count_stock
from apps.orders.kitchen import screen_by_token
from apps.orders.models import KitchenScreen
from apps.partners.models import BotInstance, Network, OpeningHours, Partner, PartnerBotSettings
from apps.tables.models import Table
from apps.users.models import GuestProfile, TelegramAccount, User
from bot.services.runtime import load_active_bot_configs
from tests.stock import stock_of

CAFE_TOKEN = "111111111:AAEcafecafecafecafecafecafecafe"
HOOKAH_TOKEN = "222222222:AAEhookahhookahhookahhookahhook"
SHOP_TOKEN = "333333333:AAEshopshopshopshopshopshopshops"
TESTER_ID = 555000111
PODIL, OBOLON, CAFE, SHOP = (
    "night-owl-hookah", "night-owl-obolon", "riverstone-cafe", "green-shelf-plants"
)


def _seed(**options) -> str:
    out = StringIO()
    defaults = {
        "hookah_bot_token": "",
        "hookah_bot_username": "",
        "cafe_bot_token": "",
        "cafe_bot_username": "",
        "shop_bot_token": "",
        "shop_bot_username": "",
        "telegram_id": "",
        "telegram_username": "",
    }
    defaults.update(options)
    call_command("seed_baseline_demo", stdout=out, **defaults)
    return out.getvalue()


def _settings(slug) -> PartnerBotSettings:
    return PartnerBotSettings.objects.get(partner__slug=slug)


# The seed hashes a password for every demo user; a fast hasher keeps this quick.
@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SeedBaselineDemoTests(TestCase):
    def setUp(self):
        # The shop's logo is a file: kept out of the project's media.
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=media)
        override.enable()
        self.addCleanup(override.disable)

    def test_demo_menu_is_ukrainian_and_old_names_are_renamed_in_place(self):
        _seed()
        cafe = Partner.objects.get(slug=CAFE)
        MenuCategory.objects.filter(partner=cafe, name="Сніданки").update(name="Завтраки")
        BonusProgram.objects.filter(partner=cafe, name="Кешбек 5%").update(name="Cashback 5%")

        _seed()

        self.assertFalse(MenuCategory.objects.filter(partner=cafe, name="Завтраки").exists())
        breakfast = MenuCategory.objects.get(partner=cafe, name="Сніданки")
        self.assertIn("Сирники", breakfast.items.values_list("name", flat=True))
        self.assertEqual(
            BonusProgram.objects.filter(partner=cafe, name__in=["Кешбек 5%", "Cashback 5%"])
            .values_list("name", flat=True)
            .get(),
            "Кешбек 5%",
        )

    def test_four_venues_set_up_differently(self):
        output = _seed()

        self.assertEqual(
            set(Partner.objects.values_list("slug", flat=True)), {PODIL, OBOLON, CAFE, SHOP}
        )
        for slug in (PODIL, OBOLON, CAFE, SHOP):
            _settings(slug).full_clean()
        # Night Owl · Поділ: everything on.
        podil = _settings(PODIL)
        modules = [f.name for f in podil._meta.concrete_fields if f.name.startswith("module_")]
        self.assertEqual([name for name in modules if not getattr(podil, name)], [])
        self.assertTrue(
            podil.staff_call_waiter_enabled and podil.staff_call_bartender_enabled
            and podil.staff_call_hookah_enabled
        )
        # The cafe: tables and delivery, no post, staff in the bot, no Russian.
        cafe = _settings(CAFE)
        self.assertTrue(cafe.module_tables_enabled and cafe.module_delivery_enabled)
        self.assertFalse(cafe.module_shipping_enabled or cafe.module_staff_screen_enabled)
        self.assertEqual((cafe.language_ru, cafe.language_en), (False, True))
        lunch = MenuCategory.objects.get(partner__slug=CAFE, name="Бізнес-ланч")
        self.assertEqual(lunch.available_weekdays, [0, 1, 2, 3, 4])
        # The shop: no tables, kitchen or calls; pickup, courier and post.
        shop = _settings(SHOP)
        self.assertFalse(
            shop.module_tables_enabled or shop.module_kitchen_screen_enabled
            or shop.module_staff_call_enabled
        )
        self.assertTrue(shop.module_shipping_enabled and shop.module_quick_sale_enabled)
        self.assertFalse(Table.objects.filter(partner__slug=SHOP).exists())
        self.assertFalse(OpeningHours.objects.filter(partner__slug=SHOP, scope="").exists())
        self.assertEqual(OpeningHours.objects.filter(partner__slug=PODIL).count(), 14)
        self.assertIn(
            "доставка: ежедневно 10:00–22:00, 60 грн, бесплатно от 800 грн", output
        )
        # Bots: none runnable yet; the second point has none of its own.
        for slug in (PODIL, CAFE, SHOP):
            bot = BotInstance.objects.get(partner__slug=slug)
            self.assertFalse(bot.is_active)
            self.assertEqual(bot.token_status_label, "placeholder")
        self.assertFalse(BotInstance.objects.filter(partner__slug=OBOLON).exists())
        self.assertEqual(load_active_bot_configs(), [])
        self.assertTrue(User.objects.get(username="platform_admin").is_superuser)
        for env_name in ("DEMO_CAFE_BOT_TOKEN", "DEMO_SHOP_BOT_TOKEN", "DEMO_TELEGRAM_ID"):
            self.assertIn(env_name, output)

    def test_stock_where_it_is_counted(self):
        _seed()
        self.assertEqual(
            {slug: _settings(slug).module_stock_enabled for slug in (PODIL, OBOLON, CAFE, SHOP)},
            {PODIL: True, OBOLON: False, CAFE: True, SHOP: True},
        )
        shirt = MenuItem.objects.get(public_id="SMKMR001")
        self.assertTrue(shirt.track_stock)
        levels = dict(shirt.variants.values_list("name", "stock_item__quantity"))
        self.assertEqual(levels["XL"], 0)  # sold out
        self.assertTrue(0 < levels["L"] <= LOW_STOCK)  # little left
        self.assertFalse(MenuItem.objects.get(public_id="SMKMR003").track_stock)  # certificates
        self.assertEqual(stock_of(MenuItem.objects.get(public_id="PLTBG003")), 0)
        self.assertTrue(MenuItem.objects.get(public_id="CAFBN002").track_stock)
        # The levels start as counts in «Движение остатков».
        self.assertTrue(StockMovement.objects.filter(item=shirt, reason="count").exists())

    def test_seeding_again_keeps_the_levels(self):
        _seed()
        mouthpiece = MenuItem.objects.get(public_id="SMKMR002")
        count_stock(item=mouthpiece, variant=None, quantity=3)
        _seed()
        self.assertEqual(stock_of(mouthpiece), 3)

    def test_the_floor_plan_and_seeding_again_keeps_the_layout(self):
        from apps.tables.floor_plan import save_hall_layout
        from apps.tables.models import Hall, Table

        _seed()
        self.assertTrue(_settings("night-owl-hookah").module_floor_plan_enabled)
        self.assertFalse(_settings("green-shelf-plants").module_floor_plan_enabled)
        halls = list(Hall.objects.filter(partner__slug="night-owl-hookah"))
        self.assertEqual([hall.name for hall in halls], ["Зал", "Тераса"])
        placed = Table.objects.filter(partner__slug="night-owl-hookah").exclude(plan_x=None)
        self.assertEqual(placed.count(), 8)
        # The owner moves a table; a re-run does not put it back.
        table = Table.objects.get(partner__slug="night-owl-hookah", number=3)
        save_hall_layout(partner_id=table.partner_id, hall_id=halls[1].id, placements=[
            {"table": table.id, "x": 6, "y": 3, "w": 2, "h": 2, "shape": "square"},
        ])
        _seed()
        table.refresh_from_db()
        self.assertEqual((table.plan_x, table.plan_y), (6, 3))

    def test_bookings_once_and_one_shows_on_the_plan(self):
        from apps.tables.floor_plan import table_states
        from apps.tables.models import Reservation

        _seed()
        podil = Partner.objects.get(slug="night-owl-hookah")
        self.assertEqual(Reservation.objects.filter(partner=podil).count(), 2)
        states = {state["state"] for state in table_states(podil.id).values()}
        self.assertIn("reserved", states)
        self.assertEqual(Reservation.objects.filter(partner__slug="green-shelf-plants").count(), 0)
        _seed()  # a re-run adds none
        self.assertEqual(Reservation.objects.filter(partner=podil).count(), 2)

    def test_the_staff_schedule_once(self):
        # PQ-066/067: Поділ has shifts for last, this and next week (waiters
        # with their tables), and the shifts already over are marked in the
        # timesheet — so «График», «Табель» and «Зарплата» show at once.
        from apps.employees.models import StaffShift, WorkPeriod
        from apps.employees.payroll import payroll
        from apps.employees.schedule import venue_zone, week_start

        _seed()
        podil = Partner.objects.get(slug=PODIL)
        zone = venue_zone(podil)
        now = timezone.now()
        this_week = week_start(now.astimezone(zone).date())
        shifts = StaffShift.objects.filter(partner=podil)
        for week in (this_week - timedelta(days=7), this_week, this_week + timedelta(days=7)):
            with self.subTest(week=week):
                start = datetime.combine(week, time.min, tzinfo=zone)
                self.assertTrue(shifts.filter(starts_at__gte=start,
                                              starts_at__lt=start + timedelta(days=7)).exists())
        self.assertTrue(EmployeeProfile.objects.filter(partner=podil,
                                                       user__username="smoke_waiter_2").exists())
        bohdan = shifts.filter(employee__user__username="smoke_waiter_1").first()
        anna = shifts.filter(employee__user__username="smoke_waiter_2").first()
        self.assertEqual(list(bohdan.halls.values_list("name", flat=True)), ["Тераса"])
        self.assertEqual(sorted(anna.tables.values_list("number", flat=True)), [1, 2, 5])
        self.assertFalse(_settings(PODIL).waiters_by_tables)  # the tester switches it on

        marks = WorkPeriod.objects.filter(partner=podil)
        self.assertFalse(marks.filter(ended_at__isnull=True).exists())
        self.assertFalse(marks.filter(ended_at__gt=now).exists())
        self.assertTrue(marks.filter(shift__isnull=True).exists())  # «вне графика»
        late = [mark for mark in marks.filter(shift__isnull=False).select_related("shift")
                if (mark.started_at - mark.shift.starts_at).total_seconds() > 15 * 60]
        self.assertTrue(late)
        last_week = (this_week - timedelta(days=7), this_week - timedelta(days=1))
        worked = {row.employee.user.username: row.hours for row in payroll(podil, *last_week)}
        self.assertGreater(worked["smoke_waiter_1"], 0)
        self.assertGreater(worked["smoke_waiter_2"], 0)

        counts = (shifts.count(), marks.count())
        _seed(keep_existing=True)
        _seed()
        self.assertEqual((shifts.count(), marks.count()), counts)  # once

    def test_no_mark_ends_after_the_seed(self):
        # Seeded a minute after a shift ended: its mark is not put in the future.
        from zoneinfo import ZoneInfo

        from apps.employees.models import WorkPeriod

        moment = datetime(2026, 12, 4, 20, 1, tzinfo=ZoneInfo("Europe/Kyiv"))  # a Friday
        with patch("apps.partners.management.commands.seed_baseline_demo.timezone.now",
                   return_value=moment):
            _seed()
        self.assertTrue(WorkPeriod.objects.exists())
        self.assertFalse(WorkPeriod.objects.filter(ended_at__gt=moment).exists())

    def test_the_staff_schedule_comes_to_a_kept_venue(self):
        # A database seeded before the schedules: Docker's start adds them once.
        from apps.employees.models import StaffShift, WorkPeriod

        _seed()
        WorkPeriod.objects.all().delete()
        StaffShift.objects.all().delete()
        EmployeeProfile.objects.filter(user__username="smoke_waiter_2").delete()
        User.objects.filter(username="smoke_waiter_2").delete()
        PartnerBotSettings.objects.filter(partner__slug=PODIL).update(
            module_staff_schedule_enabled=False)

        output = _seed(keep_existing=True)

        self.assertTrue(_settings(PODIL).module_staff_schedule_enabled)
        self.assertTrue(StaffShift.objects.filter(employee__user__username="smoke_waiter_2")
                        .exists())
        self.assertTrue(WorkPeriod.objects.exists())
        self.assertIn("графики сотрудников", output)

    def test_own_shifts_are_left_alone(self):
        from apps.employees.models import StaffShift, WorkPeriod
        from apps.employees.schedule import save_shift

        _seed()
        WorkPeriod.objects.all().delete()
        StaffShift.objects.all().delete()
        podil = Partner.objects.get(slug=PODIL)
        save_shift(partner_id=podil.id, user=User.objects.get(username="smoke_owner_1"),
                   employee_id=EmployeeProfile.objects.get(
                       partner=podil, user__username="smoke_waiter_1").pk,
                   day=timezone.now().date() + timedelta(days=3), start=time(10), end=time(12))
        PartnerBotSettings.objects.filter(partner=podil).update(
            module_staff_schedule_enabled=False)

        _seed(keep_existing=True)

        self.assertEqual(StaffShift.objects.count(), 1)
        self.assertFalse(WorkPeriod.objects.exists())
        self.assertFalse(_settings(PODIL).module_staff_schedule_enabled)

    def test_the_warehouse_and_tech_cards_once(self):
        # PQ-064: Поділ has ingredients, tech cards of the coffee, the syrups
        # and the hookahs, a posted receipt and a write-off — so the
        # warehouse, the cost of a portion and the reports show at once.
        from apps.menu.models import StockDocument, StockItem, TechCard
        from apps.menu.tech_cards import card_for, costing

        output = _seed()
        podil = Partner.objects.get(slug=PODIL)
        settings = _settings(PODIL)
        self.assertTrue(settings.module_stock_enabled and settings.module_tech_cards_enabled)
        left = dict(StockItem.objects.filter(partner=podil, menu_named=False)
                    .values_list("name", "quantity"))
        self.assertEqual((left["Кава в зернах"], left["Молоко"], left["Вугілля кокосове"]),
                         (Decimal(1000), Decimal(4500), Decimal(72)))
        latte = MenuItem.objects.get(partner=podil, name="Лате")
        big = latte.variants.get(name="400 мл")
        # One portion of 300 ml: 18 g × 0.90 + 200 ml × 0.05.
        self.assertEqual(costing(latte, stock_on=True).cost, Decimal("26.20"))
        self.assertEqual(sorted(card_for(latte, big).lines.values_list("amount", flat=True)),
                         [Decimal(18), Decimal(300)])
        caramel = Modifier.objects.get(partner=podil, group__name="Сироп", name="Карамель")
        self.assertTrue(TechCard.objects.filter(modifier=caramel).exists())
        hookah = MenuItem.objects.get(partner=podil, public_id="SMKHK001")
        self.assertEqual(set(card_for(hookah).lines.values_list("stock_item__name", flat=True)),
                         {"Табак", "Вугілля кокосове"})
        documents = StockDocument.objects.filter(partner=podil)
        self.assertEqual(sorted(documents.values_list("kind", "status")),
                         [("receipt", "posted"), ("write_off", "posted")])
        self.assertEqual(documents.get(kind="write_off").reason, "spoiled")
        self.assertIn("склад и техкарты", output)
        self.assertFalse(TechCard.objects.exclude(partner=podil).exists())

        counts = (TechCard.objects.count(), documents.count(), StockItem.objects.count())
        _seed(keep_existing=True)
        _seed()
        self.assertEqual((TechCard.objects.count(), documents.count(), StockItem.objects.count()),
                         counts)  # once

    def test_the_warehouse_comes_to_a_kept_venue(self):
        # A database seeded before the warehouse: Docker's start adds it once,
        # unless the tester already keeps their own documents.
        from apps.menu.models import StockDocument, TechCard

        _seed()
        TechCard.objects.all().delete()
        StockDocument.objects.all().delete()
        PartnerBotSettings.objects.filter(partner__slug=PODIL).update(
            module_tech_cards_enabled=False)

        _seed(keep_existing=True)

        self.assertTrue(_settings(PODIL).module_tech_cards_enabled)
        self.assertTrue(TechCard.objects.exists())
        self.assertEqual(StockDocument.objects.count(), 2)

        TechCard.objects.all().delete()
        StockDocument.objects.exclude(kind="receipt").delete()
        _seed(keep_existing=True)
        self.assertFalse(TechCard.objects.exists())  # the tester's receipt: theirs

        StockDocument.objects.all().delete()
        own = TechCard.objects.create(partner=Partner.objects.get(slug=PODIL),
                                      item=MenuItem.objects.get(public_id="SMKDR002",
                                                                partner__slug=PODIL))
        _seed(keep_existing=True)
        self.assertEqual(list(TechCard.objects.all()), [own])  # their own card, no documents
        self.assertFalse(StockDocument.objects.exists())

    def test_delivery_zones_once(self):
        # PQ-063: Riverstone delivers by zones around its point; the others
        # keep one price for the whole city.
        _seed()
        cafe = _settings(CAFE)
        self.assertTrue(cafe.delivery_zones_enabled)
        self.assertIsNotNone(cafe.delivery_origin_latitude)
        self.assertEqual(list(cafe.delivery_zones.values_list("radius_km", "fee", "min_order")),
                         [(Decimal(2), Decimal(40), Decimal(0)),
                          (Decimal(5), Decimal(90), Decimal(300)),
                          (Decimal(8), Decimal(140), Decimal(500))])
        self.assertFalse(_settings(PODIL).delivery_zones_enabled)
        _seed(keep_existing=True)
        _seed()
        self.assertEqual(cafe.delivery_zones.count(), 3)

        # The tester switched zones off and removed them: a restart keeps it so.
        cafe.delivery_zones.all().delete()
        PartnerBotSettings.objects.filter(pk=cafe.pk).update(delivery_zones_enabled=False)
        _seed(keep_existing=True)
        self.assertFalse(_settings(CAFE).delivery_zones_enabled)
        self.assertFalse(cafe.delivery_zones.exists())

        # A database seeded before the zones: no point, no zones — they come.
        PartnerBotSettings.objects.filter(pk=cafe.pk).update(
            delivery_origin_latitude=None, delivery_origin_longitude=None)
        _seed(keep_existing=True)
        self.assertTrue(_settings(CAFE).delivery_zones_enabled)
        self.assertEqual(cafe.delivery_zones.count(), 3)

    def test_the_shop_brand_once(self):
        # PQ-068: the shop shows its colour and logo; the others — Telegram's.
        _seed()
        shop = _settings(SHOP)
        self.assertEqual(shop.brand_color, "#2E7D32")
        self.assertTrue(shop.brand_logo.name.endswith(".webp"))
        self.assertFalse(PartnerBotSettings.objects.exclude(pk=shop.pk)
                         .exclude(brand_color="").exists())

        # The tester cleared the colour: the logo stays, so it is not painted again.
        PartnerBotSettings.objects.filter(pk=shop.pk).update(brand_color="")
        _seed(keep_existing=True)
        self.assertEqual(_settings(SHOP).brand_color, "")

        PartnerBotSettings.objects.filter(pk=shop.pk).update(brand_color="#123456",
                                                             brand_logo="")
        _seed(keep_existing=True)
        self.assertEqual(_settings(SHOP).brand_color, "#123456")  # their own colour

        PartnerBotSettings.objects.filter(pk=shop.pk).update(brand_color="")
        _seed(keep_existing=True)
        shop = _settings(SHOP)
        self.assertEqual(shop.brand_color, "#2E7D32")
        self.assertTrue(shop.brand_logo)

    def test_translations_for_the_guest_languages_on(self):
        _seed()
        cafe = MenuCategory.objects.get(partner__slug=CAFE, name="Сніданки")
        self.assertEqual(cafe.translations, {"en": {"name": "Breakfast",
                                                    "description": "Daily from 08:00 to 12:00."}})
        hookah = MenuItem.objects.get(partner__slug=PODIL, name="Класичний кальян")
        self.assertEqual(set(hookah.translations), {"ru", "en"})  # uk is the original
        self.assertEqual(hookah.translations["en"]["name"], "Classic hookah")
        oat = Modifier.objects.filter(partner__slug=PODIL, name="Вівсяне").first()
        self.assertEqual(oat.translations["ru"]["name"], "Овсяное")
        self.assertFalse(
            MenuItem.objects.filter(partner__slug=SHOP).exclude(translations={}).exists()
        )

    def test_the_night_owl_network(self):
        _seed()
        network = Network.objects.get()
        self.assertEqual(
            set(network.points.values_list("slug", flat=True)), {PODIL, OBOLON}
        )
        self.assertEqual(network.bonus_mode, Network.BonusMode.SHARED)
        self.assertEqual(network.bot.partner.slug, PODIL)
        # The network's owners and its manager work in the second point too.
        copies = EmployeeProfile.objects.filter(
            partner__slug=OBOLON, mirrored_from__isnull=False, is_active=True
        )
        self.assertEqual(
            sorted(copies.values_list("mirrored_from__user__username", flat=True)),
            ["smoke_manager_1", "smoke_owner_1", "smoke_owner_2"],
        )
        self.assertTrue(
            TrafficSource.objects.get(partner__slug=PODIL, code="nightowl").whole_network
        )
        # Its own menu; the kitchen part has no screen there.
        self.assertTrue(MenuItem.objects.filter(partner__slug=OBOLON, public_id="OBLHK001"))
        self.assertEqual(
            list(KitchenScreen.objects.filter(partner__slug=OBOLON).values_list("shows",
                                                                               flat=True)),
            ["bar"],
        )

    def test_the_catalogue_shows_every_step(self):
        _seed()
        # Subcategories and a schedule past midnight.
        mixes = MenuCategory.objects.get(partner__slug=PODIL, name="Фірмові мікси")
        self.assertEqual(mixes.parent.name, "Кальяни")
        alcohol = MenuCategory.objects.get(partner__slug=PODIL, name="Алкоголь")
        self.assertGreater(alcohol.available_from, alcohol.available_until)
        # Variants and add-ons, through a category and its parent.
        zz = MenuItem.objects.select_related("category__parent").get(public_id="PLTEZ001")
        choices = choices_for(zz)
        self.assertEqual(len(choices.variants), 3)
        self.assertEqual(
            [entry.group.name for entry in choices.groups], ["Кашпо", "Пересадка", "Подарунок"]
        )
        steak = MenuItem.objects.select_related("category").get(public_id="CAFMN004")
        self.assertTrue(needs_choice(steak))  # doneness is required
        # The shop's showcase: SKU and barcode everywhere, large plants not by post.
        shop_items = MenuItem.objects.filter(partner__slug=SHOP)
        self.assertFalse(shop_items.filter(sku="").exists() or shop_items.filter(barcode=""))
        self.assertFalse(MenuItem.objects.get(public_id="PLTBG001").available_for_shipping)
        self.assertTrue(MenuItem.objects.get(public_id="PLTEZ001").available_for_shipping)
        for item in MenuItem.objects.all():
            item.full_clean()

    def test_the_shop_says_catalogue_in_its_own_words(self):
        # The owner's own texts (PQ-040) instead of «menu» in the bot.
        from apps.partners.models import BotText
        from bot.services.content import BotContent
        from bot.services.language import language_context
        from core.i18n import texts

        _seed()
        shop = Partner.objects.get(slug=SHOP)
        own = BotText.objects.filter(partner=shop)
        self.assertTrue(own.exists())
        for text in own:
            text.full_clean()
        language, overrides = language_context(shop, None, "uk")
        with texts(language, overrides):
            self.assertEqual(BotContent.for_partner(shop).button_menu_label, "🪴 Каталог")
        self.assertFalse(BotText.objects.exclude(partner=shop).exists())

    def test_rerun_is_idempotent(self):
        _seed()
        counts = (
            MenuItemVariant.objects.count(), ModifierGroup.objects.count(),
            KitchenScreen.objects.count(), EmployeeProfile.objects.count(),
        )
        _seed()
        cafe = Partner.objects.get(slug=CAFE)
        self.assertEqual(Table.objects.filter(partner=cafe).count(), 12)
        self.assertEqual(EmployeeProfile.objects.filter(partner=cafe).count(), 8)
        self.assertEqual(BotInstance.objects.filter(partner=cafe).count(), 1)
        self.assertEqual(Network.objects.count(), 1)
        self.assertEqual(
            (
                MenuItemVariant.objects.count(), ModifierGroup.objects.count(),
                KitchenScreen.objects.count(), EmployeeProfile.objects.count(),
            ),
            counts,
        )

    def test_kitchen_screen_links_are_shown_once_and_work(self):
        output = _seed()
        tokens = re.findall(r"/app/screen/#(\S+)", output)
        self.assertEqual(len(tokens), KitchenScreen.objects.count())
        self.assertTrue(all(screen_by_token(token) for token in tokens))
        output = _seed()
        self.assertNotIn("/app/screen/#", output)
        self.assertIn("ссылка выдана раньше", output)

    def test_tokens_and_tester_make_everything_testable(self):
        output = _seed(
            cafe_bot_token=CAFE_TOKEN,
            cafe_bot_username="@my_cafe_test_bot",
            hookah_bot_token=HOOKAH_TOKEN,
            hookah_bot_username="my_hookah_test_bot",
            shop_bot_token=SHOP_TOKEN,
            shop_bot_username="my_shop_test_bot",
            telegram_id=str(TESTER_ID),
            telegram_username="@tester",
        )

        configs = load_active_bot_configs()
        self.assertEqual(
            sorted(config.username for config in configs),
            ["my_cafe_test_bot", "my_hookah_test_bot", "my_shop_test_bot"],
        )
        tester = TelegramAccount.objects.get(telegram_id=TESTER_ID)
        self.assertEqual(tester.username, "tester")
        for slug, owner in ((CAFE, "cafe_owner_1"), (PODIL, "smoke_owner_1"),
                            (SHOP, "plant_owner_1")):
            employee = EmployeeProfile.objects.get(partner__slug=slug, user__username=owner)
            self.assertEqual(employee.telegram_account, tester)
            self.assertTrue(employee.notify_on_order_created)
            guest = GuestProfile.objects.get(partner__slug=slug, telegram_account=tester)
            self.assertEqual(
                get_bonus_ledger_balance(partner_id=guest.partner_id, guest_id=guest.id),
                Decimal("500.00"),
            )
        # In the second point the tester works as the network's owner.
        copy = EmployeeProfile.objects.get(partner__slug=OBOLON, telegram_account=tester)
        self.assertEqual(copy.mirrored_from.user.username, "smoke_owner_1")
        self.assertTrue(copy.is_active)
        self.assertIn("https://t.me/my_cafe_test_bot?start=table_1_river_tbl_01", output)
        self.assertIn("https://t.me/my_cafe_test_bot?start=src_instagram", output)
        # The second point's tables open the network's bot.
        self.assertIn("https://t.me/my_hookah_test_bot?start=table_1_obolon_tbl_01", output)

        # Rerun: no second credit, binding kept.
        _seed(
            cafe_bot_token=CAFE_TOKEN,
            cafe_bot_username="my_cafe_test_bot",
            telegram_id=str(TESTER_ID),
        )
        self.assertEqual(BonusTransaction.objects.filter(guest__telegram_account=tester).count(), 3)
        self.assertEqual(
            EmployeeProfile.objects.get(partner__slug=CAFE, user__username="cafe_owner_1")
            .telegram_account,
            tester,
        )
        # A real token is not dropped when it is no longer passed.
        self.assertTrue(BotInstance.objects.get(username="my_hookah_test_bot").is_active)

    def test_bot_username_is_looked_up_when_not_given(self):
        with patch(
            "apps.partners.management.commands.seed_baseline_demo.fetch_bot_username",
            return_value="looked_up_bot",
        ) as lookup:
            _seed(cafe_bot_token=CAFE_TOKEN)
        lookup.assert_called_once_with(CAFE_TOKEN)
        self.assertTrue(BotInstance.objects.get(username="looked_up_bot").is_active)

    def test_keep_existing_preserves_admin_changes_but_applies_bots(self):
        _seed()
        item = MenuItem.objects.get(public_id="CAFBR001")
        item.price = Decimal("999.00")
        item.save()
        admin = User.objects.get(username="platform_admin")
        admin.set_password("changed-in-admin")
        admin.save()

        _seed(keep_existing=True, cafe_bot_token=CAFE_TOKEN, cafe_bot_username="kept_cafe_bot")

        item.refresh_from_db()
        self.assertEqual(item.price, Decimal("999.00"))
        admin.refresh_from_db()
        self.assertTrue(admin.check_password("changed-in-admin"))
        self.assertTrue(BotInstance.objects.get(username="kept_cafe_bot").is_active)

    def test_keep_existing_on_empty_database_seeds_everything(self):
        _seed(keep_existing=True)
        self.assertEqual(Partner.objects.count(), 4)
        self.assertTrue(MenuItem.objects.filter(public_id="CAFBR001").exists())
        self.assertEqual(Network.objects.get().points.count(), 2)

    def test_keep_existing_adds_a_missing_venue_and_its_network(self):
        # A database seeded before the shop and the second point existed:
        # Docker's start adds them and makes the network.
        _seed()
        Partner.objects.filter(slug__in=[OBOLON, SHOP]).delete()
        Partner.objects.filter(slug=PODIL).update(network=None)
        Network.objects.all().delete()

        output = _seed(keep_existing=True)

        self.assertIn(f"({OBOLON}, создано)", output)
        self.assertIn(f"({SHOP}, создано)", output)
        self.assertIn(f"({PODIL}, уже было)", output)
        network = Network.objects.get()
        self.assertEqual(set(network.points.values_list("slug", flat=True)), {PODIL, OBOLON})
        self.assertEqual(network.bot.partner.slug, PODIL)

    def test_same_token_for_two_venues_is_refused_before_any_change(self):
        with self.assertRaisesMessage(CommandError, "Один и тот же токен"):
            _seed(
                cafe_bot_token=CAFE_TOKEN,
                cafe_bot_username="a_cafe_bot",
                shop_bot_token=CAFE_TOKEN,
                shop_bot_username="a_shop_bot",
            )
        self.assertFalse(Partner.objects.exists())

    def test_invalid_telegram_id_is_refused(self):
        with self.assertRaisesMessage(CommandError, "DEMO_TELEGRAM_ID"):
            _seed(telegram_id="@tester")

    def test_tester_already_bound_to_another_employee_keeps_that_binding(self):
        _seed()
        tester = TelegramAccount.objects.create(telegram_id=TESTER_ID)
        waiter = EmployeeProfile.objects.get(user__username="cafe_waiter_1")
        waiter.telegram_account = tester
        waiter.save()

        output = _seed(keep_existing=True, telegram_id=str(TESTER_ID))

        waiter.refresh_from_db()
        self.assertEqual(waiter.telegram_account, tester)
        self.assertNotEqual(
            EmployeeProfile.objects.get(user__username="cafe_owner_1").telegram_account, tester
        )
        self.assertIn("cafe_waiter_1", output)

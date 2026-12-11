"""The menu from a file and back (PQ-065, owner 2026-12-11): Excel and CSV by
Botera's template; an item already in the menu is changed (by its article,
without one — by its category and name), a new one is added, what is not in
the file is not touched; a preview first, «Загрузить» writes once and
nothing while a row is wrong; Poster's items are never touched and with
«Только меню Poster» there is no import."""

import io
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from unittest import mock, skipUnless

from django.db import close_old_connections, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from openpyxl import load_workbook

from apps.integrations.poster.models import PosterConnection, PosterRef
from apps.menu import menu_files
from apps.menu.menu_files import CSV, XLSX, MenuFileError, as_text, read_rows, write_rows
from apps.menu.menu_import import (
    MenuImportError,
    apply_import,
    build_plan,
    export_menu,
    preview,
    upload,
)
from apps.menu.models import MenuCategory, MenuImport, MenuItem, MenuItemVariant
from apps.partners.models import PartnerBotSettings
from apps.users.constants import AdminAccessPreset
from core.i18n import gettext_in
from tests.apps.menu.test_options import options_module
from tests.apps.users.test_admin_navigation import admin_user
from tests.webapp.test_guest_api import make_venue

HEADER = ["Категория", "Подкатегория", "Название", "Вариант", "Цена", "Описание", "Артикул",
          "Фото (ссылка)", "За столом", "Самовывоз", "Доставка", "Отправка почтой",
          "Название (en)", "Описание (en)"]


def row(**cells):
    keys = ["category", "sub", "name", "variant", "price", "description", "sku", "photo",
            "table", "pickup", "delivery", "shipping", "name_en", "description_en"]
    return [cells.get(key, "") for key in keys]


def xlsx(rows, header=None):
    return write_rows(XLSX, header or HEADER, rows)


def csv_file(rows, header=None):
    return write_rows(CSV, header or HEADER, rows)


class ImportFixture(TestCase):
    def setUp(self):
        self.partner = make_venue("Menu")
        self.owner = admin_user(self.partner, "menu_owner", AdminAccessPreset.OWNER, owner=True)
        self.coffee = MenuCategory.objects.get(partner=self.partner, name="Кава")
        self.latte = MenuItem.objects.get(partner=self.partner, name="Лате")
        self.hookah = MenuItem.objects.get(partner=self.partner, name="Кальян")

    def load(self, rows, *, name="menu.xlsx", header=None, user=None):
        content = xlsx(rows, header) if name.endswith(".xlsx") else csv_file(rows, header)
        made = upload(partner_id=self.partner.id, user=user or self.owner, file_name=name,
                      content=content)
        return made

    def plan(self, rows, header=None):
        return build_plan(self.partner.id, [header or HEADER, *rows])

    def apply(self, rows, **kwargs):
        made = self.load(rows, **kwargs)
        return apply_import(import_id=made.id, user=kwargs.get("user") or self.owner)

    def item(self, name):
        return MenuItem.objects.get(partner=self.partner, name=name)


class FileTests(TestCase):
    def test_xlsx_round_trip_keeps_text_and_numbers(self):
        content = write_rows(XLSX, ["Название", "Цена"], [["=1+1", Decimal("80.50")],
                                                           ["Лате", Decimal("80")]])
        sheet = load_workbook(io.BytesIO(content)).worksheets[0]
        self.assertEqual(sheet["A2"].data_type, "s")  # not run as a formula
        rows = read_rows("m.xlsx", content)
        self.assertEqual([as_text(cell) for cell in rows[1]], ["=1+1", "80.5"])
        self.assertEqual(as_text(rows[2][1]), "80")

    def test_csv_round_trip_semicolon_and_formula_quote(self):
        content = write_rows(CSV, ["Название", "Цена"], [["=1+1", Decimal("80.50")]])
        self.assertTrue(content.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"'=1+1;80.50", content)  # Excel shows it, does not run it
        rows = read_rows("m.csv", content)
        self.assertEqual([as_text(cell) for cell in rows[1]], ["=1+1", "80.50"])

    def test_csv_of_windows_excel_with_commas(self):
        content = "Название,Цена\r\nЧай,\"45,5\"\r\n".encode("cp1251")
        rows = read_rows("m.csv", content)
        self.assertEqual(rows[1], ["Чай", "45,5"])

    def test_limits_and_broken_files(self):
        with self.assertRaises(MenuFileError):
            read_rows("menu.pdf", b"x")
        with self.assertRaises(MenuFileError):
            read_rows("menu.xlsx", b"not a zip")
        small = ("Название\nЧай\n" * 10).encode()
        self.assertEqual(len(read_rows("menu.csv", small)), 20)
        with mock.patch.object(menu_files, "MAX_BYTES", 100), \
                self.assertRaises(MenuFileError):
            read_rows("menu.csv", small)
        content = write_rows(XLSX, ["Название"], [["Чай"]])
        with mock.patch.object(menu_files, "MAX_UNPACKED", 100), \
                self.assertRaises(MenuFileError):
            read_rows("menu.xlsx", content)
        many = write_rows(CSV, ["Название"], [["Чай"]] * 12)
        with mock.patch.object(menu_files, "MAX_ROWS", 10), self.assertRaises(MenuFileError):
            read_rows("menu.csv", many)


class PlanTests(ImportFixture):
    def test_new_categories_and_items_only_after_the_press(self):
        rows = [
            row(category="Кава", name="Капучино", price="75", description="Молоко",
                sku="CAP-1", photo="https://example.com/cap.jpg", table="да", pickup="нет",
                name_en="Cappuccino"),
            row(category="Десерти", sub="Торти", name="Наполеон", price="95,50"),
        ]
        made = self.load(rows)
        plan = preview(made)
        self.assertEqual(plan.errors, [])
        self.assertEqual(plan.summary(), {"categories": 2, "added": 2, "changed": 0,
                                          "unchanged": 0, "variants": 0, "skipped": 0})
        self.assertFalse(MenuItem.objects.filter(name="Капучино").exists())
        apply_import(import_id=made.id, user=self.owner)
        cappuccino = self.item("Капучино")
        self.assertEqual((cappuccino.category, cappuccino.price, cappuccino.sku),
                         (self.coffee, Decimal("75.00"), "CAP-1"))
        self.assertEqual(cappuccino.image_url, "https://example.com/cap.jpg")
        self.assertEqual((cappuccino.available_at_table, cappuccino.available_for_pickup,
                          cappuccino.available_for_delivery), (True, False, True))
        self.assertEqual(cappuccino.translations, {"en": {"name": "Cappuccino"}})
        cake = self.item("Наполеон")
        self.assertEqual(cake.category.full_name, "Десерти › Торти")
        self.assertEqual(cake.price, Decimal("95.50"))
        self.assertGreater(cappuccino.sort_order, self.latte.sort_order)

    def test_changes_by_name_in_category_and_by_article(self):
        self.hookah.sku = "HOOK"
        self.hookah.save()
        plan = self.plan([
            row(category="Кава", name="Лате", price="85", description="Подвійне молоко"),
            row(category="Кальяни", name="Кальян класичний", sku="HOOK", price="400"),
        ])
        self.assertEqual(plan.errors, [])
        self.assertEqual(plan.summary()["changed"], 2)
        self.assertEqual(plan.summary()["added"], 0)
        latte, hookah = plan.items
        self.assertIn("Цена: 80.00 → 85.00", latte.changes)
        self.assertIn("Описание", latte.changes)
        self.assertIn("Категория: Кава → Кальяни", hookah.changes)
        self.assertIn("Название", hookah.changes)
        self.assertNotIn("Цена", " ".join(hookah.changes))

    def test_written_changes_and_untouched_rest(self):
        report = self.apply([row(category="Кава", name="лате", price="85")])
        self.assertEqual(report["changed"], 1)
        latte = self.item("лате")
        self.assertEqual(latte.price, Decimal("85.00"))
        self.assertEqual(latte.image_url, "https://example.com/latte.jpg")  # empty cell
        self.assertEqual(self.item("Кальян").price, Decimal("400.00"))  # not in the file

    def test_the_same_menu_changes_nothing(self):
        plan = self.plan([row(category="Кава", name="Лате", price="80.00",
                              photo="https://example.com/latte.jpg", table="так")])
        self.assertEqual(plan.summary()["unchanged"], 1)
        self.assertEqual(plan.changed, [])

    def test_errors_write_nothing(self):
        rows = [
            row(category="Кава", name="Раф"),  # no price
            row(category="Кава", name="Флет", price="0"),
            row(category="Кава", name="Мокко", price="70", photo="ftp://x"),
            row(category="Кава", name="Глясе", price="70", table="может"),
            row(category="Кава", name="Мокко", price="70"),  # again
            row(sub="Торти", name="Торт", price="10"),
            row(category="", name="Чай", price="10"),
            row(category="Кава", name="Еспресо", price="10.555"),
        ]
        made = self.load(rows)
        errors = {problem.row for problem in preview(made).errors}
        self.assertEqual(errors, {2, 3, 4, 5, 6, 7, 8, 9})
        with self.assertRaises(MenuImportError) as raised:
            apply_import(import_id=made.id, user=self.owner)
        self.assertEqual(len(raised.exception.problems), 8)
        self.assertEqual(MenuItem.objects.filter(partner=self.partner).count(), 2)
        self.assertEqual(MenuImport.objects.get(pk=made.pk).status, MenuImport.Status.PREVIEW)

    def test_a_thousands_comma_is_not_a_price(self):
        # Review 2026-12-11: «1,200» read as 1.20 грн; more than two digits
        # after the comma or point is never kopiyky.
        from apps.menu.menu_import import _price

        for text in ("1,200", "1.500", "2,000.00", "12,000"):
            with self.subTest(text=text):
                self.assertIsNone(_price(text))
        for text, value in (("1200", "1200.00"), ("1 200,50", "1200.50"), ("95,5", "95.50"),
                            ("80.00", "80.00"), ("75 грн", "75.00")):
            with self.subTest(text=text):
                self.assertEqual(_price(text), Decimal(value))

    def test_two_levels_only(self):
        drinks = MenuCategory.objects.create(partner=self.partner, name="Напої")
        MenuCategory.objects.create(partner=self.partner, name="Соки", parent=drinks)
        plan = self.plan([
            row(category="Соки", name="Апельсиновий", price="50"),  # a subcategory on top
            row(category="Кава", sub="Соки", name="Яблучний", price="50"),  # in another
            row(category="Кава", sub="Напої", name="Морс", price="50"),  # a top one inside
            row(category="Напої", sub="Соки", name="Томатний", price="50"),  # right
        ])
        self.assertEqual([problem.row for problem in plan.errors], [2, 3, 4])

    def test_the_same_name_twice_in_a_category_needs_the_article(self):
        MenuItem.objects.create(partner=self.partner, category=self.coffee, name="Лате",
                                price="90")
        plan = self.plan([row(category="Кава", name="Лате", price="85")])
        self.assertEqual([problem.row for problem in plan.errors], [2])
        self.latte.sku = "L1"
        self.latte.save()
        plan = self.plan([row(category="Кава", name="Лате", sku="L1", price="85")])
        self.assertEqual(plan.errors, [])
        self.assertEqual(plan.items[0].item, self.latte)

    def test_headers_in_ukrainian_and_strange_columns(self):
        header = [gettext_in("uk", text) for text in ("Категория", "Название", "Цена")]
        header.append("Калорії")
        plan = build_plan(self.partner.id, [header, ["Кава", "Лунго", "60", "5"]])
        self.assertEqual(plan.errors, [])
        self.assertEqual(plan.summary()["added"], 1)
        self.assertTrue(any("Калорії" in problem.text for problem in plan.warnings))
        self.assertNotEqual(header[0], "Категория")

    def test_without_the_name_column(self):
        plan = build_plan(self.partner.id, [["Категория", "Цена"], ["Кава", "10"]])
        self.assertEqual(len(plan.errors), 1)

    def test_ways_to_order_off_are_skipped(self):
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            module_delivery_enabled=False)
        plan = self.plan([row(category="Кава", name="Лате", price="80", delivery="нет")])
        self.assertTrue(any("Доставка" in problem.text for problem in plan.warnings))
        self.assertEqual(plan.changed, [])


class VariantTests(ImportFixture):
    def setUp(self):
        super().setUp()
        options_module(self.partner)
        self.small = MenuItemVariant.objects.create(partner=self.partner, item=self.latte,
                                                    name="250 мл", price="80")

    def test_variants_added_and_changed(self):
        report = self.apply([
            row(category="Кава", name="Лате"),
            row(variant="250 мл", price="82"),
            row(variant="400 мл", price="95", name_en="400 ml"),
            row(category="Кава", name="Американо"),
            row(variant="250 мл", price="55"),
            row(variant="350 мл", price="65"),
        ])
        self.assertEqual(report["variants"], 3)
        self.small.refresh_from_db()
        self.assertEqual(self.small.price, Decimal("82.00"))
        big = MenuItemVariant.objects.get(item=self.latte, name="400 мл")
        self.assertEqual((big.price, big.translations),
                         (Decimal("95.00"), {"en": {"name": "400 ml"}}))
        americano = self.item("Американо")
        self.assertEqual(americano.price, Decimal("55.00"))  # the cheapest variant
        self.assertEqual(americano.variants.count(), 2)

    def test_variant_errors(self):
        plan = self.plan([
            row(variant="250 мл", price="10"),  # no item above
            row(category="Кава", name="Лате"),
            row(variant="500 мл"),  # a new one without a price
            row(variant="250 мл", price="80"),
            row(variant="250 мл", price="80"),  # twice
            row(category="", name="Без категорії", price="5"),
            row(variant="1 л", price="5"),  # under a wrong row: not read
        ])
        self.assertEqual([problem.row for problem in plan.errors], [2, 4, 6, 7])

    def test_without_the_module_variants_are_skipped(self):
        options_module(self.partner, on=False)
        plan = self.plan([row(category="Кава", name="Лате"), row(variant="1 л", price="99")])
        self.assertTrue(any("Варианты" in problem.text for problem in plan.warnings))
        self.assertEqual(plan.items[0].variants, [])


class TranslationTests(ImportFixture):
    def test_only_guest_languages_but_the_main_one(self):
        self.latte.translations = {"en": {"description": "Milk"}}
        self.latte.save()
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            default_language="uk", language_ru=False)
        header = [*HEADER, "Название (ru)", "Название (uk)"]
        self.apply([[*row(category="Кава", name="Лате", name_en="Latte"), "Латте", "Лате"]],
                   header=header)
        self.latte.refresh_from_db()
        self.assertEqual(self.latte.translations, {"en": {"description": "Milk",
                                                          "name": "Latte"}})
        plan = self.plan([[*row(category="Кава", name="Лате"), "Латте", "Лате"]], header)
        texts = " ".join(problem.text for problem in plan.warnings)
        self.assertIn("«ru»", texts)
        self.assertIn("«uk»", texts)


class PosterTests(ImportFixture):
    def setUp(self):
        super().setUp()
        self.connection = PosterConnection.objects.create(
            partner=self.partner, account_number="acc", spot_id="1",
            status=PosterConnection.Status.ACTIVE,
            menu_mode=PosterConnection.MenuMode.WITH_OWN,
        )
        PosterRef.objects.create(partner=self.partner, kind=PosterRef.Kind.PRODUCT,
                                 poster_id="7", object_id=self.latte.pk)

    def test_poster_items_are_not_touched(self):
        report = self.apply([row(category="Кава", name="Лате", price="99"),
                             row(category="Кава", name="Кальян", price="450")])
        self.assertEqual((report["skipped"], report["changed"]), (1, 1))
        self.assertEqual(self.item("Лате").price, Decimal("80.00"))
        self.assertEqual(self.item("Кальян").price, Decimal("450.00"))

    def test_poster_items_are_not_in_the_file(self):
        rows = read_rows("m.csv", export_menu(self.partner.id, CSV))
        names = [as_text(line[2]) for line in rows[1:]]
        self.assertEqual(names, ["Кальян"])

    def test_only_poster_menu_has_no_import(self):
        self.connection.menu_mode = PosterConnection.MenuMode.POSTER
        self.connection.save()
        with self.assertRaises(MenuImportError):
            self.load([row(category="Кава", name="Чай", price="10")])


class RightsTests(ImportFixture):
    def test_who_may(self):
        cashier = admin_user(self.partner, "menu_cashier", AdminAccessPreset.CASHIER)
        other = make_venue("Other")
        stranger = admin_user(other, "menu_stranger", AdminAccessPreset.OWNER, owner=True)
        for user in (cashier, stranger):
            with self.subTest(user=user.username), self.assertRaises(MenuImportError):
                self.load([row(category="Кава", name="Чай", price="10")], user=user)
        made = self.load([row(category="Кава", name="Чай", price="10")])
        with self.assertRaises(MenuImportError):
            apply_import(import_id=made.id, user=stranger)
        self.assertFalse(MenuItem.objects.filter(name="Чай").exists())

    def test_old_previews_are_not_kept(self):
        old = self.load([row(category="Кава", name="Чай", price="10")])
        recent = self.load([row(category="Кава", name="Чай", price="10")])
        MenuImport.objects.filter(pk=old.pk).update(
            created_at=old.created_at - timedelta(days=2))
        self.load([row(category="Кава", name="Чай", price="10")])
        self.assertFalse(MenuImport.objects.filter(pk=old.pk).exists())
        self.assertTrue(MenuImport.objects.filter(pk=recent.pk).exists())

    def test_the_second_press_writes_nothing_more(self):
        made = self.load([row(category="Кава", name="Чай", price="10")])
        first = apply_import(import_id=made.id, user=self.owner)
        second = apply_import(import_id=made.id, user=self.owner)
        self.assertEqual(first, second)
        self.assertEqual(MenuItem.objects.filter(name="Чай").count(), 1)
        made.refresh_from_db()
        self.assertEqual((made.status, bytes(made.content)), (MenuImport.Status.APPLIED, b""))


class ExportTests(ImportFixture):
    def test_the_file_of_the_menu_loads_back_unchanged(self):
        options_module(self.partner)
        MenuItemVariant.objects.create(partner=self.partner, item=self.latte, name="250 мл",
                                       price="80", translations={"en": {"name": "250 ml"}})
        self.latte.translations = {"en": {"name": "Latte"}}
        self.latte.sku = "=L1"
        self.latte.save()
        drinks = MenuCategory.objects.create(partner=self.partner, name="Напої", sort_order=5)
        MenuItem.objects.create(partner=self.partner, name="Сік", price="40",
                                category=MenuCategory.objects.create(
                                    partner=self.partner, name="Соки", parent=drinks))
        for kind in (XLSX, CSV):
            with self.subTest(kind=kind):
                rows = read_rows(f"m.{kind}", export_menu(self.partner.id, kind))
                header = [as_text(cell) for cell in rows[0]]
                self.assertIn("Название (en)", header)
                self.assertIn("Вариант", header)
                plan = build_plan(self.partner.id, rows)
                self.assertEqual(plan.errors, [])
                self.assertEqual(plan.summary(), {"categories": 0, "added": 0, "changed": 0,
                                                  "unchanged": 3, "variants": 0, "skipped": 0})
                self.assertEqual([as_text(line[2]) for line in rows[1:]],
                                 ["Кальян", "Лате", "", "Сік"])


class AdminTests(ImportFixture):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.page = reverse("admin:menu_menuitem_import")

    def test_upload_preview_and_load(self):
        changelist = self.client.get(reverse("admin:menu_menuitem_changelist"))
        self.assertContains(changelist, self.page)
        self.assertContains(self.client.get(self.page), "multipart/form-data")
        content = xlsx([row(category="Кава", name="Чай", price="10")])
        response = self.client.post(self.page, {
            "file": _upload("menu.xlsx", content),
        })
        made = MenuImport.objects.get(partner=self.partner)
        preview_url = reverse("admin:menu_menuitem_import_preview", args=[made.pk])
        self.assertRedirects(response, preview_url)
        page = self.client.get(preview_url)
        self.assertContains(page, "Чай")
        self.assertContains(page, "Загрузить")
        response = self.client.post(preview_url, follow=True)
        self.assertTrue(MenuItem.objects.filter(name="Чай").exists())
        self.assertContains(response, "Чай")

    def test_errors_are_shown_and_nothing_loads(self):
        made = self.load([row(category="Кава", name="Чай")])
        preview_url = reverse("admin:menu_menuitem_import_preview", args=[made.pk])
        self.assertContains(self.client.get(preview_url), "нет цены")
        self.client.post(preview_url)
        self.assertFalse(MenuItem.objects.filter(name="Чай").exists())

    def test_the_file_of_the_menu(self):
        response = self.client.get(reverse("admin:menu_menuitem_export", args=["xlsx"]))
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        rows = read_rows("m.xlsx", b"".join(response))
        self.assertEqual(as_text(rows[1][2]), "Кальян")

    def test_cashier_and_another_venue(self):
        made = self.load([row(category="Кава", name="Чай", price="10")])
        cashier = admin_user(self.partner, "menu_cashier2", AdminAccessPreset.CASHIER)
        self.client.force_login(cashier)
        self.assertEqual(self.client.get(self.page).status_code, 403)
        other = make_venue("Another")
        self.client.force_login(admin_user(other, "other_owner", AdminAccessPreset.OWNER,
                                           owner=True))
        preview_url = reverse("admin:menu_menuitem_import_preview", args=[made.pk])
        self.assertEqual(self.client.get(preview_url).status_code, 404)
        self.assertEqual(self.client.post(preview_url).status_code, 404)
        self.assertFalse(MenuItem.objects.filter(name="Чай").exists())


def _upload(name, content):
    from django.core.files.uploadedfile import SimpleUploadedFile

    return SimpleUploadedFile(name, content)


@skipUnless(connection.vendor == "postgresql", "нужны построчные блокировки")
class ImportLockTests(TransactionTestCase):
    """Two files of one venue at once, both with the same new category: the
    second waits for the first and finds the category (one import of a venue
    at a time, the venue's row locked)."""

    def setUp(self):
        self.partner = make_venue("Locks")
        self.owner = admin_user(self.partner, "lock_owner", AdminAccessPreset.OWNER, owner=True)

    def made(self, name):
        return upload(partner_id=self.partner.id, user=self.owner, file_name="m.xlsx",
                      content=xlsx([row(category="Нова", name=name, price="10")]))

    def test_the_second_waits(self):
        first, second = self.made("Перша"), self.made("Друга")
        result = {}
        started = threading.Event()

        def apply_second():
            close_old_connections()
            started.set()
            try:
                result["report"] = apply_import(import_id=second.id, user=self.owner)
            except MenuImportError as exc:
                result["error"] = exc.message
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                apply_import(import_id=first.id, user=self.owner)
                future = executor.submit(apply_second)
                started.wait(5)
                time.sleep(0.5)
            future.result(timeout=20)
        self.assertNotIn("error", result)
        self.assertEqual(MenuCategory.objects.filter(partner=self.partner, name="Нова").count(), 1)
        self.assertEqual(MenuItem.objects.filter(category__name="Нова").count(), 2)


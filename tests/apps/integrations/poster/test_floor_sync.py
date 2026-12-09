"""Halls and tables from Poster (table through Poster, step v3.1; owner
2026-12-09): what comes over, Botera's numbers and QR codes, removal and
return, the size of a hall, Admin read only, the plan of a Poster hall and
two syncs at once. Poster is replaced by a mock of ``floor_sync.fetch_floor``;
the payloads copy the trial account of the table check (docs/architecture/POSTER.md,
«Итоги проверки стола»)."""

import threading
from unittest import mock, skipUnless

from django.db import connection as db_connection
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from apps.integrations.poster import floor_sync, menu_sync
from apps.integrations.poster.client import PosterError
from apps.integrations.poster.floor_sync import sync_floor
from apps.integrations.poster.menu_sync import sync_menu
from apps.integrations.poster.models import PosterConnection, PosterRef
from apps.integrations.poster.selectors import poster_fields
from apps.partners.models import Partner, PartnerBotSettings
from apps.tables.models import Hall, Table
from apps.users.constants import AdminAccessPreset
from tests.apps.integrations.poster.test_menu_sync import connect, ref
from tests.apps.users.test_admin_navigation import admin_user
from tests.webapp.test_guest_api import make_venue

SPOT = 1
Kind = PosterRef.Kind


def hall(hid, name="Зал", order=0, *, spot=SPOT, delete="0"):
    return {"hall_id": str(hid), "hall_name": name, "hall_order": str(order),
            "spot_id": str(spot), "delete": delete, "last_modified_time": "2026-11-24 16:38:25"}


def table(tid, num, hall_id=2, x=0, y=0, w=4, h=4, *, title="", shape="square", spot=SPOT):
    """A table as ``spots.getTableHallTables`` gives it (numbers as the trial
    account answers: ids and cells as numbers, the number as a string)."""

    return {"table_id": tid, "table_num": num, "table_title": title, "spot_id": spot,
            "table_shape": shape, "hall_id": hall_id, "table_x": x, "table_y": y,
            "table_height": h, "table_width": w, "is_deleted": 0}


def trial_floor():
    """The trial account: one hall, eight numbered tables and a bar."""

    tables = [
        table(10, "1", x=3, y=3), table(11, "2", x=9, y=3),
        table(12, "3", x=1, y=10, w=15, h=5), table(13, "4", x=2, y=18, w=3, h=3),
        table(14, "5", x=10, y=18, w=3, h=3), table(15, "6", x=18, y=3, w=9, h=3),
        table(16, "7", x=18, y=9, w=10, h=3), table(17, "8", x=17, y=15, w=12, h=4),
        table(18, "Бар", x=30, y=2, w=6, h=19),
    ]
    return [hall(2)], tables


class FloorFixture(TestCase):
    def setUp(self):
        self.partner = make_venue("Kava")  # «Столы и QR-сессии» are on
        self.connection = connect(self.partner)
        self.floor = trial_floor()
        patcher = mock.patch.object(floor_sync, "fetch_floor", side_effect=lambda token, spot: (
            [dict(row) for row in self.floor[0]], [dict(row) for row in self.floor[1]]
        ))
        self.fetch = patcher.start()
        self.addCleanup(patcher.stop)

    def sync(self):
        return sync_floor(connection_id=self.connection.pk)

    def table(self, poster_id):
        return Table.objects.get(pk=ref(self.partner, Kind.TABLE, poster_id).object_id)

    def hall(self, poster_id=2):
        return Hall.objects.get(pk=ref(self.partner, Kind.HALL, poster_id).object_id)

    def replace_table(self, poster_id, new):
        rows = [row for row in self.floor[1] if str(row["table_id"]) != str(poster_id)]
        self.floor = (self.floor[0], [*rows, new] if new else rows)


class FirstSyncTests(FloorFixture):
    def test_the_hall_and_its_tables(self):
        report = self.sync()

        hall_ = self.hall()
        self.assertEqual((hall_.name, hall_.width, hall_.height), ("Зал", 36, 21))
        first = self.table(10)
        self.assertEqual(first.number, 1)
        self.assertEqual(first.name, "")
        self.assertEqual((first.hall, first.plan_x, first.plan_y, first.plan_w, first.plan_h),
                         (hall_, 3, 3, 4, 4))
        self.assertTrue(first.is_active)
        self.assertTrue(first.qr_token)
        self.assertEqual(self.table(12).plan_w, 15)  # Poster's size, beyond Botera's 8
        self.assertEqual(Table.objects.filter(partner=self.partner).count(), 9)
        self.assertEqual(report.created[Kind.TABLE], 9)
        self.assertEqual(report.created[Kind.HALL], 1)
        self.assertIn("новых — 9", report.summary())

    def test_a_bar_gets_the_next_free_number_and_its_name(self):
        self.sync()
        bar = self.table(18)
        self.assertEqual((bar.number, bar.name), (9, "Бар"))

    def test_a_round_table_a_title_and_escaped_quotes(self):
        self.floor = ([hall(2, "Зал у кав&#39;ярні")],
                      [table(10, "1", shape="circle", title="Біля вікна &#39;А&#39;")])
        self.sync()
        first = self.table(10)
        self.assertEqual(first.shape, Table.Shape.ROUND)
        self.assertEqual(first.name, "Біля вікна 'А'")
        self.assertEqual(self.hall().name, "Зал у кав'ярні")

    def test_another_spot_and_deleted_rows_are_not_brought(self):
        self.floor = ([hall(2), hall(3, "Друга точка", spot=2), hall(4, "Старий", delete="1")],
                      [table(10, "1"), table(20, "1", hall_id=3, spot=2),
                       {**table(21, "2"), "is_deleted": 1}])
        self.sync()
        self.assertEqual(Table.objects.filter(partner=self.partner).count(), 1)
        self.assertEqual(Hall.objects.filter(partner=self.partner).count(), 1)

    def test_a_big_hall_is_shrunk_by_a_whole_factor(self):
        self.floor = ([hall(2)], [table(10, "1", x=0, y=0, w=4, h=4),
                                  table(11, "2", x=100, y=50, w=10, h=6)])
        self.sync()
        hall_ = self.hall()
        self.assertEqual((hall_.width, hall_.height), (55, 28))  # by 2
        far = self.table(11)
        self.assertEqual((far.plan_x, far.plan_y, far.plan_w, far.plan_h), (50, 25, 5, 3))

    def test_a_table_without_a_hall_is_not_on_the_plan(self):
        self.floor = ([], [table(10, "1", hall_id=9)])
        self.sync()
        first = self.table(10)
        self.assertIsNone(first.hall)
        self.assertIsNone(first.plan_x)

    def test_nothing_without_tables_in_botera(self):
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            module_tables_enabled=False)
        self.assertIsNone(self.sync())
        self.fetch.assert_not_called()
        self.assertFalse(Table.objects.filter(partner=self.partner).exists())

    def test_nothing_while_poster_is_not_working(self):
        PosterConnection.objects.filter(pk=self.connection.pk).update(
            status=PosterConnection.Status.DISCONNECTED)
        self.assertIsNone(self.sync())
        self.fetch.assert_not_called()

    def test_poster_failing_is_a_warning(self):
        self.fetch.side_effect = PosterError("Poster не отвечает")
        report = self.sync()
        self.assertEqual(report.summary(), "")
        self.assertEqual(len(report.warnings), 1)
        self.assertIn("Poster не отвечает", report.warnings[0])
        self.assertFalse(Table.objects.filter(partner=self.partner).exists())


class BoteraTablesTests(FloorFixture):
    def test_botera_table_of_the_same_number_is_linked_with_its_qr(self):
        own = Table.objects.create(partner=self.partner, number=1, seats=6)
        token = own.qr_token
        self.sync()
        first = self.table(10)
        self.assertEqual(first.pk, own.pk)
        self.assertEqual((first.qr_token, first.seats), (token, 6))
        self.assertEqual(Table.objects.filter(partner=self.partner).count(), 9)

    def test_a_taken_number_gives_the_next_free_one(self):
        Table.objects.create(partner=self.partner, number=12)
        self.floor = ([hall(2)], [table(10, "12"), table(11, "13")])
        self.sync()
        # «12» links Botera's table 12; Poster's 13 stays 13.
        self.assertEqual(self.table(10).number, 12)
        self.assertEqual(self.table(11).number, 13)

    def test_botera_number_stays_when_poster_renumbers(self):
        self.sync()
        token = self.table(10).qr_token
        self.replace_table(10, table(10, "21", x=3, y=3))
        report = self.sync()
        first = self.table(10)
        self.assertEqual((first.number, first.name, first.qr_token), (1, "21", token))
        self.assertEqual(report.updated[Kind.TABLE], 1)

    def test_botera_own_fields_are_kept(self):
        self.sync()
        Table.objects.filter(pk=self.table(10).pk).update(seats=8)
        self.sync()
        self.assertEqual(self.table(10).seats, 8)

    def test_a_second_sync_changes_nothing(self):
        self.sync()
        report = self.sync()
        self.assertEqual(report.summary(), "")
        self.assertEqual(Table.objects.filter(partner=self.partner).count(), 9)


class RemovedTests(FloorFixture):
    def test_a_removed_table_stops_working_and_comes_back(self):
        self.sync()
        self.replace_table(11, None)
        report = self.sync()
        second = self.table(11)
        self.assertFalse(second.is_active)
        self.assertIsNone(second.hall)
        self.assertIsNone(second.plan_x)
        self.assertTrue(ref(self.partner, Kind.TABLE, 11).removed_in_poster)
        self.assertEqual(report.removed[Kind.TABLE], 1)

        self.replace_table(11, table(11, "2", x=9, y=3))
        self.sync()
        second = self.table(11)
        self.assertTrue(second.is_active)
        self.assertEqual((second.hall, second.plan_x), (self.hall(), 9))
        self.assertFalse(ref(self.partner, Kind.TABLE, 11).removed_in_poster)

    def test_a_table_made_again_in_poster_takes_the_old_one(self):
        """Poster removed table 2 and made a new one numbered 2: Botera's
        table 2 (and its printed QR codes) goes on, one reference."""

        self.sync()
        old = self.table(11)
        self.replace_table(11, None)
        self.sync()
        self.replace_table(31, table(31, "2", x=9, y=3))
        self.sync()
        again = self.table(31)
        self.assertEqual((again.pk, again.number, again.qr_token), (old.pk, 2, old.qr_token))
        self.assertTrue(again.is_active)
        self.assertFalse(PosterRef.objects.filter(partner=self.partner, kind=Kind.TABLE,
                                                  poster_id="11").exists())

    def test_a_removed_hall_stays_and_its_tables_leave_the_plan(self):
        self.sync()
        hall_pk = self.hall().pk
        self.floor = ([hall(2, delete="1")], self.floor[1])
        report = self.sync()
        self.assertTrue(Hall.objects.filter(pk=hall_pk).exists())
        self.assertTrue(ref(self.partner, Kind.HALL, 2).removed_in_poster)
        self.assertIsNone(self.table(10).hall)
        self.assertTrue(self.table(10).is_active)
        self.assertEqual(report.removed[Kind.HALL], 1)


class WithTheMenuTests(FloorFixture):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(menu_sync, "fetch_menu", return_value=([], []))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_menu_sync_brings_the_floor(self):
        report = sync_menu(connection_id=self.connection.pk)
        self.assertIn("Столы из Poster: новых — 9", report.summary())
        self.assertEqual(Table.objects.filter(partner=self.partner).count(), 9)

    def test_the_menu_does_not_touch_the_floor(self):
        """The menu's sweep reads only its own references: tables stay."""

        sync_menu(connection_id=self.connection.pk)
        sync_menu(connection_id=self.connection.pk)
        self.assertTrue(self.table(10).is_active)
        self.assertFalse(PosterRef.objects.filter(partner=self.partner,
                                                  removed_in_poster=True).exists())

    def test_the_floor_failing_is_a_note_of_the_menu(self):
        self.fetch.side_effect = PosterError("Poster не отвечает")
        report = sync_menu(connection_id=self.connection.pk)
        self.assertTrue(any("Poster не отвечает" in note for note in report.notes()))


class AdminTests(FloorFixture):
    def setUp(self):
        super().setUp()
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            module_floor_plan_enabled=True)
        self.sync()
        self.user = admin_user(self.partner, "floor_owner", AdminAccessPreset.OWNER, owner=True)
        self.client.force_login(self.user)

    def test_poster_owns_the_plan_and_the_name(self):
        first = self.table(10)
        self.assertEqual(poster_fields(first),
                         ("name", "hall", "plan_x", "plan_y", "plan_w", "plan_h", "shape"))
        self.assertEqual(poster_fields(self.hall()), ("name", "sort_order", "width", "height"))
        own = Table.objects.create(partner=self.partner, number=50)
        self.assertEqual(poster_fields(own), ())

    def test_the_table_page_shows_poster_fields_read_only(self):
        first = self.table(10)
        response = self.client.get(reverse("admin:tables_table_change", args=[first.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("name", response.context["adminform"].form.fields)
        self.assertIn("seats", response.context["adminform"].form.fields)
        self.assertContains(response, "приходят из Poster")
        self.assertFalse(response.context["has_delete_permission"])

    def test_a_disconnected_venue_owns_its_tables_again(self):
        PosterConnection.objects.filter(pk=self.connection.pk).update(
            status=PosterConnection.Status.DISCONNECTED)
        self.assertEqual(poster_fields(Table.objects.get(pk=self.table(10).pk)), ())

    def test_the_plan_marks_poster_halls_and_tables(self):
        response = self.client.get(reverse("admin:tables_hall_state"))
        plan = response.json()
        self.assertTrue(plan["halls"][0]["poster"])
        self.assertTrue(all(entry["poster"] for entry in plan["halls"][0]["tables"]))

    def test_a_poster_hall_is_not_arranged_in_botera(self):
        hall_ = self.hall()
        first = self.table(10)
        response = self.client.post(
            reverse("admin:tables_hall_layout", args=[hall_.pk]),
            data={"placements": [{"table": first.pk.hex, "x": 0, "y": 0, "w": 4, "h": 4}]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("приходит из Poster", response.json()["error"])
        first.refresh_from_db()
        self.assertEqual((first.plan_x, first.plan_y), (3, 3))

    def test_a_poster_table_is_not_placed_in_a_botera_hall(self):
        own_hall = Hall.objects.create(partner=self.partner, name="Тераса")
        response = self.client.post(
            reverse("admin:tables_hall_layout", args=[own_hall.pk]),
            data={"placements": [{"table": self.table(10).pk.hex, "x": 0, "y": 0}]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Poster", response.json()["error"])

    def test_own_tables_are_arranged_in_own_halls(self):
        own_hall = Hall.objects.create(partner=self.partner, name="Тераса")
        own = Table.objects.create(partner=self.partner, number=50)
        response = self.client.post(
            reverse("admin:tables_hall_layout", args=[own_hall.pk]),
            data={"placements": [{"table": own.pk.hex, "x": 0, "y": 0}]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        own.refresh_from_db()
        self.assertEqual(own.hall, own_hall)


@skipUnless(db_connection.vendor == "postgresql", "нужны построчные блокировки")
class TwoSyncsAtOnceTests(TransactionTestCase):
    """Two syncs of one venue (the button and the night) do not both make the
    tables: the second waits for the venue's connection row and finds the
    first one's references."""

    def test_the_tables_are_made_once(self):
        partner = Partner.objects.create(name="Kava", slug="poster-floor-race",
                                         status=Partner.Status.ACTIVE)
        PartnerBotSettings.objects.create(partner=partner, module_tables_enabled=True)
        connection = connect(partner)
        barrier = threading.Barrier(2)
        load = floor_sync._load_refs

        def load_and_wait(partner_id):
            refs = load(partner_id)
            try:
                barrier.wait(timeout=1.5)
            except threading.BrokenBarrierError:
                pass
            return refs

        errors = []

        def run():
            try:
                sync_floor(connection_id=connection.pk)
            except Exception as exc:  # noqa: BLE001 — the test reports it
                errors.append(exc)
            finally:
                db_connection.close()

        fetch = mock.patch.object(floor_sync, "fetch_floor",
                                  side_effect=lambda token, spot: trial_floor())
        with fetch, mock.patch.object(floor_sync, "_load_refs", side_effect=load_and_wait):
            threads = [threading.Thread(target=run) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(Table.objects.filter(partner=partner).count(), 9)
        self.assertEqual(PosterRef.objects.filter(partner=partner, kind=Kind.TABLE).count(), 9)

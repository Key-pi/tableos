"""The manager's set got «Склад» (PQ-064): managers who are there already
keep the stock journal they saw in «Меню»."""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from apps.partners.models import Partner
from apps.users.models import User

BEFORE = [("users", "0009_admin_login_link")]
AFTER = [("users", "0010_warehouse_section")]


class WarehouseSectionMigrationTests(TransactionTestCase):
    def setUp(self):
        self.partner = Partner.objects.create(name="Migr", slug="migr-wh", status="active")
        self.manager = User.objects.create_user(username="m", password="x", partner=self.partner)
        self.cashier = User.objects.create_user(username="c", password="x", partner=self.partner)
        executor = MigrationExecutor(connection)
        executor.migrate(BEFORE)
        old = executor.loader.project_state(BEFORE).apps
        profile = old.get_model("users", "AdminAccessProfile")
        for user, preset in ((self.manager, "manager"), (self.cashier, "cashier")):
            profile.objects.create(user_id=user.id, partner_id=self.partner.id, preset=preset,
                                   can_access_admin=True)

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_managers_get_the_warehouse(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(AFTER)
        permission = executor.loader.project_state(AFTER).apps.get_model(
            "users", "AdminSectionPermission"
        )
        rows = permission.objects.filter(section="warehouse")
        self.assertEqual(
            list(rows.values_list("profile__user__username", "can_change", "can_delete")),
            [("m", True, True)],
        )

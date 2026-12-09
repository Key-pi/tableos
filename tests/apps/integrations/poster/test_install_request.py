"""Installing from Poster's catalog without a venue in Botera, step 8.3в
(owner 2026-12-09, PQ-062): the page takes a request — name, phone, the
venue's name and a comment; the platform sees «Заявки из Poster» in Admin
and, once it made the venue, links the installation to it (paid help)."""

import threading
import time
from unittest import mock, skipUnless

from django.db import connection as db_connection
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from apps.integrations.poster import services, webhooks
from apps.integrations.poster.models import (
    PosterConnection,
    PosterInstallation,
    PosterWebhookEvent,
)
from apps.users.admin_navigation import poster_requests
from apps.users.models import User
from tests.apps.integrations.poster.test_connection import (
    ONE_SPOT,
    POSTER_SETTINGS,
    TOKEN,
    TWO_SPOTS,
    _answer,
    _owner,
)
from tests.apps.integrations.poster.test_install import INSTALL, InstallFixture, _venue

Installed = PosterInstallation.Status
REQUEST = {"action": "request", "name": "Олена", "phone": "+380 67 123 45 67",
           "venue": "Кава на розі", "comment": "Дві точки"}


class RequestTests(InstallFixture):
    def request(self, client=None, **fields):
        return (client or self.client).post(INSTALL, {**REQUEST, **fields})

    def test_a_venue_without_botera_leaves_a_request(self):
        self.install()
        page = self.client.get(INSTALL)
        self.assertContains(page, 'name="phone"')
        response = self.request()
        self.assertContains(response, "Заявка отправлена")
        installation = PosterInstallation.objects.get()
        self.assertEqual(installation.status, Installed.REQUESTED)
        self.assertEqual((installation.contact_name, installation.contact_phone,
                          installation.venue_name, installation.comment),
                         ("Олена", "+380 67 123 45 67", "Кава на розі", "Дві точки"))
        self.assertIsNotNone(installation.requested_at)
        self.assertEqual(installation.get_access_token(), TOKEN)  # the platform links it
        self.assertFalse(PosterConnection.objects.exists())
        self.assertContains(self.client.get(INSTALL), "Заявка отправлена")

    def test_a_name_a_venue_and_a_phone_are_needed(self):
        self.install()
        for missing in ({"name": ""}, {"venue": " "}, {"phone": "12"}):
            with self.subTest(**missing):
                self.assertEqual(self.request(**missing).status_code, 400)
        self.assertEqual(PosterInstallation.objects.get().status, Installed.PENDING)

    def test_a_request_can_be_corrected(self):
        self.install()
        self.request()
        self.request(phone="+380 50 000 00 00")
        self.assertEqual(PosterInstallation.objects.get().contact_phone, "+380 50 000 00 00")

    def test_another_browser_cannot_leave_one(self):
        self.install()
        self.assertEqual(self.request(client=self.client_class()).status_code, 410)
        self.assertEqual(PosterInstallation.objects.get().status, Installed.PENDING)

    def test_the_owner_can_still_link_a_requested_one(self):
        self.install()
        self.request()
        self.client.force_login(self.owner)
        self.link()
        installation = PosterInstallation.objects.get()
        self.assertEqual((installation.status, installation.partner),
                         (Installed.LINKED, self.partner))

    def test_removing_the_app_in_poster_removes_the_request(self):
        self.install()
        self.request()
        event = PosterWebhookEvent.objects.create(
            account="venue", entity="application", entity_id="4242", action="removed",
            event_time=1, dedupe_key="request-removed", payload={},
        )
        webhooks.process(event.pk)
        installation = PosterInstallation.objects.get()
        self.assertEqual((installation.status, installation.access_token_encrypted),
                         (Installed.REMOVED, ""))


class PlatformTests(InstallFixture):
    def setUp(self):
        super().setUp()
        self.platform = User.objects.create_superuser(
            username="poster_platform", password="pass12345", email="")
        self.install()
        self.client.post(INSTALL, REQUEST)
        self.installation = PosterInstallation.objects.get()
        self.admin_page = reverse("admin:poster_posterinstallation_change",
                                  args=[self.installation.pk])

    def act(self, code):
        return self.client.post(
            reverse("admin:poster_posterinstallation_act", args=[self.installation.pk]),
            {"object_action": code},
        )

    def test_the_platform_sees_the_requests(self):
        self.client.force_login(self.platform)
        listing = self.client.get(reverse("admin:poster_posterinstallation_changelist"))
        self.assertContains(listing, "Кава на розі")
        self.assertContains(listing, "+380 67 123 45 67")
        request = mock.Mock(user=self.platform)
        self.assertEqual(poster_requests(request), 1)
        self.assertNotContains(self.client.get(self.admin_page), TOKEN)

    def test_a_venue_does_not(self):
        self.client.force_login(self.owner)
        listing = self.client.get(reverse("admin:poster_posterinstallation_changelist"))
        self.assertIn(listing.status_code, (302, 403))
        self.assertEqual(poster_requests(mock.Mock(user=self.owner)), "")

    def test_the_platform_links_a_request_to_the_venue_it_made(self):
        made = _venue("poster-request-made", name="Кава на розі")
        self.client.force_login(self.platform)
        self.assertNotContains(self.client.get(self.admin_page), 'value="link"')
        self.client.post(self.admin_page, {"partner": str(made.pk), "_continue": "1"})
        self.assertContains(self.client.get(self.admin_page), 'value="link"')
        self.act("link")
        connection = PosterConnection.objects.get(partner=made)
        self.assertEqual((connection.status, connection.connected_by),
                         (PosterConnection.Status.ACTIVE, self.platform))
        self.installation.refresh_from_db()
        self.assertEqual((self.installation.status, self.installation.linked_by),
                         (Installed.LINKED, self.platform))
        self.assertEqual(self.installation.access_token_encrypted, "")
        self.assertEqual(poster_requests(mock.Mock(user=self.platform)), "")

    def test_without_a_chosen_venue_nothing_is_linked(self):
        self.client.force_login(self.platform)
        self.act("link")
        self.assertFalse(PosterConnection.objects.exists())
        self.assertEqual(PosterInstallation.objects.get().status, Installed.REQUESTED)

    def test_a_linked_one_is_kept_as_it_is(self):
        made = _venue("poster-request-kept", name="Made")
        self.client.force_login(self.platform)
        self.client.post(self.admin_page, {"partner": str(made.pk), "_continue": "1"})
        self.act("link")
        other = _venue("poster-request-other", name="Other")
        self.client.post(self.admin_page, {"partner": str(other.pk), "_continue": "1"})
        self.installation.refresh_from_db()
        self.assertEqual(self.installation.partner, made)
        self.assertNotContains(self.client.get(self.admin_page), 'value="link"')


@skipUnless(db_connection.vendor == "postgresql", "нужны построчные блокировки")
class RequestWhileLinkingTests(TransactionTestCase):
    """The platform links while the guest's browser sends the request: the
    request waits for the link and finds the installation linked — it does
    not turn it back into a request."""

    @override_settings(**POSTER_SETTINGS)
    def test_the_link_stays(self):
        partner = _venue("poster-request-race")
        owner = _owner(partner, "poster_request_race_owner")
        with mock.patch.object(services, "exchange_code", return_value=_answer()), \
                mock.patch.object(services, "fetch_spots", return_value=ONE_SPOT):
            installation = services.receive_installation(session={}, account="venue",
                                                         code="code-placeholder")
        save = services._save_connection

        def slow_save(**kwargs):
            connection = save(**kwargs)
            time.sleep(0.5)  # the installation row is locked meanwhile
            return connection

        results = []

        def link():
            try:
                services.link_installation(installation_id=installation.pk, user=owner,
                                           partner_id=partner.pk)
                results.append("linked")
            finally:
                db_connection.close()

        def request():
            time.sleep(0.2)
            try:
                services.request_installation(
                    installation_id=installation.pk, name="Олена", phone="+380671234567",
                    venue_name="Кава", comment="")
                results.append("requested")
            except services.PosterConnectError:
                results.append("refused")
            finally:
                db_connection.close()

        with mock.patch.object(services, "fetch_spots", return_value=TWO_SPOTS), \
                mock.patch.object(services, "fetch_waiters", return_value=[]), \
                mock.patch.object(services, "_save_connection", side_effect=slow_save):
            threads = [threading.Thread(target=link), threading.Thread(target=request)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(sorted(results), ["linked", "refused"])
        self.assertEqual(PosterInstallation.objects.get().status, Installed.LINKED)

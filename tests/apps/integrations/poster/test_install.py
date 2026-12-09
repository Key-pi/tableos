"""Installing Botera Shop from Poster's catalog, step 8.3б (owner
2026-12-09): Poster's return comes without a press of «Подключить Poster» in
Admin — the code is traded at once and the installation kept (its number in
this browser's session); the owner of a venue in Botera logs in, chooses the
venue and it is connected as by the button. Poster itself is replaced by
mocks, as in ``test_connection.py``."""

import threading
from datetime import timedelta
from unittest import mock, skipUnless

from django.db import connection as db_connection
from django.db import transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.integrations.poster import floor_sync, menu_sync, services
from apps.integrations.poster.client import PosterError
from apps.integrations.poster.models import PosterConnection, PosterInstallation
from apps.partners.models import Partner
from apps.users.models import AdminAccessProfile
from tests.apps.integrations.poster.test_connection import (
    CALLBACK,
    ONE_SPOT,
    POSTER_SETTINGS,
    TOKEN,
    TWO_SPOTS,
    _answer,
    _manager,
    _owner,
)

Installed = PosterInstallation.Status
INSTALL = "/integrations/poster/install/"


def _venue(slug, name="Kava"):
    return Partner.objects.create(name=name, slug=slug, status=Partner.Status.ACTIVE)


@override_settings(**POSTER_SETTINGS)
class InstallFixture(TestCase):
    def setUp(self):
        self.partner = _venue("poster-install-kava")
        self.owner = _owner(self.partner, "poster_install_owner")
        self.exchange_mock = mock.patch.object(
            services, "exchange_code",
            return_value=_answer(user={"id": 4, "name": "Власник Тест"}),
        ).start()
        self.spots_mock = mock.patch.object(services, "fetch_spots",
                                            return_value=ONE_SPOT).start()
        self.waiters_mock = mock.patch.object(services, "fetch_waiters", return_value=[]).start()
        self.menu_mock = mock.patch.object(menu_sync, "fetch_menu", return_value=([], [])).start()
        mock.patch.object(floor_sync, "fetch_floor", return_value=([], [])).start()
        self.addCleanup(mock.patch.stopall)

    def install(self, client=None, **query):
        """Poster sends the browser back after «Установить» in its catalog."""

        params = {"code": "code-placeholder", "account": "venue"}
        params.update(query)
        return (client or self.client).get(CALLBACK, params)

    def link(self, partner=None, client=None):
        return (client or self.client).post(INSTALL, {"partner": str((partner or self.partner).pk)})


class ReceivedTests(InstallFixture):
    def test_a_return_without_a_press_is_kept_as_an_installation(self):
        response = self.install()
        self.assertRedirects(response, INSTALL, fetch_redirect_response=False)
        installation = PosterInstallation.objects.get()
        self.assertEqual(installation.status, Installed.PENDING)
        self.assertEqual((installation.account, installation.account_number),
                         ("venue", "100200"))
        self.assertEqual(installation.get_access_token(), TOKEN)
        self.assertNotIn("token-placeholder", installation.access_token_encrypted)
        self.assertEqual(installation.tariff, {"key": "business"})
        self.assertEqual(installation.available_spots, ONE_SPOT)
        self.assertEqual((installation.poster_user_id, installation.poster_user_name),
                         (4, "Власник Тест"))
        self.assertIsNone(installation.partner)
        self.assertEqual(self.client.session[services.INSTALL_SESSION_KEY]["id"],
                         str(installation.pk))
        self.assertFalse(PosterConnection.objects.exists())
        self.exchange_mock.assert_called_once()
        self.assertEqual(self.exchange_mock.call_args.kwargs["code"], "code-placeholder")

    def test_the_page_shows_whose_poster_and_asks_to_log_in(self):
        self.install()
        response = self.client.get(INSTALL)
        self.assertContains(response, "venue")
        self.assertContains(response, "Головна")
        self.assertContains(response, reverse("admin:login") + "?next=" + INSTALL)
        self.assertNotContains(response, TOKEN)

    def test_a_cancelled_installation_saves_nothing(self):
        response = self.install(code="", error="access_denied")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "отменена")
        self.assertFalse(PosterInstallation.objects.exists())
        self.exchange_mock.assert_not_called()

    def test_a_strange_account_is_refused_before_asking_poster(self):
        for bad in ("evil.com/x?", "venue.joinposter.com", ""):
            with self.subTest(account=bad):
                self.assertEqual(self.install(account=bad).status_code, 400)
        self.assertFalse(PosterInstallation.objects.exists())
        self.exchange_mock.assert_not_called()

    def test_poster_refusing_the_code_saves_nothing(self):
        self.exchange_mock.side_effect = PosterError("wrong code", code=33, http_status=400)
        response = self.install()
        self.assertContains(response, "wrong code", status_code=400)
        self.assertFalse(PosterInstallation.objects.exists())

    @override_settings(POSTER_APPLICATION_SECRET="")
    def test_without_the_platforms_application_nothing_is_asked(self):
        self.assertEqual(self.install().status_code, 400)
        self.exchange_mock.assert_not_called()

    def test_a_press_in_admin_still_goes_the_old_way(self):
        self.client.force_login(self.owner)
        self.client.post(reverse("admin:poster_posterconnection_connect"))
        self.install()
        self.assertFalse(PosterInstallation.objects.exists())
        self.assertEqual(PosterConnection.objects.get().status, PosterConnection.Status.ACTIVE)

    def test_no_installation_no_page(self):
        response = self.client.get(INSTALL)
        self.assertContains(response, "не найдена", status_code=410)


class LinkTests(InstallFixture):
    def test_the_owner_links_it_to_their_venue(self):
        self.install()
        self.client.force_login(self.owner)
        page = self.client.get(INSTALL)
        self.assertContains(page, "Kava")
        response = self.link()
        connection = PosterConnection.objects.get(partner=self.partner)
        self.assertRedirects(
            response, reverse("admin:poster_posterconnection_change", args=[connection.pk]),
            fetch_redirect_response=False,
        )
        self.assertEqual((connection.status, connection.spot_id, connection.account,
                          connection.account_number),
                         (PosterConnection.Status.ACTIVE, 1, "venue", "100200"))
        self.assertEqual(connection.get_access_token(), TOKEN)
        self.assertEqual(connection.connected_by, self.owner)
        self.assertEqual(connection.tariff, {"key": "business"})
        self.assertEqual((connection.poster_user_id, connection.poster_user_name),
                         (4, "Власник Тест"))
        installation = PosterInstallation.objects.get()
        self.assertEqual((installation.status, installation.partner, installation.linked_by),
                         (Installed.LINKED, self.partner, self.owner))
        self.assertIsNotNone(installation.linked_at)
        self.assertEqual(installation.access_token_encrypted, "")  # moved, not copied
        self.assertNotIn(services.INSTALL_SESSION_KEY, self.client.session)
        self.spots_mock.assert_called_with(TOKEN)  # the token is alive
        self.menu_mock.assert_called_once_with(TOKEN)

    def test_logging_in_keeps_the_installation(self):
        self.install()
        self.client.post(reverse("admin:login") + "?next=" + INSTALL, {
            "username": "poster_install_owner", "password": "pass12345",
        })
        self.assertContains(self.client.get(INSTALL), "Kava")

    def test_another_browser_cannot_link_it(self):
        self.install()
        other = self.client_class()
        other.force_login(self.owner)
        installation = PosterInstallation.objects.get()
        response = other.post(INSTALL, {"partner": str(self.partner.pk),
                                        "installation": str(installation.pk)})
        self.assertEqual(response.status_code, 410)
        self.assertFalse(PosterConnection.objects.exists())

    def test_only_the_owner_of_the_venue(self):
        stranger_venue = _venue("poster-install-other", name="Other")
        stranger = _owner(stranger_venue, "poster_install_stranger")
        manager = _manager(self.partner, "poster_install_manager")
        self.install()
        for person in (stranger, manager):
            with self.subTest(person=person.username):
                self.client.force_login(person)
                self.link()
        self.assertFalse(PosterConnection.objects.exists())
        self.assertEqual(PosterInstallation.objects.get().status, Installed.PENDING)

    def test_the_owner_of_a_network_links_any_of_its_venues(self):
        from apps.partners.models import Network

        network = Network.objects.create(name="Kava Net")
        second = _venue("poster-install-second", name="Kava Podil")
        Partner.objects.filter(pk__in=[self.partner.pk, second.pk]).update(network=network)
        self.install()
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(INSTALL), "Kava Podil")
        self.link(partner=second)
        self.assertEqual(PosterConnection.objects.get().partner, second)

    def test_not_logged_in_links_nothing(self):
        self.install()
        response = self.link()
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("admin:login"), response["Location"])
        self.assertFalse(PosterConnection.objects.exists())

    def test_linked_once(self):
        self.install()
        self.client.force_login(self.owner)
        self.link()
        self.assertEqual(self.link().status_code, 410)
        self.assertEqual(PosterConnection.objects.count(), 1)

    def test_an_old_installation_is_not_linked(self):
        self.install()
        PosterInstallation.objects.update(created_at=timezone.now() - timedelta(days=2))
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(INSTALL), "не найдена", status_code=410)
        self.link()
        self.assertFalse(PosterConnection.objects.exists())

    def test_a_dead_token_is_found_before_linking(self):
        self.install()
        self.spots_mock.side_effect = PosterError("access token invalid", code=10,
                                                  http_status=401)
        self.client.force_login(self.owner)
        response = self.link()
        self.assertContains(response, "access token invalid", status_code=400)
        self.assertFalse(PosterConnection.objects.exists())
        self.assertEqual(PosterInstallation.objects.get().status, Installed.PENDING)

    def test_a_spot_of_another_venue_is_not_taken_over(self):
        other = _venue("poster-install-busy", name="Busy")
        busy = PosterConnection(partner=other, account="venue", account_number="100200",
                                spot_id=1, status=PosterConnection.Status.ACTIVE)
        busy.set_access_token("other-placeholder")
        busy.save()
        self.install()
        self.client.force_login(self.owner)
        response = self.link()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(PosterInstallation.objects.get().status, Installed.PENDING)
        connection = PosterConnection.objects.filter(partner=self.partner).first()
        self.assertTrue(connection is None
                        or connection.status != PosterConnection.Status.ACTIVE)

    def test_a_venue_on_another_poster_is_switched_to_this_one(self):
        old = PosterConnection(partner=self.partner, account="old", account_number="1",
                               spot_id=9, status=PosterConnection.Status.ACTIVE)
        old.set_access_token("old-placeholder")
        old.save()
        self.install()
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(INSTALL), "old")  # the page warns
        self.link()
        old.refresh_from_db()
        self.assertEqual((old.account, old.get_access_token()), ("venue", TOKEN))

    def test_without_an_owned_venue_the_page_says_so(self):
        AdminAccessProfile.objects.filter(user=self.owner).update(is_partner_owner=False)
        self.install()
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(INSTALL), "владелец заведения")


class RemovedInPosterTests(InstallFixture):
    def test_removing_the_app_cancels_a_pending_installation(self):
        from apps.integrations.poster import webhooks
        from apps.integrations.poster.models import PosterWebhookEvent

        self.install()
        event = PosterWebhookEvent.objects.create(
            account="venue", entity="application", entity_id="4242", action="removed",
            event_time=1, dedupe_key="install-removed", payload={},
        )
        webhooks.process(event.pk)
        installation = PosterInstallation.objects.get()
        self.assertEqual(installation.status, Installed.REMOVED)
        self.assertEqual(installation.access_token_encrypted, "")
        self.assertEqual(PosterWebhookEvent.objects.get().status,
                         PosterWebhookEvent.Status.PROCESSED)
        self.client.force_login(self.owner)
        self.assertEqual(self.link().status_code, 410)


class NetworkOutsideTransactionTests(TransactionTestCase):
    @override_settings(**POSTER_SETTINGS)
    def test_poster_is_asked_before_any_transaction_opens(self):
        partner = _venue("poster-install-tx")
        owner = _owner(partner, "poster_install_tx_owner")
        seen = []

        def asked(result):
            def call(*args, **kwargs):
                seen.append(transaction.get_connection().in_atomic_block)
                return result
            return call

        with mock.patch.object(services, "exchange_code", side_effect=asked(_answer())), \
                mock.patch.object(services, "fetch_spots", side_effect=asked(ONE_SPOT)), \
                mock.patch.object(services, "fetch_waiters", side_effect=asked([])):
            installation = services.receive_installation(session={}, account="venue",
                                                         code="code-placeholder")
            services.link_installation(installation_id=installation.pk, user=owner,
                                       partner_id=partner.pk)
        self.assertEqual(seen, [False] * len(seen))
        self.assertGreaterEqual(len(seen), 4)
        self.assertEqual(PosterConnection.objects.get(partner=partner).status,
                         PosterConnection.Status.ACTIVE)


@skipUnless(db_connection.vendor == "postgresql", "нужны построчные блокировки")
class TwoLinksAtOnceTests(TransactionTestCase):
    """Two presses of «Подключить» — or the owner and the platform — at once:
    the installation is linked once. Two spots: both venues would wait for
    a spot, so the index of a working spot does not decide it."""

    @override_settings(**POSTER_SETTINGS)
    def test_linked_once(self):
        first = _venue("poster-install-race-1", name="One")
        second = _venue("poster-install-race-2", name="Two")
        owners = [_owner(first, "poster_race_one"), _owner(second, "poster_race_two")]
        with mock.patch.object(services, "exchange_code", return_value=_answer()), \
                mock.patch.object(services, "fetch_spots", return_value=ONE_SPOT):
            installation = services.receive_installation(session={}, account="venue",
                                                         code="code-placeholder")
        barrier = threading.Barrier(2)
        results = []

        def spots(token):
            barrier.wait(timeout=5)
            return TWO_SPOTS

        def run(owner, partner):
            try:
                services.link_installation(installation_id=installation.pk, user=owner,
                                           partner_id=partner.pk)
                results.append("linked")
            except services.PosterConnectError:
                results.append("refused")
            finally:
                db_connection.close()

        with mock.patch.object(services, "fetch_spots", side_effect=spots), \
                mock.patch.object(services, "fetch_waiters", return_value=[]):
            threads = [threading.Thread(target=run, args=(owner, partner))
                       for owner, partner in zip(owners, (first, second), strict=True)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(sorted(results), ["linked", "refused"])
        self.assertEqual(PosterConnection.objects.count(), 1)
        self.assertEqual(PosterInstallation.objects.get().status, Installed.LINKED)

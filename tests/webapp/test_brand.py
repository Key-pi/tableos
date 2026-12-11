"""Brand colours of the Mini App (PQ-068, owner 2026-12-11): the venue's
colour for buttons, chosen tabs and the header, over the guest's Telegram
theme (light or dark stays readable); a logo in the header; a preview in
Admin; the staff screen in the same colours."""

import io
import shutil
import tempfile

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from PIL import Image

from apps.partners.branding import accent_text, brand_of
from apps.partners.models import PartnerBotSettings
from apps.users.constants import AdminAccessPreset
from tests.apps.users.test_admin_navigation import admin_user
from tests.webapp.test_staff_api import OWNER_TG, StaffFixture


def png(size=(900, 600), color=(200, 30, 60)) -> SimpleUploadedFile:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return SimpleUploadedFile("logo.png", buffer.getvalue(), content_type="image/png")


class BrandFixture(StaffFixture):
    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)
        super().setUp()
        self.settings = PartnerBotSettings.objects.get(partner=self.partner)

    def brand(self, color="", logo=None):
        self.settings.brand_color = color
        if logo is not None:
            self.settings.brand_logo = logo
        self.settings.full_clean()
        self.settings.save()
        self.settings.refresh_from_db()


class ColourTests(BrandFixture):
    def test_the_text_on_the_colour_is_readable(self):
        self.assertEqual(accent_text("#FFD400"), "#000000")  # yellow — black text
        self.assertEqual(accent_text("#0B3D91"), "#FFFFFF")  # dark blue — white
        self.assertEqual(accent_text("#E30613"), "#FFFFFF")  # red — white

    def test_only_a_colour_is_accepted(self):
        for wrong in ("red", "#12345", "#GGGGGG", "javascript:1", "#12345678"):
            with self.subTest(wrong=wrong), self.assertRaises(ValidationError):
                self.brand(wrong)
        self.brand("#ff8800")
        self.assertEqual(self.settings.brand_color, "#FF8800")  # one way of writing it

    def test_none_without_a_colour_and_a_logo(self):
        self.assertIsNone(brand_of(self.partner))
        self.brand("#0B3D91")
        self.assertEqual(brand_of(self.partner),
                         {"color": "#0B3D91", "text": "#FFFFFF", "logo": ""})


class LogoTests(BrandFixture):
    def test_kept_small(self):
        self.brand(logo=png())
        self.assertTrue(self.settings.brand_logo.name.endswith(".webp"))
        with Image.open(self.settings.brand_logo.path) as logo:
            self.assertLessEqual(max(logo.size), 256)
        self.assertTrue(brand_of(self.partner)["logo"].endswith(".webp"))

    def test_not_an_image(self):
        fake = SimpleUploadedFile("logo.png", b"<script>alert(1)</script>", "image/png")
        with self.assertRaises(ValidationError):
            self.brand(logo=fake)

    def test_a_broken_picture(self):
        whole = png().read()
        cut = SimpleUploadedFile("logo.png", whole[: len(whole) // 2], "image/png")
        with self.assertRaises(ValidationError):
            self.brand(logo=cut)


class GuestTests(BrandFixture):
    def test_the_state_carries_the_brand(self):
        self.assertIsNone(self.call("state")[1]["brand"])
        self.brand("#FFD400", logo=png())
        brand = self.call("state")[1]["brand"]
        self.assertEqual((brand["color"], brand["text"]), ("#FFD400", "#000000"))
        self.assertTrue(brand["logo"])

    def test_the_page_is_coloured_before_its_script(self):
        page = reverse("webapp:guest", args=[self.bot.id.hex])
        self.assertNotContains(self.client.get(page), "--brand:")
        self.brand("#0B3D91")
        html = self.client.get(page).content.decode()
        self.assertIn("--brand: #0B3D91", html)
        self.assertIn("--brand-text: #FFFFFF", html)


class StaffTests(BrandFixture):
    def test_the_staff_screen_too(self):
        self.brand("#E30613")
        status, body = self.staff_call("state", user_id=OWNER_TG)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["brand"]["color"], "#E30613")
        page = reverse("webapp:staff", args=[self.bot.id.hex])
        self.assertIn("--brand: #E30613", self.client.get(page).content.decode())


class AdminTests(BrandFixture):
    def test_the_preview_next_to_the_colour(self):
        owner = admin_user(self.partner, "brand_owner", AdminAccessPreset.OWNER, owner=True)
        self.client.force_login(owner)
        page = self.client.get(reverse("admin:partners_partnerbotsettings_change",
                                       args=[self.settings.pk]))
        self.assertContains(page, 'name="brand_color"')
        self.assertContains(page, 'name="brand_logo"')
        self.assertContains(page, "data-brand-preview")
        self.assertContains(page, "partners/brand-preview.js")

    def test_shown_with_the_mini_app_or_the_staff_screen(self):
        from apps.partners.admin import _shown_when

        for name in ("brand_color", "brand_logo"):
            self.assertEqual(_shown_when(name), "(module_webapp_enabled == true || "
                                                "module_staff_screen_enabled == true)")

import json
import subprocess
import tempfile
from pathlib import Path
from io import BytesIO

import imageio_ffmpeg
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, RequestFactory, override_settings
from django.urls import reverse
from PIL import Image

from .models import RamjicartBanner
from .views import public_client_config


def photo():
    buf = BytesIO()
    Image.new("RGB", (100, 60), "orange").save(buf, "PNG")
    return SimpleUploadedFile("demo.png", buf.getvalue(), "image/png")


@override_settings(STORAGES={"default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
                            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class BannerTest(TestCase):
    def setUp(self):
        self.obj = RamjicartBanner.objects.get(position="home0")
        self.url = reverse("admin:orders_ramjicartbanner_change", args=[self.obj.pk])
        self.user = get_user_model().objects.create_superuser("owner", "a@example.com", "password")
        self.client.force_login(self.user)

    def config(self):
        request = RequestFactory().get("/")
        with patch("orders.views.website_state", return_value={"pausedFeatures": []}):
            return json.loads(public_client_config(request).content)["ramjiBanners"]

    def test_edit(self):
        self.assertEqual(RamjicartBanner.objects.count(), 6)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        def save(**data):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(self.url, data)
                self.assertEqual(response.status_code, 302, response.content[:100])
            self.obj.refresh_from_db()
        save(enabled="on", upload=photo(), photo2=photo())
        self.assertEqual(self.config()["home0"]["mediaKind"], "carousel")
        old = self.obj.media_files
        save(enabled="on", upload=photo())
        self.assertFalse(default_storage.exists(old[0]))
        self.assertEqual(self.config()["home0"]["mediaKind"], "photo")
        save()
        self.assertIs(self.config()["home0"], False)
        self.assertEqual(self.obj.kind, "photo")
        save(enabled="on", clear_media="on")
        self.assertNotIn("home0", self.config())

    def test_video(self):
        with tempfile.TemporaryDirectory() as directory:
            clip = Path(directory) / "test.mp4"
            subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-loglevel", "error", "-f", "lavfi",
                            "-i", "color=c=orange:s=160x100:d=1", "-c:v", "libx264", str(clip)],
                           check=True, timeout=15)
            video = SimpleUploadedFile("banner.mp4", clip.read_bytes(), "video/mp4")
        response = self.client.post(self.url, {"enabled": "on", "upload": video})
        self.assertEqual(response.status_code, 302)
        card = self.config()["home0"]
        self.assertEqual(card["mediaKind"], "video")
        self.assertTrue(card["media"][0].endswith(".mp4"))

    def test_invalid_and_staff(self):
        for name in ("fake.jpg", "fake.mp4"):
            response = self.client.post(self.url, {"upload": SimpleUploadedFile(name, b"oops")})
            self.assertContains(response, "valid photos")
        self.user.is_superuser = False
        self.assertFalse(admin.site._registry[RamjicartBanner].has_change_permission(
            type("Request", (), {"user": self.user})()))

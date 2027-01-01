from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from .ads import record
from .models import AccountProfile, Advertiser, AdCampaign, AdView


@override_settings(ADS_CHECKOUT_ENABLED=True, CASHFREE_ENABLED=True, AD_RATE_PAISE=5)
class AdvertiserTests(TestCase):
    endpoint = "/api/advertiser/panel"

    def setUp(self):
        self.client = APIClient()
        self.users = [get_user_model().objects.create_user(username=n, email=n+"@example.org")
                      for n in ("owner", "visitor")]
        for user in self.users:
            AccountProfile.objects.update_or_create(user=user, defaults={"role":"customer", "approved":True})
        self.client.force_authenticate(self.users[0])
        self.info = dict(action="register", name="Udaan Academy", phone="9876543210", locality="Basti",
                         latitude="26", longitude="82", website="https://example.org")
        self.details = dict(action="create", headline="Tuition in Basti", budget=100, daily=10,
                            viewLimit=15, rate=5, radius=2, house=True, payment="fake")

    def test_media_campaigns(self):
        from tempfile import TemporaryDirectory
        from io import BytesIO
        from PIL import Image
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.core.files.storage import default_storage
        image = BytesIO()
        Image.new("RGB", (64, 80)).save(image, "PNG")
        def post(kind, count):
            files = [SimpleUploadedFile("sample.png", image.getvalue(), "image/png") for _ in range(count)]
            return self.client.post(self.endpoint, dict(self.details, mediaKind=kind, media=files), format="multipart")
        with TemporaryDirectory() as directory, self.settings(MEDIA_ROOT=directory):
            self.assertEqual(self.client.post(self.endpoint, dict(self.info, website=""), format="multipart").status_code, 200)
            for kind, count in [("photo",0),("video",1),("carousel",1),("carousel",6),("link",1)]:
                self.assertEqual(post(kind,count).status_code,400)
            for kind, count in [("photo",1),("carousel",3)]:
                result = post(kind,count)
                self.assertEqual(result.status_code,200,result.content)
                paths = AdCampaign.objects.get(media_kind=kind).media_files
                self.assertEqual(len(paths),count)
                self.assertTrue(all(default_storage.exists(path) for path in paths))

    def create(self):
        self.assertTrue(self.client.get(self.endpoint).json()["register"])
        response = self.client.post(self.endpoint, self.info, format="multipart")
        self.assertEqual(response.status_code, 200, response.content)
        response = self.client.post(self.endpoint, self.details, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        ad = AdCampaign.objects.get()
        self.assertFalse(ad.house or ad.payment or ad.shop_id)
        self.assertEqual(ad.advertiser.owner, self.users[0])
        return ad

    def test_cover_lifecycle(self):
        from tempfile import TemporaryDirectory
        from io import BytesIO
        from PIL import Image
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.core.files.storage import default_storage
        self.create()
        def send(content):
            return self.client.post(self.endpoint, {"action": "cover", "cover":
                SimpleUploadedFile("cover.png", content, "image/png")}, format="multipart")
        with TemporaryDirectory() as root, override_settings(MEDIA_ROOT=root):
            for size in [(2200, 1100), (400, 900)]:
                buffer = BytesIO()
                Image.new("RGB", size).save(buffer, "PNG")
                with self.captureOnCommitCallbacks(execute=True):
                    result = send(buffer.getvalue())
                self.assertEqual(result.status_code, 200, result.content)
                self.assertIn("ads-covers/", result.json()["coverUrl"])
                photo = Advertiser.objects.get().ads_cover
                with photo.open() as file, Image.open(file) as saved:
                    self.assertEqual(saved.size, (1920, 960) if size[0] > 1920 else size)
                if size[0] > 1920:
                    first = photo.name
                else:
                    self.assertFalse(default_storage.exists(first))
            self.assertEqual(send(b"invalid").status_code, 400)
            self.assertEqual(send(b"x" * 2097153).status_code, 400)
            self.client.force_authenticate(self.users[1])
            self.assertEqual(send(buffer.getvalue()).status_code, 409)
            self.client.force_authenticate(self.users[0])
            self.assertEqual(self.client.get(self.endpoint).json()["coverUrl"], result.json()["coverUrl"])
            with self.captureOnCommitCallbacks(execute=True):
                removed = self.client.post(self.endpoint, {"action":"remove_cover"}, format="multipart")
            self.assertEqual(removed.json()["coverUrl"], "")
            self.assertFalse(default_storage.exists(photo.name))

    def test_billing(self):
        ad = self.create()
        with patch("orders.views._cashfree_api", return_value=dict(order_id=ad.gateway,
                   order_status="ACTIVE", payment_session_id="demo")) as api:
            res = self.client.post(self.endpoint, dict(action="pay", id=ad.pk), format="json")
            self.assertEqual(res.json()["paymentSessionId"], "demo")
            self.assertTrue(api.call_args.args[2]["customer_details"]["customer_id"].startswith("biz_"))
        self.assertTrue(record(ad.gateway, dict(payment_amount="100", payment_currency="INR",
                                                 cf_payment_id="100", payment_status="SUCCESS")))
        def slot(**data):
            return self.client.post("/api/customer/ad", data or dict(lat=26, lng=82), format="json").json()
        self.assertIsNone(slot()["ad"])
        self.client.force_authenticate(self.users[1])
        self.assertIsNone(slot(lat=28, lng=82)["ad"])
        with patch("orders.ads.time", **{"time.return_value": 1}):
            banner = slot()["ad"]
        self.assertEqual(banner["website"], self.info["website"])
        self.assertTrue(slot(ticket=banner["ticket"])["counted"])
        self.assertFalse(slot(ticket=banner["ticket"])["counted"])
        self.assertIsNone(slot()["ad"])
        self.assertEqual(AdView.objects.get().cost, 5)

    def test_isolation(self):
        ad = self.create()
        self.client.force_authenticate(self.users[1])
        self.client.post(self.endpoint, self.info, format="multipart")
        for action in ["pause", "pay", "verify", "limit"]:
            response = self.client.post(self.endpoint, dict(action=action, id=ad.pk), format="json")
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.get(self.endpoint).json()["campaigns"], [])
        Advertiser.objects.update(active=False)
        self.assertEqual(self.client.get(self.endpoint).status_code, 403)

    def test_unsafe_details(self):
        for invalid in (dict(website="javascript:alert(1)"), dict(website="https://someone@example.org"),
                        dict(latitude="99"), dict(phone="12")):
            response = self.client.post(self.endpoint, dict(self.info, **invalid), format="multipart")
            self.assertEqual(response.status_code, 400)
        self.assertFalse(Advertiser.objects.exists())

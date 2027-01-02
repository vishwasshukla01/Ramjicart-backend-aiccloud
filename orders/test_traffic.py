from datetime import timedelta
from uuid import uuid4

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from django.template import Template, Context
from types import SimpleNamespace

from .models import SiteVisit
from .templatetags.business_overview import website_traffic


@override_settings(CORS_ALLOWED_ORIGINS=["https://ramjicart.in"])
class TrafficTest(TestCase):
    def setUp(self):
        cache.clear()
        self.context = {"request": SimpleNamespace(user=SimpleNamespace(is_superuser=True))}

    def hit(self, event, browser, origin="https://ramjicart.in"):
        return self.client.post("/api/traffic", f"{event}:{browser}",
                                content_type="text/plain", HTTP_ORIGIN=origin).status_code

    def test_views(self):
        key = uuid4()
        self.assertEqual(self.hit("v", key), 204)
        self.assertEqual(self.hit("v", key), 204)
        self.assertEqual(self.hit("v", uuid4()), 204)
        SiteVisit.objects.filter(browser=key).update(last_seen=timezone.now()-timedelta(minutes=6))
        self.assertEqual(website_traffic(self.context), dict(active=1, visitors=2, views=3, yesterday=0))
        self.assertEqual(self.hit("h", key), 204)
        self.assertEqual(website_traffic(self.context)["views"], 3)
        self.assertEqual(website_traffic(self.context)["active"], 2)
        self.assertEqual(Template("{% load business_overview %}{% website_traffic as t %}{{ t.visitors }}").render(Context(self.context)), "2")
        self.context["request"].user.is_superuser = False
        self.assertEqual(website_traffic(self.context), {})

    def test_reject(self):
        self.assertEqual(self.hit("v", uuid4(), "https://example.org"), 403)
        self.assertEqual(self.hit("v", "bad"), 400)
        self.assertEqual(self.hit("h", uuid4()), 204)
        self.assertFalse(SiteVisit.objects.exists())

    def test_cleanup(self):
        for days in (1, 8):
            SiteVisit.objects.create(day=timezone.localdate()-timedelta(days=days),
                                     last_seen=timezone.now()-timedelta(days=days), browser=uuid4())
        self.hit("v", uuid4())
        self.assertEqual(SiteVisit.objects.count(), 2)
        self.assertEqual(website_traffic(self.context)["yesterday"], 1)

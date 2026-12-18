"""Cache public navigation only. Prices, order details and stock always come from SQL."""
import logging
from functools import lru_cache

from django.conf import settings
from django.core.cache.backends.redis import RedisCache
from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from .models import Category

logger = logging.getLogger(__name__)
KEY = "ramjicart:categories:v1"


@lru_cache(maxsize=1)
def _cache(url):
    return RedisCache(url, {"OPTIONS": {"socket_timeout": 0.2, "socket_connect_timeout": 0.2}})


def catalog_cache(action, *args):
    if settings.CATALOG_REDIS_URL:
        try:
            return getattr(_cache(settings.CATALOG_REDIS_URL), action)(KEY, *args)
        except Exception:
            logger.warning("Category cache unavailable, using database.")
    return None


@receiver(post_save, sender=Category)
@receiver(post_delete, sender=Category)
def invalidate_categories(**kwargs):
    transaction.on_commit(lambda: catalog_cache("delete"))

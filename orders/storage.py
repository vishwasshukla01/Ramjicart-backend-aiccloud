from urllib.parse import quote

from django.conf import settings
from storages.backends.s3boto3 import S3Boto3Storage


class PublicR2Storage(S3Boto3Storage):
    """R2 object storage whose URLs use the configured public bucket domain."""

    def url(self, name, parameters=None, expire=None, http_method=None):
        base = settings.R2_PUBLIC_BASE_URL.rstrip("/")
        key = "/".join(quote(part, safe="") for part in name.lstrip("/").split("/"))
        return f"{base}/{key}"

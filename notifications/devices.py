import hashlib

from .models import Device


def detach(user, token):
    if isinstance(token, str) and token:
        Device.objects.filter(user=user, fingerprint=hashlib.sha256(token.encode()).hexdigest()).delete()

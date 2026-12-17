import json

from django.conf import settings


def firebase_admin_app():
    import firebase_admin
    from firebase_admin import credentials

    try:
        return firebase_admin.get_app()
    except ValueError:
        if settings.FIREBASE_SERVICE_ACCOUNT_JSON:
            credential_data = json.loads(settings.FIREBASE_SERVICE_ACCOUNT_JSON)
            credential = credentials.Certificate(credential_data)
        else:
            credential = credentials.Certificate(settings.FIREBASE_SERVICE_ACCOUNT_FILE)
        return firebase_admin.initialize_app(credential)

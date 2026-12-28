from django.contrib.auth.views import redirect_to_login
from django.http import FileResponse, Http404

from apps.digitalization.storage_backends import PrivateMediaStorage, PublicMediaStorage


def local_media(request, scope, name):
    if scope == "private" and not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    storage = PublicMediaStorage() if scope == "public" else PrivateMediaStorage()
    try:
        return FileResponse(storage.open(name))
    except FileNotFoundError:
        raise Http404(name)

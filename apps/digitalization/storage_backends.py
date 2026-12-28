import os
import tempfile

from botocore.exceptions import ClientError
from django.conf import settings
from django.core.files import File
from django.utils._os import safe_join
from django.utils.encoding import filepath_to_uri
from storages.backends.s3boto3 import S3Boto3Storage


class CustomDomainStorage(S3Boto3Storage):
    custom_domain = False

    def url(self, name, parameters=None, expire=None, http_method=None) -> str:
        if self.custom_domain:
            return "http{}:/{}{}".format(
                "s" if settings.USE_SSL else "",
                self.custom_domain,
                name
            )
        return super().url(name, parameters, expire, http_method)


class LocalMirrorStorage(CustomDomainStorage):
    """Read local first, fetch from S3 on a miss, never write to S3."""

    def _local(self, name):
        return safe_join(settings.LOCAL_MEDIA_ROOT, self.location, name)

    def _fetch(self, name, target):
        os.makedirs(os.path.dirname(target), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target))
        os.close(fd)
        try:
            self.bucket.download_file(self._normalize_name(name), tmp)
            os.replace(tmp, target)  # no partial files
        except ClientError as e:
            # 404: missing. InvalidObjectState: archived in Glacier.
            if e.response["Error"]["Code"] in ("404", "NoSuchKey", "InvalidObjectState"):
                raise FileNotFoundError(name) from e
            raise
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    def _open(self, name, mode="rb"):
        target = self._local(name)
        if "w" in mode:
            os.makedirs(os.path.dirname(target), exist_ok=True)
        elif not os.path.exists(target):
            self._fetch(name, target)
        return File(open(target, mode), name=name)

    def _save(self, name, content):
        target = self._local(name)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as f:
            for chunk in content.chunks():
                f.write(chunk.encode() if isinstance(chunk, str) else chunk)
        return name

    def delete(self, name):
        if os.path.exists(self._local(name)):
            os.remove(self._local(name))

    def exists(self, name):
        return os.path.exists(self._local(name)) or super().exists(name)

    def size(self, name):
        target = self._local(name)
        return os.path.getsize(target) if os.path.exists(target) else super().size(name)

    def url(self, name, parameters=None, expire=None, http_method=None):
        return f"{settings.LOCAL_MEDIA_HOST}/{self.location}/{filepath_to_uri(name)}"


MediaStorage = LocalMirrorStorage if settings.USE_LOCAL_MEDIA else CustomDomainStorage


class StaticStorage(CustomDomainStorage):
    if settings.DEBUG:
        location = settings.STATICFILES_DIRS
    else:
        location = settings.AWS_STATIC_LOCATION
        custom_domain = settings.STATIC_URL


class PublicMediaStorage(MediaStorage):
    location = settings.AWS_PUBLIC_MEDIA_LOCATION
    custom_domain = settings.MEDIA_URL
    file_overwrite = True


class PrivateMediaStorage(MediaStorage):
    location = settings.AWS_PRIVATE_MEDIA_LOCATION
    default_acl = 'private'
    file_overwrite = True
    custom_domain = False
    object_parameters = {
        'StorageClass': 'STANDARD',
    }


class IAPrivateMediaStorage(PrivateMediaStorage):
    object_parameters = {
        'StorageClass': 'STANDARD_IA',
    }


class GlacierPrivateMediaStorage(PrivateMediaStorage):
    object_parameters = {
        'StorageClass': 'DEEP_ARCHIVE',
    }

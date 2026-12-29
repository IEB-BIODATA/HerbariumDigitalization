from pathlib import Path

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from storages.backends.s3boto3 import S3Boto3Storage


class DevelopmentStorageMixin:

    @property
    def hybrid_enabled(self):
        return settings.DEV_HYBRID_STORAGE

    @property
    def local_storage(self):
        location = self.location.strip("/")

        return FileSystemStorage(
            location=Path(settings.DEV_MEDIA_ROOT) / location,
            base_url=(
                f"{settings.DEV_MEDIA_URL}{location}/"
            ),
            allow_overwrite=self.file_overwrite,
        )

    def save(self, name, content, max_length=None):
        """
        En desarrollo guarda exclusivamente en local.
        En producción mantiene el comportamiento S3.
        """
        if self.hybrid_enabled:
            return self.local_storage.save(
                name, content, max_length=max_length
            )

        return super().save(
            name, content, max_length=max_length
        )

    def open(self, name, mode="rb"):
        """
        Busca primero en local.
        Si no existe, consulta S3.
        """
        if self.hybrid_enabled:
            if mode not in ("r", "rb", "rt"):
                raise ValueError(
                    "Utilice storage.save() para escribir "
                    "archivos en desarrollo."
                )

            if self.local_storage.exists(name):
                return self.local_storage.open(name, mode)

        return super().open(name, mode)

    def exists(self, name):
        """
        Comprueba la existencia en local o S3.
        """
        if self.hybrid_enabled:
            if self.local_storage.exists(name):
                return True

        return super().exists(name)

    def delete(self, name):
        """
        En desarrollo jamás elimina archivos de S3.
        """
        if self.hybrid_enabled:
            if self.local_storage.exists(name):
                self.local_storage.delete(name)

            return

        return super().delete(name)

    def url(
        self,
        name,
        parameters=None,
        expire=None,
        http_method=None,
    ):
        """
        Retorna la URL local si el archivo existe allí.
        En caso contrario, retorna la URL de S3.
        """
        if self.hybrid_enabled:
            if self.local_storage.exists(name):
                return self.local_storage.url(name)

        return super().url(
            name,
            parameters=parameters,
            expire=expire,
            http_method=http_method,
        )

    def size(self, name):
        """
        Obtiene el tamaño del archivo local o remoto.
        """
        if self.hybrid_enabled:
            if self.local_storage.exists(name):
                return self.local_storage.size(name)

        return super().size(name)


class CustomDomainStorage(S3Boto3Storage):
    custom_domain = False

    def url(
        self,
        name,
        parameters=None,
        expire=None,
        http_method=None,
    ):
        if self.custom_domain:
            return "http{}:/{}{}".format(
                "s" if settings.USE_SSL else "",
                self.custom_domain,
                name,
            )

        return super().url(
            name,
            parameters,
            expire,
            http_method,
        )


class StaticStorage(CustomDomainStorage):

    if settings.DEBUG:
        location = settings.STATICFILES_DIRS
    else:
        location = settings.AWS_STATIC_LOCATION
        custom_domain = settings.STATIC_URL


class PublicMediaStorage(
    DevelopmentStorageMixin,
    CustomDomainStorage,
):
    location = settings.AWS_PUBLIC_MEDIA_LOCATION
    custom_domain = settings.MEDIA_URL
    file_overwrite = True


class PrivateMediaStorage(
    DevelopmentStorageMixin,
    CustomDomainStorage,
):
    location = settings.AWS_PRIVATE_MEDIA_LOCATION
    default_acl = "private"
    file_overwrite = True
    custom_domain = False

    object_parameters = {
        "StorageClass": "STANDARD",
    }


class IAPrivateMediaStorage(PrivateMediaStorage):

    object_parameters = {
        "StorageClass": "STANDARD_IA",
    }


class GlacierPrivateMediaStorage(PrivateMediaStorage):

    object_parameters = {
        "StorageClass": "DEEP_ARCHIVE",
    }
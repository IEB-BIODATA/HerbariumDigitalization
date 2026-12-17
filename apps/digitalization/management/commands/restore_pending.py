import asyncio
from io import BytesIO

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from PIL import Image
from tqdm import tqdm


from apps.digitalization.models import VoucherImported
from intranet.utils import send_mail

ARCHIVE_CLASSES = {'DEEP_ARCHIVE', 'GLACIER'}


def process_voucher(voucher_id):
    voucher = VoucherImported.objects.get(pk=voucher_id)
    public_storage = VoucherImported._meta.get_field("image_public_resized_60").storage
    base_name = "{}_{}_{:07}_resized_{}.jpg".format(
        voucher.herbarium.institution_code,
        voucher.herbarium.collection_code,
        voucher.catalog_number,
        "{}"
    )
    with voucher.image_resized_60.open("rb") as f:
        saved_name = public_storage.save(base_name.format("60"), ContentFile(f.read()))
        VoucherImported.objects.filter(pk=voucher.pk).update(image_public_resized_60=saved_name)
    with voucher.image_resized_10.open("rb") as f:
        saved_name = public_storage.save(base_name.format("10"), ContentFile(f.read()))
        VoucherImported.objects.filter(pk=voucher.pk).update(image_public_resized_10=saved_name)
    with voucher.image.open("rb") as f, Image.open(f) as img:
        output = BytesIO()
        img.save(output, format="JPEG", icc_profile=img.info.get("icc_profile"))
    public_name = "{}_{}_{:07}_public.jpg".format(
        voucher.herbarium.institution_code,
        voucher.herbarium.collection_code,
        voucher.catalog_number,
    )
    image_public_storage = VoucherImported._meta.get_field("image_public").storage
    saved_name = image_public_storage.save(public_name, ContentFile(output.getvalue()))
    VoucherImported.objects.filter(pk=voucher.pk).update(
        image_public=saved_name,
        iiif=f"{settings.CANTALOUPE_HOST}/iiif/2/{saved_name}/info.json",
    )
    VoucherImported.objects.filter(pk=voucher.pk).update(processed=True)

def _process_voucher_in_thread(voucher):
    close_old_connections()
    try:
        process_voucher(voucher)
    finally:
        close_old_connections()


class Command(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument('mail', type=str, help='Mail address to notified')
        parser.add_argument('--workers', type=int, default=16,
                            help='Maximum concurrent S3/processing calls')
        parser.add_argument('--interval', type=int, default=10 * 60,
                            help='Seconds between restore status checks per voucher')

    def handle(self, *args, **kwargs):
        mail_to_notify = kwargs['mail']
        # vouchers = list(VoucherImported.objects.filter(biodata_code__voucher_state=8))
        vouchers = list(VoucherImported.objects.filter(biodata_code__voucher_state=7, processed=False).values_list("pk", "image"))

        restored, failed = asyncio.run(
            self._restore_all(vouchers, kwargs['workers'], kwargs['interval'])
        )
        if failed:
            body = "Restored {}/{}. Failed: {}".format(restored, len(vouchers), ", ".join(map(str, failed)))
        else:
            body = "Everything restored"
        send_mail(body, mail_to_notify, "Pending images")

    async def _restore_all(self, vouchers, workers, interval):
        s3 = boto3.client(
            's3',
            region_name=settings.AWS_S3_REGION_NAME,
            config=Config(max_pool_connections=workers),
        )
        semaphore = asyncio.Semaphore(workers)
        in_progress = set()
        failed = []
        storage = VoucherImported._meta.get_field("image").storage
        with tqdm(total=len(vouchers), desc="Restoring vouchers", unit="voucher") as bar:
            def update_postfix():
                bar.set_postfix(in_progress=len(in_progress), failed=len(failed))

            tasks = [
                self._restore_voucher(s3, voucher, semaphore, interval, bar, in_progress, failed, update_postfix, storage)
                for voucher in vouchers
            ]
            results = await asyncio.gather(*tasks)
        return sum(results), failed

    async def _restore_voucher(self, s3, voucher, semaphore, interval, bar, in_progress, failed, update_postfix, storage):
        bucket_name = storage.bucket_name
        image_key = storage.location + "/" + voucher[1]
        try:
            while True:
                async with semaphore:
                    response = await asyncio.to_thread(s3.head_object, Bucket=bucket_name, Key=image_key)
                storage_class = response.get('StorageClass', 'STANDARD')
                restore = response.get('Restore')
                if storage_class not in ARCHIVE_CLASSES:
                    tqdm.write("Voucher {} ({}) skipped: storage class {} is not archived".format(
                        voucher[0], image_key, storage_class))
                    bar.update(1)
                    return False
                if restore and 'ongoing-request="false"' in restore:
                    break
                if restore is None:
                    async with semaphore:
                        try:
                            await asyncio.to_thread(
                                s3.restore_object,
                                Bucket=bucket_name,
                                Key=image_key,
                                RestoreRequest={
                                    'Days': 7,
                                    'GlacierJobParameters': {
                                        'Tier': 'Standard',
                                    }
                                }
                            )
                        except ClientError as e:
                            if e.response['Error']['Code'] != 'RestoreAlreadyInProgress':
                                raise
                in_progress.add(voucher[0])
                update_postfix()
                await asyncio.sleep(interval)

            in_progress.discard(voucher[0])
            async with semaphore:
                await asyncio.to_thread(_process_voucher_in_thread, voucher)
            bar.update(1)
            update_postfix()
            return True
        except Exception as e:
            in_progress.discard(voucher[0])
            failed.append(voucher[0])
            tqdm.write("Voucher {} ({}) failed: {}".format(voucher[0], image_key, e))
            update_postfix()
            return False

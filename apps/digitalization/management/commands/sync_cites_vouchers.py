import celery
from django.core.management.base import BaseCommand
from django.db.models import Q

from apps.catalog.models import Species
from apps.digitalization.models import VoucherCITES, promote_cites_vouchers


class Command(BaseCommand):
    help = "Create the missing CITES vouchers and queue the ones whose public image is not covered"

    def handle(self, *args, **kwargs):
        # Listed first: promoting a voucher already queues its image
        uncovered = list(VoucherCITES.objects.filter(
            Q(image_private_resized_60__isnull=True) | Q(image_private_resized_60="")
        ).exclude(
            Q(image_public__isnull=True) | Q(image_public="")
        ).values_list("pk", flat=True))
        promoted = 0
        for species in Species.objects.filter(cites=True):
            promoted += promote_cites_vouchers(species)
        for voucher_id in uncovered:
            celery.current_app.send_task("etiquette_picture", (voucher_id,))
        self.stdout.write(f"Promoted vouchers: {promoted}. Images queued again: {len(uncovered)}")

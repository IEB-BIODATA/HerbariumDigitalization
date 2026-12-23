# -*- coding: utf-8 -*-
from __future__ import annotations

from datetime import datetime

import celery
import logging
import math

import numpy as np
import pandas as pd
import pytz
from celery.app.task import Task
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.contrib.gis.db import models
from django.contrib.gis.db.models import GeometryField
from django.contrib.gis.geos import GEOSGeometry
from django.core.exceptions import ObjectDoesNotExist
from django.core.files.base import ContentFile, File
from django.db import connection, transaction
from django.db.models import Q
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from django.forms import CharField
from django.utils.translation import gettext_lazy as _
from typing import BinaryIO, Union, Any, Tuple, Callable, Dict, List

from dwca.classes import DataFileType
from dwca.terms import Field

from xml_common.utils import Language

from apps.catalog.models import Species, TAXONOMIC_RANK, RANK_MODELS, get_fuzzy_taxa, TaxonomicModel
from apps.metadata.models import EML, Licence
import dwca.terms as dwc
import dwca.classes as dwc_classes
from intranet.utils import CatalogQuerySet, public_point_within
from .storage_backends import PublicMediaStorage, PrivateMediaStorage, GlacierPrivateMediaStorage, IAPrivateMediaStorage
from .validators import validate_file_size

VOUCHER_STATE = (
    (0, _('No State')),
    (1, _('Found')),
    (2, _('Not Found')),
    (3, _('Borrowed')),
    (4, _('Lost')),
    (5, _('Found And Borrowed')),
    (6, _('In Curatorship')),
    (7, _('Digitalized')),
    (8, _('Pending')),
)

DESIGNATION_TYPES = (
    (0, _('Protected Area')),
    (1, _('Private Conservation')),
    (2, _('Other Designations')),
)

IUCN_CATEGORIES = (
    ('Ia', _('strict nature reserve')),
    ('Ib', _('wilderness area')),
    ('II', _('national park')),
    ('III', _('natural monument or feature')),
    ('IV', _('habitat or species management area')),
    ('V', _('protected landscape or seascape')),
    ('VI', _('protected area with sustainable use of natural resources')),
)

TYPIFICATION = (
    (0, _("Type")),
    (1, _("Holotype")),
    (2, _("Lectotype")),
    (3, _("Isotype")),
    (4, _("Syntype")),
    (5, _("Paratype")),
    (6, _("Neotype")),
    (7, _("Epitype")),
    (8, _("Isolectotype")),
    (9, _("Isoneotype")),
    (10, _("Topotype")),
    (11, _("Iconotype")),
    (12, _("Clastotype")),
    (13, _("Cotype")),
    (14, _("Archeotype")),
    (15, _("Isosyntype")),
)

DCW_SQL = {
    "catalogNumber": "catalog_number",
    "recordNumber": "record_number",
    "recordedBy": "recorded_by",
    "organismRemarks": "organism_remarks",
    "otherCatalogNumbers": "other_catalog_numbers",
    "verbatimElevation": "verbatim_elevation",
    "decimalLatitude": "decimal_latitude",
    "decimalLongitude": "decimal_longitude",
    "georeferencedDate": "georeferenced_date",
    "identifiedBy": "identified_by",
    "dateIdentified": "date_identified",
    "scientificName": "scientific_name",
    "scientificNameSimilarity": "scientific_name_similarity",
    "synonymySimilarity": "synonymy_similarity",
    "similarity": "similarity",
    "associatedSequences": "associated_sequences",
}

HERBARIUM_DWC_FIELDS = [
    dwc.OccurrenceID(0), dwc.DWCReferences(1), dwc.DWCLicense(2), dwc.DWCRightsHolder(3),
    dwc.DWCInstitutionCode(4), dwc.DWCCollectionCode(5), dwc.DWCDatasetName(6), dwc.DWCBasisOfRecord(7),
    dwc.CatalogNumber(8), dwc.RecordNumber(9), dwc.RecordedBy(10), dwc.OccurrenceRemarks(11),
    dwc.OtherCatalogNumbers(12), dwc.IdentifiedBy(13), dwc.VerbatimElevation(14),
    dwc.DecimalLatitude(15), dwc.DecimalLongitude(16), dwc.GeodeticDatum(17),
    dwc.Continent(18), dwc.Country(19), dwc.CountryCode(20), dwc.DWCLocalityTerm(21),
    dwc.GeoreferencedDate(22), dwc.DateIdentified(23), dwc.TypeStatus(24),
    dwc.ScientificName(25), dwc.Kingdom(26), dwc.Family(27), dwc.Genus(28),
    dwc.SpecificEpithet(29), dwc.InfraspecificEpithet(30),
    dwc.TaxonRank(31), dwc.ScientificNameAuthorship(32), dwc.DWCType(33),
    dwc.DWCLanguage(34, two_letter_coding=True), dwc.EventDate(35)
]


class Format(dwc.Field):
    URI = "http://purl.org/dc/elements/1.1/format"
    TYPE = str

    def __init__(self, index: int | str, default: TYPE = None, vocabulary: str = None) -> None:
        super().__init__(index, default, vocabulary)
        return


class AccessURI(dwc.Field):
    URI = "http://rs.tdwg.org/ac/terms/accessURI"
    TYPE = str

    def __init__(self, index: int | str, default: TYPE = None, vocabulary: str = None) -> None:
        super().__init__(index, default, vocabulary)
        return


class AssociatedSpecimenReference(dwc.Field):
    URI = "http://rs.tdwg.org/ac/terms/associatedSpecimenReference"
    TYPE = str

    def __init__(self, index: int | str, default: TYPE = None, vocabulary: str = None) -> None:
        super().__init__(index, default, vocabulary)
        return


class Identifier(dwc.Field):
    URI = "http://purl.org/dc/terms/identifier"
    TYPE = str

    def __init__(self, index: int | str, default: TYPE = None, vocabulary: str = None) -> None:
        super().__init__(index, default, vocabulary)
        return

class Description(dwc.Field):
    URI = "http://purl.org/dc/terms/description"
    TYPE = str

    def __init__(self, index: int | str, default: TYPE = None, vocabulary: str = None) -> None:
        super().__init__(index, default, vocabulary)
        return

class ServiceExpectation(dwc.Field):
    URI = "http://rs.tdwg.org/ac/terms/serviceExpectation"
    TYPE = str

    def __init__(self, index: int | str, default: TYPE = None, vocabulary: str = None) -> None:
        super().__init__(index, default, vocabulary)
        return


class Owner(dwc.Field):
    URI = "http://ns.adobe.com/xap/1.0/rights/Owner"
    TYPE = str

    def __init__(self, index: int | str, default: TYPE = None, vocabulary: str = None) -> None:
        super().__init__(index, default, vocabulary)
        return


class Rights(dwc.Field):
    URI = "http://purl.org/dc/terms/rights"
    TYPE = str

    def __init__(self, index: int | str, default: TYPE = None, vocabulary: str = None) -> None:
        super().__init__(index, default, vocabulary)
        return

class ElementsRights(dwc.Field):
    URI = "http://purl.org/dc/elements/1.1/rights"
    TYPE = str

    def __init__(self, index: int | str, default: TYPE = None, vocabulary: str = None) -> None:
        super().__init__(index, default, vocabulary)
        return


class Creator(dwc.Field):
    URI = "http://purl.org/dc/elements/1.1/creator"
    TYPE = str

    def __init__(self, index: int | str, default: TYPE = None, vocabulary: str = None) -> None:
        super().__init__(index, default, vocabulary)
        return


HERBARIUM_MULTIMEDIA_FIELDS = [
    dwc.DWCType(1), Format(2), AccessURI(3), AssociatedSpecimenReference(4),
    Identifier(5), Description(6), ServiceExpectation(7), Owner(8), Rights(9),
    ElementsRights(10), dwc.DWCRightsHolder(11),
    Creator(12), dwc.DWCLicense(13), dwc.DWCModified(14)
]


class Multimedia(dwc_classes.DataFile):
    URI = "http://rs.gbif.org/terms/1.0/Multimedia"
    def __init__(self, _id: int, files: str, fields: List[Field]):
        super().__init__(
            _id, files, fields,
            dwc_classes.DataFileType.EXTENSION,
            "utf-8", "\n", "\t",
            "", 1
        )
        return


class Herbarium(models.Model):
    name = models.CharField(verbose_name=_("Name"), max_length=300, blank=False, null=False)
    collection_code = models.CharField(verbose_name=_("Collection Code"), max_length=6, blank=False, null=False,
                                       unique=True, help_text=_("No more than %d letters") % 6)
    institution_code = models.CharField(verbose_name=_("Institution Code"), max_length=10, blank=True, null=True,
                                        help_text=_("No more than %d letters") % 10)
    dataset_name = models.CharField(verbose_name=_("Dataset Name"), max_length=10, blank=True, null=True,
                                    help_text=_("No more than %d letters") % 10)
    collection_id = models.URLField(verbose_name="Collection ID", blank=True, null=True)
    institution_id = models.URLField(verbose_name="Institution ID", blank=True, null=True)
    metadata = models.ForeignKey(EML, verbose_name=_("Metadata"), on_delete=models.PROTECT, blank=True, null=True)
    herbarium_type = models.IntegerField(
        verbose_name=_("Type of Herbarium"),
        choices=(
            (0, _("Managed")),
            (1, _("Repatriated")),
        ),
        blank=True, null=True
    )

    class Meta:
        verbose_name = _("Herbarium")
        verbose_name_plural = _("Herbariums")

    def __unicode__(self):
        return self.name

    def __str__(self):
        return "%s " % self.name

    def natural_key(self) -> Tuple[Any, CharField]:
        return self.pk, self.name


class ColorProfileFile(models.Model):
    file = models.FileField(
        verbose_name=_("File"),
        upload_to='uploads/color_profile/',
        validators=[validate_file_size],
        storage=PrivateMediaStorage(),
        blank=False, null=False
    )
    created_at = models.DateTimeField(verbose_name=_("Created at"), blank=True, null=True, editable=False)
    created_by = models.ForeignKey(User, verbose_name=_("Created by"), on_delete=models.PROTECT, blank=True, null=True)

    def __unicode__(self):
        return self.file.name

    def __str__(self):
        return "%s " % self.file.name

    class Meta:
        verbose_name = _("Color Profile File")
        verbose_name_plural = _("Color Profile Files")


class GeneratedPage(models.Model):
    name = models.CharField(verbose_name=_("Name"), max_length=300)
    herbarium = models.ForeignKey(Herbarium, verbose_name=_("Herbarium"), on_delete=models.CASCADE)
    finished = models.BooleanField(verbose_name=_("Finished?"), default=False)
    color_profile = models.ForeignKey(ColorProfileFile, verbose_name=_("Color Profile File"), on_delete=models.SET_NULL, blank=True, null=True)
    created_at = models.DateTimeField(verbose_name=_("Created at"), auto_now_add=True, blank=True, null=True, editable=False)
    created_by = models.ForeignKey(User, verbose_name=_("Created by"), on_delete=models.PROTECT)

    class Meta:
        verbose_name = _("Generated Page")
        verbose_name_plural = _("Generated Pages")

    @property
    def total(self):
        return BiodataCode.objects.filter(page__id=self.pk).count()

    @property
    def stateless_count(self):
        return BiodataCode.objects.filter(page__id=self.pk, voucher_state=0).count()

    @property
    def found_count(self):
        return BiodataCode.objects.filter(page__id=self.pk, voucher_state=1).count()

    @property
    def not_found_count(self):
        return BiodataCode.objects.filter(page__id=self.pk, voucher_state=2).count()

    @property
    def digitalized(self):
        return BiodataCode.objects.filter(
            Q(page__id=self.pk) & (Q(voucher_state=7) | Q(voucher_state=8))
        ).count()

    @property
    def qr_count(self):
        return BiodataCode.objects.filter(
            Q(page__id=self.pk) & Q(qr_generated=True)
        ).count()

    def save(
        self, quantity_pages: int = None, force_insert=False, force_update=False, using=None, update_fields=None
    ):
        if quantity_pages is None:
            quantity_pages = math.ceil(self.qr_count / 35)
        try:
            self.name = "{} páginas - {} códigos - Fecha:{}".format(
                quantity_pages, self.qr_count,
                self.created_at.astimezone(
                    pytz.timezone(settings.TIME_ZONE)
                ).strftime('%d-%m-%Y %H:%M')
            )
        except AttributeError:
            logging.debug(f"Cannot define name for session ({self.pk})")
        return super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields
        )

    def __unicode__(self):
        return self.name

    def __str__(self):
        return "%s " % self.name

    def natural_key(self) -> Tuple[Any, CharField]:
        return self.pk, self.name


class BiodataCode(models.Model):
    herbarium = models.ForeignKey(Herbarium, verbose_name=_("Herbarium"), on_delete=models.CASCADE)
    code = models.CharField(verbose_name=_("Code"), max_length=30, blank=False, null=False, unique=True)
    catalog_number = models.IntegerField(verbose_name=_("Catalog Number"), blank=True, null=True)
    created_at = models.DateTimeField(verbose_name=_("Created at"), blank=True, null=True, editable=False)
    created_by = models.ForeignKey(User, verbose_name=_("Created by"), on_delete=models.PROTECT)
    qr_generated = models.BooleanField(verbose_name=_("Generated QR?"), default=False)
    page = models.ForeignKey(GeneratedPage, verbose_name=_("Page"), on_delete=models.CASCADE, blank=True, null=True)
    voucher_state = models.IntegerField(verbose_name=_("Voucher State"), choices=VOUCHER_STATE, default=0)

    class Meta:
        verbose_name = _("BIODATA Code")
        verbose_name_plural = _("BIODATA Codes")

    def __unicode__(self):
        return self.code

    def __str__(self):
        return "%s " % self.code

    def natural_key(self) -> Tuple[Any, CharField]:
        return self.pk, self.code


class HerbariumMember(models.Model):
    user = models.OneToOneField(User, verbose_name=_("User"), unique=True, on_delete=models.CASCADE)
    herbarium = models.ManyToManyField(Herbarium, verbose_name=_("Herbarium"), blank=False)

    class Meta:
        verbose_name = _('Herbarium')
        verbose_name_plural = _('Herbariums')


class PriorityVouchersFile(models.Model):
    herbarium = models.ForeignKey(Herbarium, verbose_name=_("Herbarium"), on_delete=models.CASCADE, blank=True, null=True)
    file = models.FileField(
        verbose_name=_("File"),
        upload_to='uploads/priority_vouchers/',
        validators=[validate_file_size],
        storage=PrivateMediaStorage(),
        blank=False, null=False
    )
    created_at = models.DateTimeField(verbose_name=_("Created at"), blank=True, null=True, editable=False)
    created_by = models.ForeignKey(User,verbose_name=_("Created by"),  on_delete=models.PROTECT, blank=True, null=True)

    class Meta:
        verbose_name = _("Priority Vouchers File")
        verbose_name_plural = _("Priority Vouchers Files")

    def __unicode__(self):
        return self.file.name

    def __str__(self):
        return "%s " % self.file.name


class VoucherImportedQuerySet(CatalogQuerySet):

    def filter_query(self, **parameters: Dict[str, List[str]]) -> CatalogQuerySet:
        query = Q()
        for query_key, parameter in parameters.items():
            query &= Q(**{f"scientific_name__{query_key}__in": parameter})
        queryset = self.filter(query).distinct()
        logging.debug(f"Voucher Imported: {query} and got {queryset}")
        return queryset

    def filter_taxonomy(self, **parameters: Dict[str: List[str]]) -> CatalogQuerySet:
        query = Q()
        for taxonomic_rank, parameter in parameters.items():
            rank_index = TAXONOMIC_RANK.index(taxonomic_rank)
            query_name = "__".join(list(reversed(TAXONOMIC_RANK))[0:-rank_index]).replace(
                "species", "scientific_name"
            )
            clean_parameters = list()
            for par in parameter:
                if par.isdigit():
                    clean_parameters.append(RANK_MODELS[taxonomic_rank].objects.get(unique_taxon_id=par).pk)
                else:
                    clean_parameters.append(get_fuzzy_taxa(taxonomic_rank, par))
            query &= Q(**{f"{query_name}__in": clean_parameters})
        queryset = self.filter(query).distinct()
        logging.debug(f"Voucher Imported: {query} and got {queryset}")
        return queryset

    def filter_geometry(self, geometries: List[str]) -> CatalogQuerySet:
        queryset = self
        for geometry in geometries:
            queryset = self.filter(
                pk__in=Voucher.objects.filter(public_point_within("", geometry)).values("pk")
            ).distinct()
        logging.debug(f"Voucher Imported: geometry and got {queryset}")
        return queryset

    def search(self, text: str) -> CatalogQuerySet:
        return self.filter(scientific_name__scientific_name__icontains=text)

    def get_dwc_data(self, logger: logging.Logger = logging.getLogger(__name__), task: Task = None) -> pd.DataFrame:
        vouchers = self.all()
        if task is not None:
            task.update_state(
                state='PROGRESS',
                meta={
                    'step': 0,
                    'total': self.count(),
                    'logs': logger[0].get_logs()
                }
            )
        rows = list()
        for i, obj in enumerate(vouchers):
            if task is not None:
                task.update_state(state='PROGRESS', meta={
                    'step': i,
                    'total': self.count(),
                    'logs': logger[0].get_logs()
                })
            rows.append(
                [
                    obj.biodata_code.code,
                    f"https://herbariodigital.cl/{obj.id}/",
                    obj.herbarium.metadata.dataset.licensed.first().link,
                    obj.herbarium.name,
                    obj.herbarium.institution_code,
                    obj.herbarium.collection_code,
                    obj.herbarium.name,
                    "PreservedSpecimen",
                    str(obj.catalog_number),
                    obj.record_number,
                    [obj.recorded_by],
                    obj.get_organism_remarks(),
                    [obj.other_catalog_numbers],
                    [obj.identified_by],
                    str(obj.verbatim_elevation),
                    obj.get_decimal_latitude(),
                    obj.get_decimal_longitude(),
                    "WGS84",
                    "Sudamérica",
                    "Chile",
                    "CL",
                    obj.get_locality(),
                    None if obj.georeferenced_date is None else datetime.combine(obj.georeferenced_date, datetime.min.time()),
                    None if obj.date_identified is None else datetime(year=obj.date_identified, month=1, day=1),
                    [type_status.get_type_display() for type_status in obj.typestatus_set.all()],
                    obj.scientific_name.scientific_name_full,
                    obj.scientific_name.kingdom.name,
                    obj.scientific_name.family.name,
                    obj.scientific_name.genus.name,
                    obj.scientific_name.specific_epithet,
                    obj.scientific_name.infraspecific_epithet,
                    obj.scientific_name.taxon_rank.name_en,
                    obj.scientific_name.authorship,
                    "PhysicalObject",
                    Language.SPA,
                    None if obj.georeferenced_date is None else datetime.combine(obj.georeferenced_date, datetime.min.time()),
                ]
            )
        return pd.DataFrame(rows, columns=[field.name for field in HERBARIUM_DWC_FIELDS])



class Voucher(models.Model):
    herbarium = models.ForeignKey(Herbarium, verbose_name=_("Herbarium"), on_delete=models.CASCADE,
                                  blank=True, null=True)
    other_catalog_numbers = models.CharField(verbose_name=_("Other Catalog Numbers"), max_length=13,
                                             blank=True, null=True)
    catalog_number = models.IntegerField(verbose_name=_("Catalog Number"), blank=True, null=True)
    recorded_by = models.CharField(verbose_name=_("Recorded by"), max_length=300, blank=True, null=True)
    record_number = models.CharField(verbose_name=_("Record Number"), max_length=20, blank=True, null=True)
    organism_remarks = models.CharField(verbose_name=_("Observations"), max_length=300, blank=True, null=True)
    scientific_name = models.ForeignKey(Species, verbose_name=_("Species"), on_delete=models.PROTECT, blank=True,
                                        null=True)
    locality = models.CharField(verbose_name=_("Locality"), max_length=300, blank=True, null=True)
    verbatim_elevation = models.IntegerField(verbose_name=_("Altitude"), blank=True, null=True)
    georeferenced_date = models.DateField(verbose_name=_("Georeferenced Date"), blank=True, null=True)
    decimal_latitude = models.FloatField(verbose_name=_("Latitude"), blank=True, null=True)
    decimal_longitude = models.FloatField(verbose_name=_("Longitude"), blank=True, null=True)
    identified_by = models.CharField(verbose_name=_("Identified by"), max_length=100, blank=True, null=True)
    date_identified = models.IntegerField(verbose_name=_("Date Identified"), max_length=100, blank=True, null=True)
    iiif = models.CharField(verbose_name=_("IIIF"), max_length=100, blank=True, null=True)
    image_resized_10 = models.ImageField(verbose_name=_("%d Times Smaller Public Image Scale") % 10,
                                         storage=PublicMediaStorage(), blank=True, null=True)
    point = models.PointField(verbose_name=_("Point"), null=True, blank=True, )

    associated_sequences = models.URLField(null=True, blank=True, verbose_name=_("Associated Sequences"))

    objects = VoucherImportedQuerySet.as_manager()

    class Meta:
        verbose_name = _("Voucher")
        verbose_name_plural = _("Vouchers")

    @staticmethod
    def public_point(point):
        integer = int(point)
        min_grade = point - integer
        minimum = min_grade * 60
        min_round = round(minimum) - 1
        public_point = integer + min_round / 60
        return public_point

    def get_cites(self) -> VoucherCITES | None:
        try:
            return self.voucherimported.vouchercites
        except ObjectDoesNotExist:
            return None

    def get_decimal_latitude(self):
        cites = self.get_cites()
        return self.decimal_latitude if cites is None else cites.decimal_latitude_public

    def get_decimal_longitude(self):
        cites = self.get_cites()
        return self.decimal_longitude if cites is None else cites.decimal_longitude_public

    def get_point(self):
        cites = self.get_cites()
        return self.point if cites is None else cites.point_public

    def get_locality(self):
        return self.locality if self.get_cites() is None else None

    def get_organism_remarks(self):
        return self.organism_remarks if self.get_cites() is None else None


class VoucherImported(Voucher):
    vouchers_file = models.ForeignKey(PriorityVouchersFile, verbose_name=_("Priority Vouchers File"),
                                      on_delete=models.CASCADE, blank=True, null=True)
    biodata_code = models.ForeignKey(BiodataCode, verbose_name=_("BIODATA Code"), on_delete=models.CASCADE,
                                     blank=True, null=True)
    image = models.ImageField(verbose_name=_("Image"), storage=GlacierPrivateMediaStorage(), blank=True, null=True)
    image_public = models.ImageField(verbose_name=_("Public Image"), storage=PublicMediaStorage(), blank=True,
                                     null=True)
    image_resized_60 = models.ImageField(verbose_name=_("%d Times Smaller Public Image Scale") % 60,
                                                storage=PublicMediaStorage(), blank=True, null=True)
    image_raw = models.ImageField(verbose_name=_("Raw Image"), storage=GlacierPrivateMediaStorage(), blank=True,
                                  null=True)
    priority = models.IntegerField(verbose_name=_("Priority"), blank=True, null=True, default=3)
    processed = models.BooleanField(verbose_name=_("Processed"), default=False)

    def get_cites(self) -> VoucherCITES | None:
        try:
            return self.vouchercites
        except ObjectDoesNotExist:
            return None

    def generate_etiquette(self):
        if self.biodata_code.voucher_state == 7:
            logging.debug("Regenerating public image ({})".format(self.pk))
            self.biodata_code.voucher_state = 8
            self.biodata_code.save()
            self.save()
            #celery.current_app.send_task('etiquette_picture', (self.pk,))
            return
        else:
            logging.debug("Voucher not digitalized, skipping ({})".format(self.pk))
            return

    def image_voucher_thumb_url(self):
        if self.image_resized_10:
            return self.image_resized_10.url
        else:
            return '#'

    def image_voucher_url(self):
        if self.image_resized_60:
            return self.image_resized_60.url
        else:
            return '#'

    def image_voucher_jpg_raw_url(self):
        if self.image_public:
            return self.image_public.url
        else:
            return '#'

    def image_voucher_cr3_raw_url(self):
        if self.image_raw:
            return self.image_raw.url
        else:
            return '#'

    def image_voucher_jpg_raw_url_public(self):
        if self.image_public:
            return self.image_public.url
        else:
            return '#'

    def upload_raw_image(self, image: Union[File, BinaryIO], temporal_tier: bool = False):
        self.__upload_image__(image, ".CR3", "image_raw", temporal_tier=temporal_tier)
        self.biodata_code.voucher_state = 8
        self.biodata_code.save()
        self.save()
        return

    def upload_image(self, image: Union[File, BinaryIO], public: bool = False):
        add_public = "_public" if public else ""
        self.__upload_image__(image, f"{add_public}.jpg", f"image{add_public}")
        self.save()
        return

    def upload_scaled_image(self, image: Union[File, BinaryIO], scale: int):
        self.__upload_image__(image, f"_resized_{scale}.jpg", f"image_resized_{scale}")
        self.save()
        return

    def __upload_image__(self, image: Union[File, BinaryIO], file_info: str, image_variable: str, temporal_tier: bool = False):
        image_content = ContentFile(image.read())
        image_name = "{}_{}_{:07}{}".format(
            self.herbarium.institution_code,
            self.herbarium.collection_code,
            self.catalog_number,
            file_info
        )
        logging.info("Voucher {}: Saving {} with name {}".format(
            self.pk, image_variable, image_name
        ))
        if temporal_tier:
            file_field = PrivateMediaStorage().save(image_name, image_content)
        else:
            file_field = getattr(self, image_variable).storage.save(image_name, image_content)
        setattr(self, image_variable, file_field)
        return

    def save(
        self,
        *,
        force_insert = False,
        force_update = False,
        using = None,
        update_fields = None,
    ):
        if not force_insert and not force_update and self.image_public:
            self.iiif = f"{settings.CANTALOUPE_HOST}/iiif/2/{self.image_public.name}/info.json"
        return super(VoucherImported, self).save()

    @staticmethod
    def from_pandas_row(
            row: pd.Series,
            priority_file: PriorityVouchersFile,
            species: Species = None,
            biodata_code: BiodataCode = None,
            logger: logging.Logger = None
    ) -> VoucherImported:
        if species is None:
            species = Species.objects.filter(scientific_name_db=row["scientific_name"].upper().strip()).first()
        if biodata_code is None:
            biodata_code = BiodataCode.objects.filter(
                code="{}:{}:{:07d}".format(
                    priority_file.herbarium.institution_code,
                    priority_file.herbarium.collection_code,
                    row['catalog_number']
                )).first()
        if logger is None:
            logger = logging.getLogger(__name__)

        def __validate_attribute__(_row_: pd.Series, _column_: str, _validator_: Callable[[Any], Any]) -> Any:
            if _column_ in _row_.keys():
                try:
                    return _validator_(_row_[_column_])
                except Exception as e:
                    logger.warning(f"Error ({e}) retrieving '{_column_}' from data", exc_info=True)
                    return None
            else:
                logger.warning(f"'{_column_}' not in data")
                return None

        georeferenced_date = pd.to_datetime(
            row['georeferenced_date'],
            format='%Y%m%d', utc=True
        )

        point = None

        if row['decimal_latitude'] and row['decimal_longitude']:
            point = GEOSGeometry(
                f"POINT({row['decimal_longitude']} {row['decimal_latitude']})",
                srid=4326
            )

        voucher_model = VoucherCITES if species is not None and species.cites else VoucherImported
        return voucher_model(
            vouchers_file=priority_file,
            biodata_code=biodata_code,
            herbarium=priority_file.herbarium,
            other_catalog_numbers=row['other_catalog_numbers'],
            catalog_number=row['catalog_number'],
            recorded_by=row['recorded_by'],
            record_number=row['record_number'],
            organism_remarks=__validate_attribute__(row, "organism_remarks", lambda x: x),
            scientific_name=species,
            locality=row['locality'],
            verbatim_elevation=__validate_attribute__(row, "verbatim_elevation", lambda x: int(x)),
            georeferenced_date=None if pd.isnull(georeferenced_date) else georeferenced_date,
            decimal_latitude=__validate_attribute__(
                row, "decimal_latitude",
                lambda x: None if np.isnan(x) else float(x)
            ),
            decimal_longitude=__validate_attribute__(
                row, "decimal_longitude",
                lambda x: None if np.isnan(x) else float(x)
            ),
            identified_by=__validate_attribute__(row, "identified_by", lambda x: x),
            date_identified=__validate_attribute__(row, "date_identified", lambda x: x),
            point=point,
            priority=1 if "priority" not in row.keys() else row["priority"]
        )


class VoucherRepatriated(Voucher):
    verbatim_scientific_name = models.CharField(verbose_name=_("Verbatim Scientific Name"), max_length=300, blank=True, null=True)
    rejected = models.BooleanField(verbose_name=_("Rejected"), default=False)


class VoucherCITES(VoucherImported):
    decimal_latitude_public = models.FloatField(verbose_name=_("Public Latitude"), blank=True, null=True)
    decimal_longitude_public = models.FloatField(verbose_name=_("Public Longitude"), blank=True, null=True)
    point_public = models.PointField(verbose_name=_("Public Point"), null=True, blank=True, )
    image_private_resized_10 = models.ImageField(verbose_name=_("%d Times Smaller Private Image Scale") % 10,
                                                 storage=IAPrivateMediaStorage(), blank=True, null=True)
    image_private_resized_60 = models.ImageField(verbose_name=_("%d Times Smaller Private Image Scale") % 60,
                                                 storage=IAPrivateMediaStorage(), blank=True, null=True)

    def get_cites(self) -> VoucherCITES:
        return self

    def set_public_coordinates(self) -> None:
        latitude, longitude = self.decimal_latitude, self.decimal_longitude
        if latitude is None or longitude is None or math.isnan(latitude) or math.isnan(longitude):
            self.decimal_latitude_public = None
            self.decimal_longitude_public = None
            self.point_public = None
            return
        self.decimal_latitude_public = self.public_point(latitude)
        self.decimal_longitude_public = self.public_point(longitude)
        self.point_public = GEOSGeometry(
            f"POINT({self.decimal_longitude_public} {self.decimal_latitude_public})",
            srid=4326
        )

    def save(self, **kwargs):
        self.set_public_coordinates()
        return super().save(**kwargs)

    def upload_private_scaled_image(self, image: Union[File, BinaryIO], scale: int):
        self.__upload_image__(image, f"_private_resized_{scale}.jpg", f"image_private_resized_{scale}")
        self.save()
        return

    @classmethod
    def sync(cls, voucher: VoucherImported) -> None:
        """
        Create the CITES record of an existing voucher, or refresh its public coordinates.
        """
        cites = cls.objects.filter(pk=voucher.pk).first()
        is_new = cites is None
        if is_new:
            cites = cls(voucherimported_ptr=voucher)
        cites.decimal_latitude = voucher.decimal_latitude
        cites.decimal_longitude = voucher.decimal_longitude
        cites.set_public_coordinates()
        # raw=True writes only the child table; save() would overwrite the parent columns
        cites.save_base(raw=True, force_insert=is_new)
        if is_new and voucher.image_public:
            voucher_id = voucher.pk
            transaction.on_commit(
                lambda: celery.current_app.send_task('etiquette_picture', (voucher_id,)),
                robust=True
            )
        return


def promote_cites_vouchers(species: Species) -> int:
    if not species.cites:
        return 0
    pending = VoucherImported.objects.filter(scientific_name=species, vouchercites__isnull=True)
    with transaction.atomic():
        for voucher in pending:
            VoucherCITES.sync(voucher)
    return len(pending)


class TypeStatus(models.Model):
    type = models.IntegerField(choices=TYPIFICATION, verbose_name=_("Type"), blank=False, null=False)
    taxon_content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    taxon_id = models.PositiveIntegerField()
    attached = GenericForeignKey("taxon_content_type", "taxon_id")
    specimen = models.ForeignKey(Voucher, on_delete=models.CASCADE, verbose_name=_("Specimen"))

    @property
    def attached_taxon(self) -> TaxonomicModel | None:
        try:
            return self.taxon_content_type.model_class().objects.get(unique_taxon_id=self.taxon_id)
        except ObjectDoesNotExist:
            return None


class GalleryImage(models.Model):
    scientific_name = models.ForeignKey(Species, verbose_name=_("Species"), on_delete=models.CASCADE)
    image = models.ImageField(verbose_name=_("Image"), upload_to="gallery", storage=PublicMediaStorage())
    thumbnail = models.ImageField(verbose_name=_("Thumbnail"), upload_to="gallery", storage=PublicMediaStorage(), null=True)
    aspect_ratio = models.FloatField(verbose_name=_("Aspect Ratio"), null=True, blank=True)
    specimen = models.ForeignKey(BiodataCode, verbose_name=_("Specimen"), on_delete=models.SET_NULL, blank=True, null=True)
    taken_by = models.CharField(verbose_name=_("Taken by"), max_length=300, blank=True, null=True)
    licence = models.ForeignKey(
        Licence,
        verbose_name=_("Licence"),
        on_delete=models.SET_NULL,
        null=True,
        #default=Licence.objects.filter(id=1).first().pk
    )
    upload_by = models.ForeignKey(User, verbose_name=_("Upload by"), on_delete=models.PROTECT, default=1, editable=False)
    upload_at = models.DateTimeField(verbose_name=_("Upload at"), auto_now_add=True, blank=True, null=True, editable=False)

    def generate_thumbnail(self) -> None:
        celery.current_app.send_task('generate_thumbnail', (self.pk,))
        return


class BannerImage(models.Model):
    species = models.OneToOneField(Species, verbose_name=_("Species"), on_delete=models.CASCADE)
    banner = models.ImageField(verbose_name=_("Banner"), upload_to="banners", storage=PublicMediaStorage())
    image = models.ForeignKey(Voucher, verbose_name=_("Image"), on_delete=models.CASCADE)
    updated_at = models.DateTimeField(verbose_name=_("Updated at"), auto_now=True)


class Area(models.Model):
    name = models.CharField(verbose_name=_("Name"), max_length=300, null=True)
    geometry = GeometryField(verbose_name=_("Geometry"), dim=2)
    created_at = models.DateTimeField(verbose_name=_("Created at"), auto_now=True, blank=True, null=True,
                                      editable=False)
    created_by = models.ForeignKey(User, verbose_name=_("Created by"), on_delete=models.PROTECT, blank=True, null=True)
    updated_at = models.DateTimeField(verbose_name=_("Updated at"), auto_now=True)

    class Meta:
        verbose_name = _("Area")
        verbose_name_plural = _("Areas")


class ProtectedArea(Area):
    mma_code = models.CharField(verbose_name=_("MMA Code"), max_length=100, null=True)
    designation_type = models.IntegerField(verbose_name=_("Designation Type"), choices=DESIGNATION_TYPES, default=0)
    category = models.CharField(verbose_name=_("Category"), max_length=100, null=True)
    iucn_management_category = models.CharField(verbose_name=_("IUCN Management Category"), max_length=5,
                                                choices=IUCN_CATEGORIES, null=True)

    class Meta:
        verbose_name = _("Protected Area")
        verbose_name_plural = _("Protected Areas")


class TemporalArea(Area):
    access = models.IntegerField(verbose_name=_("Access"), default=0)

    class Meta:
        verbose_name = _("Temporal Area")
        verbose_name_plural = _("Temporal Areas")


class PostprocessingLog(models.Model):
    date = models.DateTimeField(verbose_name=_("Date"))
    file = models.FileField(
        verbose_name=_("File"),
        upload_to='logs/',
        storage=PrivateMediaStorage(),
        blank=False, null=False
    )
    found_images = models.IntegerField(verbose_name=_("Found Images"), default=0, blank=False, null=False)
    processed_images = models.IntegerField(verbose_name=_("Processed Images"), default=0, blank=False, null=False)
    failed_images = models.IntegerField(verbose_name=_("Failed Images"), default=0, blank=False, null=False)
    created_by = models.ForeignKey(
        User, verbose_name=_("Created by"), on_delete=models.PROTECT, blank=False, null=False
    )
    scheduled = models.BooleanField(verbose_name=_("Scheduled"), blank=False, null=False)

    class Meta:
        verbose_name = _("Postprocessing Log")
        verbose_name_plural = _("Postprocessing Logs")


@receiver(post_delete, sender=PriorityVouchersFile)
def auto_delete_file_on_delete_PriorityVouchersFile(sender, instance, **kwargs):
    if instance.file:
        instance.file.delete(save=False)


@receiver(post_delete, sender=ColorProfileFile)
def auto_delete_file_on_delete_ColorProfileFile(sender, instance, **kwargs):
    if instance.file:
        instance.file.delete(save=False)


@receiver(post_save, sender=Species)
def promote_vouchers_on_species_save(sender, instance, raw=False, **kwargs):
    if not raw:
        promote_cites_vouchers(instance)


@receiver(pre_save, sender=Voucher)
def pre_save_image(sender, instance, *args, **kwargs):
    """ instance old image file will delete from os """
    try:
        old_image = instance.__class__.objects.get().image.path
        old_image_resized_10 = instance.__class__.objects.get().image_resized_10.path
        old_image_resized_60 = instance.__class__.objects.get().image_resized_60.path
        old_image_public = instance.__class__.objects.get().image_public.path
        old_image_public_resized_10 = instance.__class__.objects.get().image_public_resized_10.path
        old_image_public_resized_60 = instance.__class__.objects.get().image_public_resized_60.path
        old_image_raw = instance.__class__.objects.get().image_raw.path
        try:
            new_image = instance.image.path
            new_image_resized_10 = instance.image_resized_10.path
            new_image_resized_60 = instance.image_resized_60.path
            new_image_public = instance.image_public.path
            new_image_public_resized_10 = instance.image_public_resized_10.path
            new_image_public_resized_60 = instance.image_public_resized_60.path
            new_image_raw = instance.image_raw.path
        except:
            new_image = None
        if new_image != old_image:
            import os
            if os.path.exists(old_image):
                os.remove(old_image)
        if new_image_resized_10 != old_image_resized_10:
            import os
            if os.path.exists(old_image_resized_10):
                os.remove(old_image_resized_10)
        if new_image_resized_60 != old_image_resized_60:
            import os
            if os.path.exists(old_image_resized_60):
                os.remove(old_image_resized_60)
        if new_image_public != old_image_public:
            import os
            if os.path.exists(old_image_public):
                os.remove(old_image_public)
        if new_image_public_resized_10 != old_image_public_resized_10:
            import os
            if os.path.exists(old_image_public_resized_10):
                os.remove(old_image_public_resized_10)
        if new_image_public_resized_60 != old_image_public_resized_60:
            import os
            if os.path.exists(old_image_public_resized_60):
                os.remove(old_image_public_resized_60)
        if new_image_raw != old_image_raw:
            import os
            if os.path.exists(old_image_raw):
                os.remove(old_image_raw)
    except:
        pass


class VouchersView(models.Model):
    """
    CREATE MATERIALIZED VIEW vouchers_view AS
    SELECT v.id,
           voucherfile.file,
           biodatacode.code,
           biodatacode.voucher_state,
           herbarium.collection_code,
           v.other_catalog_numbers,
           v.catalog_number,
           v.recorded_by,
           v.record_number,
           v.organism_remarks,
           species.scientific_name,
           v.locality,
           v.verbatim_elevation,
           v.georeferenced_date,
           v.decimal_latitude,
           v.decimal_longitude,
           v.identified_by,
           v.date_identified,
           c.decimal_latitude_public,
           c.decimal_longitude_public,
           voucher.priority
    FROM digitalization_voucherimported voucher
         JOIN digitalization_voucher v ON v.id = voucher.voucher_ptr_id
         JOIN digitalization_herbarium herbarium ON v.herbarium_id = herbarium.id
         JOIN digitalization_priorityvouchersfile voucherfile ON voucher.vouchers_file_id = voucherfile.id
         JOIN digitalization_biodatacode biodatacode ON voucher.biodata_code_id = biodatacode.id
         JOIN catalog_species species ON v.scientific_name_id = species.id
         LEFT JOIN digitalization_vouchercites c ON c.voucherimported_ptr_id = v.id;

    CREATE UNIQUE INDEX vouchers_view_id_idx
        ON vouchers_view (id);
    """
    id = models.IntegerField(primary_key=True, blank=False, null=False, help_text="")
    file = models.CharField(max_length=300, blank=True, null=True)
    code = models.CharField(max_length=300, blank=True, null=True)
    voucher_state = models.CharField(max_length=300, blank=True, null=True)
    collection_code = models.CharField(max_length=300, blank=True, null=True)
    other_catalog_numbers = models.CharField(max_length=13, blank=True, null=True)
    catalog_number = models.IntegerField(blank=True, null=True)
    recorded_by = models.CharField(max_length=300, blank=True, null=True)
    record_number = models.CharField(max_length=20, blank=True, null=True)
    organism_remarks = models.CharField(max_length=300, blank=True, null=True)
    scientific_name = models.CharField(max_length=300, blank=True, null=True)
    locality = models.CharField(max_length=300, blank=True, null=True)
    verbatim_elevation = models.IntegerField(blank=True, null=True)
    georeferenced_date = models.DateTimeField(blank=True, null=True)
    decimal_latitude = models.FloatField(blank=True, null=True)
    decimal_longitude = models.FloatField(blank=True, null=True)
    identified_by = models.CharField(max_length=100, blank=True, null=True)
    date_identified = models.CharField(max_length=100, blank=True, null=True)
    decimal_latitude_public = models.FloatField(blank=True, null=True)
    decimal_longitude_public = models.FloatField(blank=True, null=True)
    priority = models.IntegerField(blank=True, null=True, default=3)

    @classmethod
    def refresh_view(cl):
        with connection.cursor() as cursor:
            cursor.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY vouchers_view")

    class Meta:
        managed = False
        db_table = 'vouchers_view'

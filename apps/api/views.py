import logging
import os
from collections import OrderedDict
from typing import Dict, List
from urllib.parse import urlparse, parse_qs, urlencode

from django.conf import settings
from django.core.paginator import InvalidPage
from django.db.models import Q, ExpressionWrapper, F, FloatField, Value, Count, QuerySet
from django.db.models.functions import Length
from django.http import HttpRequest, HttpResponse, JsonResponse, HttpResponseBadRequest
from django.shortcuts import redirect, get_object_or_404
from django.utils.translation import get_language, activate
from drf_multiple_model.views import FlatMultipleModelAPIView, ObjectMultipleModelAPIView
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, OpenApiParameter, OpenApiResponse
from rest_framework import exceptions
from rest_framework.generics import ListAPIView, RetrieveAPIView
from rest_framework.pagination import PageNumberPagination, LimitOffsetPagination
from rest_framework.renderers import JSONRenderer
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.utils.urls import replace_query_param
from rest_framework.views import APIView

from apps.catalog.models import Species, Synonymy, Family, Division, ClassName, Order, Status, Genus, \
    Region, ConservationStatus, PlantHabit, EnvironmentalHabit, Cycle, FinderView, CommonName, Kingdom, \
    SynonymyQuerySet, \
    SpeciesQuerySet, TaxonomicQuerySet, DownloadSearchRegistration, FORMAT_CHOICES
from apps.datavis.models import DataVisualization
from apps.digitalization.models import VoucherImported, BannerImage, Voucher, VoucherRepatriated, TYPIFICATION
from intranet.utils import get_geometry_post
from .serializers import SpeciesFinderSerializer, \
    SynonymyFinderSerializer, DivisionSerializer, ClassSerializer, OrderSerializer, \
    FamilySerializer, DistributionSerializer, \
    FinderSerializer, GenusSerializer, CommonNameSerializer, \
    SpeciesDetailsSerializer, SynonymyDetailsSerializer, SpecimenDetailSerializer, SpecimenFinderSerializer, \
    RegionDetailsSerializer, MinimumSerializer, TypificationSerializer
from .tasks import request_download
from .utils import filter_query_set, OpenAPIKingdom, OpenAPIClass, OpenAPIOrder, OpenAPIFamily, OpenAPIGenus, \
    OpenAPISpecies, OpenAPIPlantHabit, OpenAPIEnvHabit, OpenAPIStatus, OpenAPICycle, OpenAPIRegion, OpenAPIConservation, \
    OpenAPICommonName, OpenAPISearch, OpenAPIDivision, OpenAPIHerbarium, OpenApiPaginated, OpenAPISpeciesFilter, \
    OpenAPILang, filter_by_geo, OpenAPIArea, OpenAPIGeometry, OpenAPITypification, exclude_deleted
from ..catalog.serializers import PlantHabitSerializer, EnvHabitSerializer, StatusSerializer, CycleSerializer, \
    RegionSerializer, ConservationStatusSerializer
from ..datavis.serializers import DataVisualizationSerializer
from ..catalog.utils import get_children
from ..digitalization.utils import register_temporal_geometry
from ..home.models import Alert 

TAXONOMIC_MODEL = {
    "species": Species,
    "synonymy": Synonymy,
}

FINDER_TAXONOMIC_MODEL = {
    "species": Species,
    "synonymy": Synonymy,
    "kingdom": Kingdom,
    "division": Division,
    "class": ClassName,
    "order": Order,
    "family": Family,
    "genus": Genus,
}

TAXONOMIC_SERIALIZER = {
    "species": SpeciesDetailsSerializer,
    "synonymy": SynonymyDetailsSerializer,
}


def index(request: HttpRequest) -> HttpResponse:
    return redirect("swagger-ui")


class InfoApi(APIView):
    """
    A view that returns the count of active images.
    """
    renderer_classes = (JSONRenderer,)

    @extend_schema(
        responses={
            ('200', 'application/json'): OpenApiResponse(
                description='Digitalized specimens in the herbarium and the amount of species with images',
            ),
        }
    )
    def get(self, request, format=None):
        default_language = get_language()
        lang = request.query_params.get("lang", default_language)
        activate(lang)
        images_count = VoucherImported.objects.all().filter(
            image_public_resized_10__isnull=False,
            image_public_resized_10__gt=''
        ).count() + VoucherRepatriated.objects.all().count()
        species_count = Species.objects.filter(
            voucher__image_public_resized_10__isnull=False,
            voucher__image_public_resized_10__gt=''
        ).distinct().count()
        content = {
            'images': images_count,
            'species': species_count,
            'alerts': [
                {
                    "message": alert.message,
                    "created_at": alert.created_at
                } for alert in Alert.objects.filter(active=True)
            ]
        }
        return Response(content)


class CustomPagination(PageNumberPagination):
    def paginate_queryset(self, queryset, request, view=None):
        if request.query_params.get('paginated', 'true').lower() == 'false':
            return None
        else:
            return super().paginate_queryset(queryset, request, view)


class FlatMultipleModelCustomPagination(LimitOffsetPagination):
    """
    Subclass of Pagination to be used with FlatMultipleModelAPIView as Page Paginator.
    """
    default_limit = settings.REST_FRAMEWORK.get('PAGE_SIZE', 20)
    overall_total = 0

    def paginate_queryset(self, queryset: QuerySet, request: Request, view=None) -> List | None:
        """
        Paginate queryset as PageNumberPagination does, but compatible with FlatMultipleModelAPIView.

        Parameters
        ----------
        queryset : QuerySet
            Result of the query to be paginated.
        request : Request
            Django Rest Framework request.
        view : APIView
            Optional view object.

        Returns
        -------
        List
            A list of the result within the page.
        """
        if request.query_params.get('paginated', 'true').lower() == 'false':
            return None
        else:
            ordered_result = sorted(getattr(request, 'ordered_result', list()), key=lambda x: x[0])
            page_number = int(request.query_params.get("page", 1))
            current = ordered_result[(page_number - 1) * self.default_limit:page_number * self.default_limit]
            current_species = list(filter(lambda x: x[2] == "species", current))
            species = len(current_species)
            current_synonyms = list(filter(lambda x: x[2] == "synonymy", current))
            synonyms = len(current_synonyms)
            if isinstance(queryset, SpeciesQuerySet):
                def get_limit(*args, **kwargs):
                    return species
                def get_offset(*args, **kwargs):
                    try:
                        return current_species[0][1]
                    except IndexError:
                        return 0
            elif isinstance(queryset, SynonymyQuerySet):
                def get_limit(*args, **kwargs):
                    return synonyms
                def get_offset(*args, **kwargs):
                    try:
                        return current_synonyms[0][1]
                    except IndexError:
                        return 0
            else:
                raise RuntimeError("Unknown queryset type")
            self.get_limit = get_limit
            self.get_offset = get_offset
            logging.debug(f"Paginating {type(queryset)} with limit: {self.get_limit()} / offset: {self.get_offset()}")
            try:
                result = super().paginate_queryset(queryset, request, view)
            except InvalidPage:
                result = None
            self.overall_total += self.count
            return result

    def format_response(self, data: Dict) -> Dict:
        """
        Format response to include the total number of results.
        """
        return OrderedDict([
            ('overall_total', self.overall_total),
            ('next', self.get_next_link()),
            ('previous', self.get_previous_link()),
            ('results', data)
        ])

    def get_next_link(self) -> str | None:
        """
        Get the next link for the pagination.
        """
        if self.offset + self.limit >= self.count:
            return None
        url = self.request.build_absolute_uri()
        page_number = int(self.request.query_params.get("page", 1))
        return replace_query_param(url, "page", page_number + 1)

    def get_previous_link(self) -> str | None:
        """
        Get the previous link for the pagination.
        """
        if self.offset <= 0:
            return None
        url = self.request.build_absolute_uri()
        page_number = int(self.request.query_params.get("page", 1))
        return replace_query_param(url, "page", page_number - 1)


class BadRequestError(exceptions.APIException):
    status_code = 400
    default_detail = "Bad Request"


class QueryList(ListAPIView):
    pagination_class = CustomPagination

    def get_queryset(self):
        logging.info(f"Getting {self.queryset.model._meta.model_name}: {self.request.get_full_path()}")
        return filter_query_set(super().get_queryset(), self.request.query_params)

    def get_serializer_class(self):
        return super().get_serializer_class()

    @extend_schema(parameters=[
        OpenAPIKingdom(), OpenAPIDivision(), OpenAPIClass(), OpenAPIOrder(),
        OpenAPIFamily(), OpenAPIGenus(), OpenAPISpecies(),
        OpenAPIPlantHabit(), OpenAPIEnvHabit(), OpenAPIStatus(), OpenAPICycle(),
        OpenAPIRegion(), OpenAPIConservation(), OpenAPICommonName(), OpenAPISearch(),
        OpenApiPaginated(), OpenAPILang(),
    ])
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class DivisionList(QueryList):
    """
    Gets all available divisions in the catalogue
    """
    serializer_class = DivisionSerializer
    queryset = Division.objects.all()


class ClassList(QueryList):
    """
    Gets all available classes in the catalogue
    """
    serializer_class = ClassSerializer
    queryset = ClassName.objects.all()


class OrderList(QueryList):
    """
    Gets all available orders in the catalogue
    """
    serializer_class = OrderSerializer
    queryset = Order.objects.all()


class FamilyList(QueryList):
    """
    Gets all available families in the catalogue
    """
    serializer_class = FamilySerializer
    queryset = Family.objects.all()


class GenusList(QueryList):
    """
    Gets all available genus in the catalogue
    """
    serializer_class = GenusSerializer
    queryset = Genus.objects.all()


class PlantHabitList(QueryList):
    """
    Gets all available plant Habit in the catalogue
    """
    serializer_class = PlantHabitSerializer
    queryset = PlantHabit.objects.all()


class EnvHabitList(QueryList):
    """
    Gets all available environmental habit in the catalogue
    """
    serializer_class = EnvHabitSerializer
    queryset = EnvironmentalHabit.objects.all()


class StatusList(QueryList):
    """
    Gets all available status in the catalogue
    """
    serializer_class = StatusSerializer
    queryset = Status.objects.all()


class CycleList(QueryList):
    """
    Gets all available cycles in the catalogue
    """
    serializer_class = CycleSerializer
    queryset = Cycle.objects.all()


class RegionList(QueryList):
    """
    Gets all available regions of Chile in the catalog
    """
    serializer_class = RegionSerializer
    queryset = Region.objects.all()


class ConservationStatusList(QueryList):
    """
    Gets all available conservation status in the catalogue
    """
    serializer_class = ConservationStatusSerializer
    queryset = ConservationStatus.objects.all()


class CommonNameList(QueryList):
    """
    Gets all available common names in the catalogue
    """
    serializer_class = CommonNameSerializer
    queryset = CommonName.objects.all()


# TODO: Filter by GEOMETRY
class MenuApiView(ObjectMultipleModelAPIView):
    pagination_class = None

    def get_querylist(self):
        querylist = [
            {
                "label": "division",
                "queryset": Division.objects.all(),
                "serializer_class": DivisionSerializer
            },
            {
                "label": "classname",
                "queryset": ClassName.objects.all(),
                "serializer_class": ClassSerializer
            },
            {
                "label": "order",
                "queryset": Order.objects.all(),
                "serializer_class": OrderSerializer
            },
            {
                "label": "family",
                "queryset": Family.objects.all(),
                "serializer_class": FamilySerializer
            },
            {
                "label": "genus",
                "queryset": Genus.objects.all(),
                "serializer_class": GenusSerializer
            },
            {
                "label": "plant_habit",
                "queryset": PlantHabit.objects.all(),
                "serializer_class": PlantHabitSerializer
            },
            {
                "label": "env_habit",
                "queryset": EnvironmentalHabit.objects.all(),
                "serializer_class": EnvHabitSerializer
            },
            {
                "label": "status",
                "queryset": Status.objects.all(),
                "serializer_class": StatusSerializer
            },
            {
                "label": "cycle",
                "queryset": Cycle.objects.all(),
                "serializer_class": CycleSerializer
            },
            {
                "label": "region",
                "queryset": Region.objects.all(),
                "serializer_class": RegionSerializer
            },
            {
                "label": "conservation_status",
                "queryset": ConservationStatus.objects.all(),
                "serializer_class": ConservationStatusSerializer
            },
        ]
        for i in range(len(querylist)):
            label = querylist[i]["label"]
            logging.info(label)
            querylist[i]["queryset"] = filter_query_set(querylist[i]["queryset"], self.request.query_params)
            logging.info(querylist[i])
        return querylist

    @extend_schema(parameters=[
        OpenAPIKingdom(), OpenAPIDivision(), OpenAPIClass(), OpenAPIOrder(),
        OpenAPIFamily(), OpenAPIGenus(), OpenAPISpecies(),
        OpenAPIPlantHabit(), OpenAPIEnvHabit(), OpenAPIStatus(), OpenAPICycle(),
        OpenAPIRegion(), OpenAPIConservation(), OpenAPICommonName(), OpenAPISearch(),
        OpenApiPaginated(), OpenAPILang(), OpenAPITypification(),
    ], responses={
        ('200', 'application/json'): OpenApiResponse(
            description='All available options of each menu filter. Used on the main page',
        ),
    })

    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)

        typifications = [
            {"id": value, "name": str(label)}
            for value, label in TYPIFICATION
        ]

        serializer = TypificationSerializer(
            typifications,
            many=True,
            context=self.get_serializer_context(),
        )

        response.data["typification"] = serializer.data

        return response


class NameApiView(ObjectMultipleModelAPIView):
    """
    Retrieve the names of the taxonomies or attributes associated to its unique id
    """
    pagination_class = None

    def get_querylist(self):
        base_querylist = [
            {
                "label": "kingdom",
                "queryset": Kingdom.objects.all(),
            },
            {
                "label": "division",
                "queryset": Division.objects.all(),
            },
            {
                "label": "classname",
                "queryset": ClassName.objects.all(),
            },
            {
                "label": "order",
                "queryset": Order.objects.all(),
            },
            {
                "label": "family",
                "queryset": Family.objects.all(),
            },
            {
                "label": "genus",
                "queryset": Genus.objects.all(),
            },
            {
                "label": "plant_habit",
                "queryset": PlantHabit.objects.all(),
            },
            {
                "label": "env_habit",
                "queryset": EnvironmentalHabit.objects.all(),
            },
            {
                "label": "status",
                "queryset": Status.objects.all(),
            },
            {
                "label": "cycle",
                "queryset": Cycle.objects.all(),
            },
            {
                "label": "region",
                "queryset": Region.objects.all(),
            },
            {
                "label": "conservation_status",
                "queryset": ConservationStatus.objects.all(),
            },
        ]
        querylist = list()
        for a_model in base_querylist:
            label = a_model["label"]
            asking_for = self.request.query_params.getlist(label)
            if len(asking_for) > 0:
                if isinstance(a_model["queryset"], TaxonomicQuerySet):
                    a_queryset = exclude_deleted(a_model["queryset"]).filter(unique_taxon_id__in=self.request.query_params.getlist(label))
                else:
                    a_queryset = a_model["queryset"].filter(id__in=self.request.query_params.getlist(label))
                if a_queryset.count() > 0:
                    querylist.append({
                        "label": label,
                        "queryset": a_queryset,
                        "serializer_class": MinimumSerializer,
                    })
        return querylist

    def add_to_results(self, data, label, results):
        results[label] = dict(data)
        return results

    @extend_schema(parameters=[
        OpenAPIKingdom(), OpenAPIDivision(), OpenAPIClass(), OpenAPIOrder(),
        OpenAPIFamily(), OpenAPIGenus(), OpenAPISpecies(),
        OpenAPIPlantHabit(), OpenAPIEnvHabit(), OpenAPIStatus(), OpenAPICycle(),
        OpenAPIRegion(), OpenAPIConservation(), OpenAPICommonName(), OpenAPILang(),
    ], responses={
        ('200', 'application/json'): OpenApiResponse(
            description='Names of the parameter using its unique id',
        ),
    })
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class FinderApiView(ListAPIView):
    """
    Gets if there are any Species, Synonyms, Common Name,
    Genus or Family that matches the given text
    """
    queryset = FinderView.objects.all()
    serializer_class = FinderSerializer
    pagination_class = None

    @extend_schema(parameters=[OpenAPILang()])
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        text = self.kwargs.get("text", "")
        default_language = get_language()
        lang = self.request.query_params.get("lang", default_language)
        activate(lang)
        category = self.request.query_params.get("category", None)
        logging.info(f"Getting names: {self.request.get_full_path()}")
        filters = {"name__icontains": text}
        if category is not None and category.lower() != "all":
            filters["type"] = category.lower()
        return super().get_queryset().filter(**filters).exclude(
            self.deleted_query()
        ).order_by("type","name")

    @staticmethod
    def deleted_query() -> Q:
        query = Q()
        for type_name, model in FINDER_TAXONOMIC_MODEL.items():
            deleted_ids = model.objects.filter(deleted=True).values("unique_taxon_id")
            query |= Q(type=type_name, id__in=deleted_ids)
        return query


class RegionDetails(RetrieveAPIView):
    queryset = Region.objects.all()
    serializer_class = RegionDetailsSerializer

    @extend_schema(parameters=[
        OpenAPILang(),
    ])
    def get(self, request, *args, **kwargs):
        default_language = get_language()
        lang = request.query_params.get("lang", default_language)
        activate(lang)
        return super(RegionDetails, self).get(request, *args, **kwargs)


class POSTRedirect(APIView):

    @extend_schema(
        parameters=[
            OpenAPIKingdom(), OpenAPIDivision(), OpenAPIClass(), OpenAPIOrder(),
            OpenAPIFamily(), OpenAPIGenus(), OpenAPISpecies(),
            OpenAPIPlantHabit(), OpenAPIEnvHabit(), OpenAPIStatus(), OpenAPICycle(),
            OpenAPIRegion(), OpenAPIConservation(), OpenAPICommonName(), OpenAPISearch(),
            OpenApiPaginated(), OpenAPILang(),
        ],
        request={
            'multipart/form-data': {
                'type': 'object',
                'properties': {
                    'file': {
                        'type': 'string',
                        'format': 'binary'
                    }
                }
            }
        },
    )
    def post(self, request, *args, **kwargs):
        geometry = get_geometry_post(request)[0]
        area = register_temporal_geometry(geometry)
        original_url = request.get_full_path()
        parsed_url = urlparse(original_url)
        base_url = parsed_url.path
        query_params = parse_qs(parsed_url.query)
        query_params["area"] = [str(area)]
        updated_url = f"{base_url}?{urlencode(query_params, doseq=True)}"
        logging.info(f"Redirecting POST at {original_url} to {updated_url}")
        return redirect(updated_url)


class SpeciesListApiView(FlatMultipleModelAPIView, POSTRedirect):
    """
    Gets all species and synonyms matching the current query
    and filter given on the query parameters
    """
    serializer_class = SpeciesFinderSerializer
    pagination_class = FlatMultipleModelCustomPagination
    sorting_fields = ["scientific_name"]

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.species_count = 0
        self.synonyms_count = 0
        self.ordered_result = list()
        return

    def get_querylist(self) -> List[Dict]:
        species_filter = self.request.query_params.get("species_filter", "false").lower() == "true"
        synonyms_filter = self.request.query_params.get("synonyms_filter", "false").lower() == "true"
        image_filter = self.request.query_params.get("image_filter", "false").lower() == "true"
        if not species_filter and not synonyms_filter:
            species_filter = True
            synonyms_filter = True
        if image_filter:
            species_filter = True
            synonyms_filter = False
        results = list()
        if species_filter:
            logging.info(f"Getting species: {self.request.get_full_path()}")
            species_queryset = filter_query_set(Species.objects.all(), self.request.query_params)
            if image_filter:
                species_queryset = species_queryset.annotate(
                    vouchers_count=Count('voucher')
                ).exclude(
                    Q(vouchers_count__isnull=True) |
                    Q(vouchers_count=0) |
                    Q(voucher__image_public_resized_10__exact='')
                )
            species_queryset = species_queryset.filter(
                filter_by_geo(self.request.query_params, "voucher__point__within")
            ).distinct()
            self.species_count = species_queryset.count()
            results.append({
                "label": "species",
                "queryset": species_queryset,
                "serializer_class": SpeciesFinderSerializer
            })
            self.ordered_result.extend(
                [(species.scientific_name, i, "species") for i, species in enumerate(species_queryset)]
            )
            logging.debug("Species count: {}".format(self.species_count))
        if synonyms_filter:
            logging.info(f"Getting synonyms: {self.request.get_full_path()}")
            synonyms_queryset = filter_query_set(Synonymy.objects.all(), self.request.query_params)
            synonyms_queryset = synonyms_queryset.filter(
                filter_by_geo(self.request.query_params, "species__voucher__point__within")
            ).distinct()
            self.synonyms_count = synonyms_queryset.count()
            results.append({
                "label": "synonymy",
                "queryset": synonyms_queryset,
                "serializer_class": SynonymyFinderSerializer
            })
            self.ordered_result.extend(
                [(synonymous.scientific_name, i, "synonymy") for i, synonymous in enumerate(synonyms_queryset)]
            )
            logging.debug("Synonyms count: {}".format(self.synonyms_count))
        self.ordered_result = sorted(self.ordered_result, key=lambda x: x[0])
        return results

    def list(self, request, *args, **kwargs):
        request.ordered_result = self.ordered_result
        response = super().list(request, *args, **kwargs)
        if self.is_paginated:
            # Modify the response data
            response.data['species_count'] = self.species_count
            response.data['synonyms_count'] = self.synonyms_count
        return response

    @extend_schema(parameters=[
        OpenAPIKingdom(), OpenAPIDivision(), OpenAPIClass(), OpenAPIOrder(),
        OpenAPIFamily(), OpenAPIGenus(), OpenAPISpecies(),
        OpenAPIPlantHabit(), OpenAPIEnvHabit(), OpenAPIStatus(), OpenAPICycle(),
        OpenAPIRegion(), OpenAPIConservation(), OpenAPICommonName(),
        OpenAPIArea(), OpenAPIGeometry(), OpenAPISearch(),
        OpenApiPaginated(), OpenAPISpeciesFilter(), OpenAPILang(),
    ])
    def get(self, request, *args, **kwargs):
        return super(SpeciesListApiView, self).get(request, *args, **kwargs)


class RetrieveLangApiView(RetrieveAPIView):

    @extend_schema(parameters=[
        OpenAPILang(),
    ])
    def get(self, request, *args, **kwargs):
        default_language = get_language()
        lang = request.query_params.get("lang", default_language)
        activate(lang)
        return super(RetrieveLangApiView, self).get(request, *args, **kwargs)


class RetrieveTaxaApiView(RetrieveLangApiView):
    """
    Gets the detail of any rank taxa
    """
    lookup_field = "unique_taxon_id"

    def get_type(self) -> str:
        lookup_value = self.kwargs.get(self.lookup_field)
        obj = FinderView.objects.get(taxon_id=f"{settings.TAXA_ID_PREF}{lookup_value}")
        return obj.type

    def get_queryset(self):
        try:
            return exclude_deleted(TAXONOMIC_MODEL[self.get_type()].objects.all())
        except KeyError:
            return None

    def get_serializer_class(self):
        try:
            return TAXONOMIC_SERIALIZER[self.get_type()]
        except KeyError:
            return None


class ScientificNameDetails(RetrieveLangApiView):
    lookup_field = "unique_taxon_id"

    def get_queryset(self):
        return exclude_deleted(super().get_queryset())


class SpeciesDetails(ScientificNameDetails):
    """
    Gets the detail of the species given the unique ID
    """
    queryset = Species.objects.all()
    serializer_class = SpeciesDetailsSerializer


class SynonymyDetails(ScientificNameDetails):
    """
    Gets the detail of the synonymy given the unique ID
    """
    queryset = Synonymy.objects.all()
    serializer_class = SynonymyDetailsSerializer


class DistributionList(ListAPIView):
    pagination_class = CustomPagination
    queryset = Voucher.objects.all()
    serializer_class = DistributionSerializer

    def get_queryset(self):
        species_id = self.kwargs["species_id"]
        queryset = super().get_queryset()
        if species_id:
            main_species = get_object_or_404(exclude_deleted(Species.objects.all()), unique_taxon_id=species_id)
            children = get_children(main_species)
            queryset = queryset.filter(scientific_name__in=children)
        return queryset.order_by("id")

    @extend_schema(parameters=[
        OpenApiPaginated(), OpenAPILang(),
    ])
    def get(self, request, *args, **kwargs):
        return super(DistributionList, self).get(request, *args, **kwargs)


class SpecimensList(QueryList, POSTRedirect):
    """
    Gets the list of available specimens in the herbarium
    """
    queryset = Voucher.objects.all()
    serializer_class = SpecimenFinderSerializer

    def get_queryset(self):
        queryset = super().get_queryset()

        # Typification filter.
        parameters = self.request.query_params.getlist("typification")

        if parameters:
            try:
                typification_ids = {int(value) for value in parameters}
            except (TypeError, ValueError):
                raise exceptions.ValidationError({
                    "typification": "Typification must be integer."
                })

            valid_ids = {value for value, _ in TYPIFICATION}
            invalid_ids = typification_ids - valid_ids

            if invalid_ids:
                raise exceptions.ValidationError({
                    "typification": (
                        f"Invalid typifications ids: {sorted(invalid_ids)}."
                    )
                })

            queryset = queryset.filter(
                typestatus__type__in=typification_ids
            ).distinct()

        #query = Q(biodata_code__voucher_state=7)
        #query = Q(image_public_resized_10__isnull=False)
        query = (
            Q(voucherimported__biodata_code__voucher_state__in=[0, 7, 8])
            | Q(voucherimported__isnull=True)
        ) & (
            Q(image_public_resized_10__isnull=False)
            & ~Q(image_public_resized_10="")
        )
        code = self.request.GET.get("code", None)
        herbarium = self.request.GET.get("herbarium", None)
        if herbarium is not None and herbarium != "all":
            query = query & Q(herbarium__collection_code=herbarium)
        if code is not None and code != "":
            similarity_score = ExpressionWrapper(
                F("catalog_number") / Length(Value(code)),
                output_field=FloatField()
            )
            query = query & Q(catalog_number__icontains=code)
            return queryset.filter(query).annotate(similarity=similarity_score).order_by(
                "similarity"
            )
        image_filter = self.request.query_params.get("image_filter", "false").lower() == "true"
        if image_filter:
            query = query & (
                Q(image_public_resized_10__isnull=False)# &
                #Q(image_public_resized_60__isnull=False) &
                #Q(image_public__isnull=False)
            )
        genbank_filter = self.request.query_params.get("genbank_filter", "false").lower() == "true"
        if genbank_filter:
            query = query & (
                Q(associated_sequences__isnull=False)
            )
        query = query & filter_by_geo(self.request.query_params, "point__within")
        regions = self.request.GET.getlist("region", [])
        if len(regions) > 0:
            region_query = Q()
            for pk in regions:
                region = Region.objects.get(pk=pk)
                region_query = region_query | Q(point__within=region.geometry)
            query = query & region_query
        return queryset.filter(query).order_by(
            "scientific_name__genus__family__name",
            "scientific_name__genus__name",
            "scientific_name__scientific_name",
        )

    @extend_schema(parameters=[
        OpenAPIKingdom(), OpenAPIDivision(), OpenAPIClass(), OpenAPIOrder(),
        OpenAPIFamily(), OpenAPIGenus(), OpenAPISpecies(),
        OpenAPIPlantHabit(), OpenAPIEnvHabit(), OpenAPIStatus(), OpenAPICycle(),
        OpenAPIRegion(), OpenAPIConservation(), OpenAPICommonName(),
        OpenAPISearch(), OpenApiPaginated(), OpenAPILang(),
        OpenAPIHerbarium(), OpenAPIArea(), OpenAPIGeometry(),
        OpenAPITypification(),
        OpenApiParameter(
            name="code",
            location=OpenApiParameter.QUERY,
            description="""
            Either the catalogNumber or the complete code including institution, 
            herbarium code and seven digits catalogNumber, example UDEC:CONC:000XXXX 
            """,
            type=OpenApiTypes.STR
        )
    ])
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class SpecimenDetails(RetrieveLangApiView):
    """
    Gets the information of a particular specimen
    """
    queryset = Voucher.objects.all()
    serializer_class = SpecimenDetailSerializer


class BannerSpecie(APIView):
    """
    Generates image of banner and url to 'herbariodigital.cl'
    """
    renderer_classes = (JSONRenderer,)

    def get(self, request, format=None, **kwargs):
        specie_id = kwargs.get("specie_id")
        specie = Species.objects.filter(id=specie_id).first()
        logging.debug("Getting banner for {}".format(specie.scientific_name))
        banners = BannerImage.objects.filter(specie_id=specie)
        if banners.count() == 0:
            logging.warning("No banner found for {} species".format(specie.scientific_name))
            return Response(
                {
                    "msg": "No banner for specie {}".format(
                        specie.scientific_name
                    )
                }, status=501)
        return Response({
            'image': banners.first().banner.url,
            'url': "{}/catalog/details/Species/{}/".format(
                os.environ.get("HERBARIUM_FRONTEND"),
                specie_id
            )
        })


class RequestDownload(APIView):
    @extend_schema(
        parameters=[
            OpenAPIKingdom(), OpenAPIDivision(), OpenAPIClass(), OpenAPIOrder(),
            OpenAPIFamily(), OpenAPIGenus(), OpenAPISpecies(),
            OpenAPIPlantHabit(), OpenAPIEnvHabit(), OpenAPIStatus(), OpenAPICycle(),
            OpenAPIRegion(), OpenAPIConservation(), OpenAPICommonName(),
            OpenAPIArea(), OpenAPIGeometry(), OpenAPISpeciesFilter(), OpenAPILang(),
            OpenApiParameter(
                name="name",
                location=OpenApiParameter.HEADER,
                description="The name of the person requesting a species list",
                type=OpenApiTypes.STR,
            ),
            OpenApiParameter(
                name="mail",
                location=OpenApiParameter.HEADER,
                description="The mail of the person requesting a species list",
                type=OpenApiTypes.STR,
            ),
            OpenApiParameter(
                name="institution",
                location=OpenApiParameter.HEADER,
                description="The institution of the person requesting a species list",
                type=OpenApiTypes.STR,
            ),
            OpenApiParameter(
                name="format_file",
                location=OpenApiParameter.QUERY,
                description="The format of list of species file",
                type=OpenApiTypes.STR,
                enum=["csv", "xlsx", "tsv"]
            ),
        ],
    )
    def get(self, request, *args, **kwargs):
        response = dict()
        try:
            try:
                download_request = DownloadSearchRegistration(
                    name=request.headers["name"],
                    mail=request.headers["mail"],
                    institution=request.headers["institution"],
                    format=self.encode_format(request.GET.get("format_file", "csv")),
                )
            except KeyError as e:
                return HttpResponseBadRequest(f"Missing {e}, needed to process request")
            download_request.save()
            response["mail"] = download_request.mail
            response["date"] = download_request.requested_at
            request_download.delay({key: values for key, values in request.GET.lists()}, download_request.pk)
            logging.info(download_request)
            response["message"] = "Request successful"
            return JsonResponse(response)
        except Exception as e:
            logging.error(e, exc_info=True)
            response["message"] = str(e)
            return JsonResponse(response)

    @staticmethod
    def encode_format(format_str: str) -> int:
        format_dict = {key: value for value, key in FORMAT_CHOICES}
        try:
            return format_dict[format_str]
        except KeyError:
            raise AttributeError(f"{format_str} not in possible format")

class DataVisualizationView(APIView):
    def get(self, request, name):
        try:
            dataviz = DataVisualization.objects.get(name=name)
        except DataVisualization.DoesNotExist:
            return Response({"error": "Not Found"}, status=status.HTTP_404_NOT_FOUND)
        serializer = DataVisualizationSerializer(dataviz)
        return Response(serializer.data)

    def post(self, request):
        serializer = DataVisualizationSerializer(data=request.data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class TypificationListAPIView(APIView):
    def get(self, request):
        options = [
            {"id": value, "name": str(label)}
            for value, label in TYPIFICATION
        ]

        serializer = TypificationSerializer(options, many=True)
        return Response(serializer.data)
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple, Type

import openpyxl
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from tqdm import tqdm

from apps.catalog.models import (
    Binnacle, CatalogView, ClassName, Division, Family, FinderView, Genus, Kingdom, Order, Species, Synonymy,
    SynonymyView, TaxonomicModel,
)
from apps.digitalization.models import TypeStatus

TARGET_MODELS: Tuple[Type[TaxonomicModel], ...] = (Species, Synonymy)
ALL_TAXONOMIC_MODELS: Tuple[Type[TaxonomicModel], ...] = (
    Kingdom, Division, ClassName, Order, Family, Genus, Species, Synonymy,
)
ID_PATTERN = re.compile(r"(\d+)\s*$")


class DryRunRollback(Exception):
    pass


@dataclass
class Change:
    row: int
    name: str
    old_id: int
    new_id: int
    model: Type[TaxonomicModel] = None
    pk: int = None
    children_pks: List[int] = field(default_factory=list)
    type_status_pks: List[int] = field(default_factory=list)


@dataclass
class Skipped:
    row: int
    name: str
    old_id: Optional[int]
    new_id: Optional[int]
    reason: str


def parse_id(value) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    match = ID_PATTERN.search(str(value))
    return int(match.group(1)) if match else None


class Command(BaseCommand):
    help = (
        "Restore previous unique_taxon_id values (taxonID_V1) on the Species/Synonymy records that "
        "currently hold taxonID_V2, updating taxon_id and every reference to them. "
        "Uses queryset updates, so no Binnacle entries are created."
    )

    def add_arguments(self, parser):
        parser.add_argument("file", help="Path to the .xlsx file with the taxonID_V1 / taxonID_V2 columns")
        parser.add_argument("--sheet", default=None, help="Sheet name (default: active sheet)")
        parser.add_argument("--v1-column", default="taxonID_V1", help="Header of the previous ID column")
        parser.add_argument("--v2-column", default="taxonID_V2", help="Header of the current ID column")
        parser.add_argument("--name-column", default="scientificName", help="Header prefix of the name column")
        parser.add_argument("--dry-run", action="store_true", help="Run everything inside a transaction and roll back")
        parser.add_argument(
            "--allow-cross-model", action="store_true",
            help="Apply changes whose old ID is already used by a record of another taxonomic model",
        )
        parser.add_argument("--no-refresh", action="store_true", help="Do not refresh the materialized views")

    def handle(self, *args, **options):
        rows = self.read_rows(options)
        changes, skipped = self.plan(rows, options["allow_cross_model"])

        self.stdout.write(f"Rows read: {len(rows)} | to apply: {len(changes)} | skipped: {len(skipped)}")
        for item in skipped:
            self.stdout.write(self.style.WARNING(
                f"  row {item.row} [{item.name}] V1={item.old_id} V2={item.new_id}: {item.reason}"
            ))

        if not changes:
            self.stdout.write(self.style.WARNING("Nothing to apply."))
            return

        binnacle_before = Binnacle.objects.count()
        try:
            with transaction.atomic():
                self.apply(changes)
                if Binnacle.objects.count() != binnacle_before:
                    raise CommandError("Binnacle entries were created; rolling back.")
                if options["dry_run"]:
                    raise DryRunRollback()
        except DryRunRollback:
            self.stdout.write(self.style.WARNING(f"Dry run: {len(changes)} changes rolled back."))
            return

        if not options["no_refresh"]:
            for view in tqdm((CatalogView, SynonymyView, FinderView), desc="Refreshing views", unit="view"):
                view.refresh_view()

        by_model = defaultdict(int)
        for change in changes:
            by_model[change.model.__name__] += 1
        summary = ", ".join(f"{name}: {count}" for name, count in by_model.items())
        self.stdout.write(self.style.SUCCESS(f"Restored {len(changes)} taxon IDs ({summary})."))

    def read_rows(self, options) -> List[Tuple[int, str, object, object]]:
        try:
            workbook = openpyxl.load_workbook(options["file"], read_only=True, data_only=True)
        except FileNotFoundError:
            raise CommandError(f"File not found: {options['file']}")
        sheet = workbook[options["sheet"]] if options["sheet"] else workbook.active
        iterator = sheet.iter_rows(values_only=True)
        header = [str(cell).strip() if cell is not None else "" for cell in next(iterator)]

        def column(name: str, prefix: bool = False) -> Optional[int]:
            for i, title in enumerate(header):
                if title == name or (prefix and title.startswith(name)):
                    return i
            return None

        v1_col = column(options["v1_column"])
        v2_col = column(options["v2_column"])
        name_col = column(options["name_column"], prefix=True)
        if v1_col is None or v2_col is None:
            raise CommandError(f"Columns '{options['v1_column']}' / '{options['v2_column']}' not found in {header}")

        rows = list()
        for row_number, values in enumerate(iterator, start=2):
            if values is None or all(value is None for value in values):
                continue
            name = values[name_col] if name_col is not None else ""
            rows.append((row_number, name or "", values[v1_col], values[v2_col]))
        workbook.close()
        return rows

    def plan(self, rows, allow_cross_model: bool) -> Tuple[List[Change], List[Skipped]]:
        skipped: List[Skipped] = list()
        candidates: List[Change] = list()

        for row_number, name, raw_v1, raw_v2 in rows:
            old_id, new_id = parse_id(raw_v1), parse_id(raw_v2)
            if old_id is None or new_id is None:
                skipped.append(Skipped(row_number, name, old_id, new_id, "unparsable ID"))
            elif old_id == new_id:
                skipped.append(Skipped(row_number, name, old_id, new_id, "V1 equals V2"))
            else:
                candidates.append(Change(row_number, name, old_id, new_id))

        # Current IDs per model: {model: {unique_taxon_id: [pk, ...]}}
        used: Dict[Type[TaxonomicModel], Dict[int, List[int]]] = dict()
        for model in ALL_TAXONOMIC_MODELS:
            index = defaultdict(list)
            for pk, unique_id in model.objects.values_list("pk", "unique_taxon_id"):
                index[unique_id].append(pk)
            used[model] = index

        by_v2 = defaultdict(list)
        by_v1 = defaultdict(list)
        for change in candidates:
            by_v2[change.new_id].append(change)
            by_v1[change.old_id].append(change)

        located: List[Change] = list()
        for change in candidates:
            if len(by_v2[change.new_id]) > 1:
                others = ", ".join(str(c.old_id) for c in by_v2[change.new_id])
                skipped.append(self.skip(change, f"V2 maps to several V1 values ({others})"))
                continue
            if len(by_v1[change.old_id]) > 1:
                others = ", ".join(str(c.new_id) for c in by_v1[change.old_id])
                skipped.append(self.skip(change, f"V1 maps to several V2 values ({others})"))
                continue
            matches = [(model, pk) for model in TARGET_MODELS for pk in used[model].get(change.new_id, [])]
            if not matches:
                skipped.append(self.skip(change, "no Species/Synonymy holds V2"))
                continue
            if len(matches) > 1:
                found = ", ".join(f"{model.__name__}#{pk}" for model, pk in matches)
                skipped.append(self.skip(change, f"V2 held by several records ({found})"))
                continue
            change.model, change.pk = matches[0]
            located.append(change)

        moving: Set[Tuple[Type[TaxonomicModel], int]] = {(c.model, c.pk) for c in located}
        changes: List[Change] = list()
        for change in located:
            same_model_holders = [
                pk for pk in used[change.model].get(change.old_id, []) if (change.model, pk) not in moving
            ]
            if same_model_holders:
                skipped.append(self.skip(change, f"V1 already used by {change.model.__name__}#{same_model_holders}"))
                continue
            other_holders = [
                f"{model.__name__}#{pk}"
                for model in ALL_TAXONOMIC_MODELS if model is not change.model
                for pk in used[model].get(change.old_id, []) if (model, pk) not in moving
            ]
            if other_holders and not allow_cross_model:
                skipped.append(self.skip(
                    change, f"V1 already used by {', '.join(other_holders)} (use --allow-cross-model)"
                ))
                continue
            changes.append(change)

        # Collect referencing rows before any update so chained changes cannot mix references.
        for change in tqdm(changes, desc="Collecting references", unit="taxon"):
            content_type = ContentType.objects.get_for_model(change.model)
            change.children_pks = list(Species.objects.filter(
                parent_content_type=content_type, parent_taxon_id=change.new_id,
            ).values_list("pk", flat=True))
            change.type_status_pks = list(TypeStatus.objects.filter(
                taxon_content_type=content_type, taxon_id=change.new_id,
            ).values_list("pk", flat=True))

        skipped.sort(key=lambda item: item.row)
        return changes, skipped

    @staticmethod
    def skip(change: Change, reason: str) -> Skipped:
        return Skipped(change.row, change.name, change.old_id, change.new_id, reason)

    def apply(self, changes: List[Change]) -> None:
        children_total = 0
        type_status_total = 0
        for change in tqdm(changes, desc="Restoring taxon IDs", unit="taxon"):
            change.model.objects.filter(pk=change.pk).update(
                unique_taxon_id=change.old_id,
                taxon_id=f"{settings.TAXA_ID_PREF}{change.old_id}",
            )
            if change.children_pks:
                children_total += Species.objects.filter(pk__in=change.children_pks).update(
                    parent_taxon_id=change.old_id,
                )
            if change.type_status_pks:
                type_status_total += TypeStatus.objects.filter(pk__in=change.type_status_pks).update(
                    taxon_id=change.old_id,
                )
        self.stdout.write(
            f"Updated references: {children_total} child taxa (parent_taxon_id), "
            f"{type_status_total} type statuses (taxon_id)."
        )

"""
Verify and repair the parent of infraspecific taxa stored in ``Species``.

Usage::

    python manage.py verify_species_parent

An infraspecific taxon (subspecies, variety or form) should hang from the
species that shares its genus and specific epithet, not directly from the
genus. ``Species.save()`` falls back to the genus as parent when no parent is
set, so taxa loaded without an explicit species parent end up attached to the
genus. This command finds the correct species parent and reassigns it.

Taxon ranks are matched by ``TaxonRank`` primary key (hardcoded):

    1. ``especie``: candidate parents.
    2. ``subespecie``, 3. ``variedad``, 4. ``forma``: taxa whose parent is
       checked, in that order.

For each taxon of rank 2, 3 and 4, the candidate parents are the rank-1
``Species`` rows with the same ``genus`` and ``specific_epithet``:

    a. Exactly one candidate: the taxon's parent is set to that species
       (``parent_content_type`` = ``Species``, ``parent_taxon_id`` = the
       species' ``unique_taxon_id``) and the taxon is saved. If the previous
       parent was different, an info line is printed; if the species was
       flagged ``determined`` (terminal), the flag is set to ``False`` and the
       species is saved, since it now has children.
    b. More than one candidate: an error is printed and the taxon is left
       unchanged.
    c. No candidate: a warning is printed, the taxon is left unchanged and is
       grouped under the name ``"<genus> <specific_epithet>"``.

After all ranks are processed, each group from case c with two or more taxa
produces a new rank-1 ``Species`` with:

    a. ``genus``, ``specific_epithet`` and ``scientific_name_authorship``
       copied from the first taxon of the group.
    b. ``in_argentina``, ``in_bolivia``, ``in_peru`` set to ``True`` if any
       taxon of the group has it.
    c. ``determined`` = ``False``.
    d. ``minimum_height`` / ``maximum_height`` = the minimum / maximum of the
       non-null values of the group.
    e. Every many-to-many field set to the union of the group's values.

Groups with a single taxon only print an info line; no species is created.

Notes:

    1. The command writes to the database. There is no dry-run option and no
       wrapping transaction: each ``save()`` is committed as it happens, and
       every save runs ``Species.save()`` side effects.
    2. Taxa in groups that produced a new species are not re-parented in the
       same run. Running the command a second time attaches them to the new
       species (case a).
    3. If no taxon exists for one of ranks 2, 3 or 4, the command fails with
       ``AttributeError`` (``taxa.first()`` returns ``None``).
    4. The authorship of a new species is taken from an infraspecific taxon
       and may need manual correction.

Output streams: info lines go to stdout; warnings (no candidate) and errors
(several candidates) go to stderr.
"""
from typing import List

from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand
from tqdm import tqdm

from apps.catalog.models import Species, SpeciesQuerySet


def check_parent(possible_parent: SpeciesQuerySet, taxa: SpeciesQuerySet, command: "Command", new_parents: dict, progress: tqdm):
    """
    Assign each taxon in ``taxa`` to its matching species in ``possible_parent``.

    A match has the same ``genus`` and ``specific_epithet``. Taxa without a
    match are appended to ``new_parents`` (mutated in place) under the key
    ``"<genus name> <specific_epithet>"``. Taxa with several matches are
    reported and skipped. ``taxa`` must not be empty.
    """
    command.stdout.write(command.style.HTTP_INFO(f'Checking {taxa.first().taxon_rank.name}'))
    progress.total = (progress.total or 0) + taxa.count()
    progress.refresh()
    for obj in taxa:
        progress.update(1)
        parent = possible_parent.filter(genus=obj.genus, specific_epithet=obj.specific_epithet).all()
        if len(parent) == 0:
            command.stderr.write(command.style.WARNING(f'None possible parent on {obj}'))
            new_parent_name = f"{obj.genus.name} {obj.specific_epithet}"
            if new_parent_name in new_parents:
                new_parents[new_parent_name].append(obj)
            else:
                new_parents[new_parent_name] = [obj]
        elif len(parent) > 1:
            command.stderr.write(command.style.ERROR(f'More than one possible parent on {obj}'))
        else:
            official_parent = parent.first()
            if obj.parent != official_parent:
                command.stdout.write(command.style.HTTP_INFO(f'Different parent on {obj} (Family = {obj.family}), register {obj.parent}'))
                if official_parent.determined:
                    command.stdout.write(command.style.WARNING(
                        f'{official_parent} as terminal, changing')
                    )
                    official_parent.determined = False
                    official_parent.save(force_update=True)
            obj.parent_content_type = ContentType.objects.get_for_model(Species)
            obj.parent_taxon_id = official_parent.unique_taxon_id
            obj.save(force_update=True)


def generate_new_parent(new_parent_name: str, children: List[Species], command: "Command"):
    """
    Create the missing species ``new_parent_name`` from its infraspecific ``children``.

    Only runs when there are at least two children; otherwise it prints a
    message and does nothing. The new species merges the children's data (see
    the module docstring). The children are not re-parented here.
    """
    if len(children) > 1:
        command.stdout.write(command.style.HTTP_INFO(f"New species {new_parent_name}"))
        model_child = children[0]
        new_species = Species(
            genus=model_child.genus,
            specific_epithet=model_child.specific_epithet,
            scientific_name_authorship=model_child.scientific_name_authorship,
            in_argentina=any(child.in_argentina for child in children),
            in_bolivia=any(child.in_bolivia for child in children),
            in_peru=any(child.in_peru for child in children),
            determined=False,
            minimum_height=min(
                (child.minimum_height for child in children if child.minimum_height is not None),
                default=None
            ),
            maximum_height=max(
                (child.maximum_height for child in children if child.maximum_height is not None),
                default=None
            )
        )
        children_relations = {
            field.name: field.related_model.objects.filter(
                **{f"{field.related_query_name()}__in": children}
            ).distinct()
            for field in Species._meta.many_to_many
        }
        new_species.save(force_insert=True)
        for field_name, related in children_relations.items():
            getattr(new_species, field_name).set(related)
        new_species.save(force_update=True)
    else:
        command.stdout.write(command.style.HTTP_INFO(f"Just one children for {new_parent_name}"))

class Command(BaseCommand):
    help = (
        'Reassign subspecies, varieties and forms to the species with the same genus and specific epithet, '
        'and create missing species shared by two or more of them. Writes to the database.'
    )

    def handle(self, *args, **kwargs):
        species = Species.objects.filter(taxon_rank=1)
        new_parents = dict()
        progress = tqdm(total=0)
        check_parent(species, Species.objects.filter(taxon_rank=2), self, new_parents, progress)
        check_parent(species, Species.objects.filter(taxon_rank=3), self, new_parents, progress)
        check_parent(species, Species.objects.filter(taxon_rank=4), self, new_parents, progress)
        progress.close()
        for new_parent_name, children in new_parents.items():
            generate_new_parent(new_parent_name, children, self)

"""
Remove embeddings belonging to denylisted collections from Qdrant.

Dry-run by default: prints per-collection counts of indexed chunks that belong
to blocked collections and deletes nothing. Pass --apply to delete them.

    python manage.py purge_excluded_embeddings            # report only
    python manage.py purge_excluded_embeddings --apply    # delete blocked chunks

MongoDB source records are never touched; only derived vector points whose
payload collection is denylisted are removed. Business collections and their
embeddings are unaffected. (Every `ingest` run also purges these points.)
"""
from django.core.management.base import BaseCommand

from rag.services import embedding_store, mongo_service


class Command(BaseCommand):
    help = "Report (dry-run) or delete Qdrant points from denylisted collections."

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply", action="store_true",
            help="Actually delete the blocked-collection points (default: dry-run report only).")

    def handle(self, *args, **options):
        counts = embedding_store.collection_counts()
        blocked = {name: n for name, n in sorted(counts.items())
                   if name and mongo_service.is_blocked_collection(name)}
        total = sum(blocked.values())
        if not blocked:
            self.stdout.write(self.style.SUCCESS(
                "No embeddings from denylisted collections found. Nothing to do."))
            return
        self.stdout.write("Embeddings from denylisted collections:")
        for name, n in blocked.items():
            self.stdout.write(f"  {name}: {n} chunk(s)")
        self.stdout.write(f"  TOTAL: {total} chunk(s) across {len(blocked)} collection(s)")
        if not options["apply"]:
            self.stdout.write(self.style.WARNING(
                "Dry-run only — nothing deleted. Re-run with --apply to purge these points."))
            return
        removed = embedding_store.delete_collections(mongo_service.blocked_collections())
        self.stdout.write(self.style.SUCCESS(
            f"Purged {removed} embedding point(s) from denylisted collections. "
            "Source records in MongoDB were not modified."))

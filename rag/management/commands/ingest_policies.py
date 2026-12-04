"""
python manage.py ingest_policies          incremental: embed only new/changed policy sections
python manage.py ingest_policies --full   re-embed every policy section

Policy documents live in settings.POLICY_DIR (default: knowledge/policies). Editing a
document and re-running this command updates the searchable policy knowledge source
without any code change.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from rag.services import policy_service, vector_index
from rag.services.exceptions import ChatbotError


class Command(BaseCommand):
    help = "Index the company policy documents (knowledge/policies) into the searchable vector store."

    def add_arguments(self, parser):
        parser.add_argument("--full", action="store_true", help="Re-embed every policy section.")

    def handle(self, *args, **options):
        try:
            summary = policy_service.ingest_policies(full=options["full"], log=self.stdout.write)
        except ChatbotError as exc:
            raise CommandError(exc.message)
        if not summary.get("enabled", True):
            self.stdout.write("Policy indexing is disabled (POLICY_ENABLED=False).")
            return
        if not summary.get("sections"):
            self.stdout.write(f"No policy documents found in {settings.POLICY_DIR}.")
            return
        try:
            vector_index.rebuild_index()
        except ChatbotError as exc:
            raise CommandError(exc.message)
        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(
            f"Policy index done: {summary.get('documents', 0)} document(s), "
            f"{summary.get('sections', 0)} section(s), {summary.get('embedded', 0)} embedded, "
            f"{summary.get('unchanged', 0)} unchanged, {summary.get('removed', 0)} removed."))

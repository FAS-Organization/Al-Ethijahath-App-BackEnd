from django.core.management.base import BaseCommand
from web.models import Region
from finance.controls import reminders


class Command(BaseCommand):
    help = "Prepare recurring proposals and send regional in-app alerts once per condition."

    def handle(self, **options):
        for r in Region.objects.filter(is_active=True):
            reminders(r)
            self.stdout.write(f"Reviewed {r.name}")

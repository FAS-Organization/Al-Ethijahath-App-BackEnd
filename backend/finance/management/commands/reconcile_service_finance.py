from datetime import date
from decimal import Decimal
from time import sleep

from django.core.exceptions import PermissionDenied, ValidationError, ObjectDoesNotExist
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections, connection
from web.models import EmployeeProfile
from finance.automation import reconcile


class Command(BaseCommand):
    help = "Preview eligible service entries. Use --apply to post and --watch to repeat."

    def add_arguments(self, parser):
        parser.add_argument("--manager", required=True, help="Authorizing manager employee ID")
        parser.add_argument("--region", required=True, type=int)
        parser.add_argument("--since", required=True, type=date.fromisoformat)
        parser.add_argument("--job", type=int)
        parser.add_argument("--hours", help="Confirmed monthly hours for this region. Omit for manual labour.")
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--watch", action="store_true")

    def handle(self, **opts):
        try:
            hours = Decimal(opts["hours"]) if opts["hours"] is not None else None
        except ArithmeticError:
            raise CommandError("Invalid hours.")
        if opts["job"] is not None and opts["job"] <= 0:
            raise CommandError("Invalid job ID.")
        if opts["watch"] and connection.in_atomic_block:
            raise CommandError("Watch mode requires a standalone database connection.")
        while True:
            if opts["watch"]:
                close_old_connections()
            try:
                employee = EmployeeProfile.objects.select_related("user").get(employee_id=opts["manager"])
                lines = reconcile(employee.user, opts["region"], opts["since"], hours,
                                  opts["apply"], opts["job"])
            except (ObjectDoesNotExist, PermissionDenied):
                raise CommandError("Active Manager and permitted region required.")
            except ValidationError as exc:
                raise CommandError(" ".join(exc.messages))
            self.stdout.write("\n".join(lines) or "No eligible activity.")
            self.stdout.write("Run complete." if opts["apply"] else "Preview only. Nothing saved.")
            if not opts["watch"]:
                break
            try:
                sleep(60)
            except KeyboardInterrupt:
                break

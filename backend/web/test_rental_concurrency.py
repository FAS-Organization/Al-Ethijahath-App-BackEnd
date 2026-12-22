from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless

from django.db import connection, connections
from django.test import TransactionTestCase
from rest_framework.exceptions import ValidationError

from customer.rentals import record_outcome
from web import models as m


@skipUnless(connection.vendor == "postgresql", "Tests PostgreSQL rental item locks")
class RentalConcurrencyTests(TransactionTestCase):
    def test_rental_concurrent_confirmations(self):
        region = m.Region.objects.create(code="RST", name="Rental test", currency="SAR",
                                         timezone="Asia/Riyadh")
        item = m.RentalItem.objects.create(region=region, code="gen", name="Generator", available=5)
        staff = m.User.objects.create_superuser("dispatcher@example.com", "test-only-pass")
        orders = []
        for number in range(2):
            email = f"customer{number}@example.com"
            owner = m.User.objects.create_user(email, is_active=True, account_status="active")
            company = m.CustomerCompany.objects.create(
                name=f"Company {number}", region=region, account_holder=owner,
                contact_email=email, contact_name="Owner",
            )
            order = m.RentalOrder.objects.create(company=company, region=region)
            m.RentalOrderLine.objects.create(order=order, item=item, quantity=4, name_snapshot=item.name)
            orders.append(order.pk)
        gate = Barrier(2)

        def confirm(pk):
            try:
                actor = m.User.objects.get(pk=staff.pk)
                gate.wait(timeout=10)
                record_outcome(actor, pk, "confirmed", "")
                return "confirmed"
            except ValidationError as exc:
                self.assertIn("Requested 4, available 1", str(exc))
                return "processing"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(confirm, orders), ["confirmed", "processing"])
        item.refresh_from_db()
        self.assertEqual(item.available, 1)
        self.assertCountEqual(m.RentalOrder.objects.filter(pk__in=orders).values_list("status", flat=True),
                              ["confirmed", "processing"])
        self.assertEqual(m.Notification.objects.filter(event_type="rental_decision").count(), 1)

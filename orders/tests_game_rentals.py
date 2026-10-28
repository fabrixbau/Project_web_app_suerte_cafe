from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.signals import ADMINISTRATOR_GROUP, REGULAR_USER_GROUP
from menu.models import BusinessSettings

from .models import GameRental


class GameRentalTests(TestCase):
    """Rentas de juegos de mesa: − / + en Nuevo pedido, precio sólo del administrador,
    precio guardado por renta y suma al efectivo del corte (2026-10-28)."""

    def setUp(self):
        users = get_user_model().objects
        self.employee = users.create_user(username="barista_juegos", password="clave-segura-123")
        self.employee.groups.add(Group.objects.get(name=REGULAR_USER_GROUP))
        self.admin = users.create_user(username="admin_juegos", password="clave-segura-123")
        self.admin.groups.add(Group.objects.get(name=ADMINISTRATOR_GROUP))

    def change(self, action):
        return self.client.post(reverse("orders:game_rental_change", args=(action,)), HTTP_X_REQUESTED_WITH="XMLHttpRequest")

    def test_employee_adds_and_removes_rentals_from_new_order(self):
        self.client.force_login(self.employee)
        page = self.client.get(reverse("orders:create"))
        self.assertContains(page, "data-game-rental")
        self.assertEqual(self.change("add").json(), {"ok": True, "count": 1, "total": "5.00"})
        self.assertEqual(self.change("add").json()["count"], 2)
        self.assertEqual(self.change("remove").json(), {"ok": True, "count": 1, "total": "5.00"})
        self.change("remove")
        response = self.change("remove")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(GameRental.objects.count(), 0)

    def test_public_order_page_has_no_rental_button(self):
        self.assertNotContains(self.client.get(reverse("orders:public_order")), "data-game-rental")

    def test_only_administrator_changes_price_and_old_rentals_keep_theirs(self):
        self.client.force_login(self.employee)
        self.change("add")
        response = self.client.post(reverse("menu:game_rental_price_update"), {"game_rental_price": "8"})
        self.assertEqual(response.status_code, 403)
        self.client.force_login(self.admin)
        self.client.post(reverse("menu:game_rental_price_update"), {"game_rental_price": "8"})
        self.assertEqual(BusinessSettings.load().game_rental_price, Decimal("8.00"))
        self.assertEqual(self.change("add").json(), {"ok": True, "count": 2, "total": "13.00"})
        page = self.client.get(reverse("menu:configuration") + "?tab=rentals")
        self.assertContains(page, "Historial (últimos 30 días)")
        self.assertContains(page, "$13.00")

    def test_rentals_add_to_expected_cash_in_reconciliation(self):
        self.client.force_login(self.admin)
        self.change("add")
        self.change("add")
        page = self.client.get(reverse("orders:reconciliation") + f"?date={timezone.localdate().isoformat()}")
        self.assertEqual(page.context["game_rentals"]["total"], Decimal("10.00"))
        self.assertEqual(page.context["expected"]["cash"], page.context["reconciliation"].opening_cash + Decimal("10.00"))
        self.assertContains(page, "Rentas de juegos $10.00")

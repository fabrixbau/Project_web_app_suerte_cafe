from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from accounts.signals import ADMINISTRATOR_GROUP, REGULAR_USER_GROUP
from menu.models import Category, Product

from .models import Order, StockMovement
from .services import create_order, update_order_products
from .stock import adjust_stock, set_initial_stock, sync_order_stock


class StockTestCase(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.employee = users.create_user(username="barista_stock", password="clave-segura-123")
        self.employee.groups.add(Group.objects.get(name=REGULAR_USER_GROUP))
        self.admin = users.create_user(username="admin_stock", password="clave-segura-123")
        self.admin.groups.add(Group.objects.get(name=ADMINISTRATOR_GROUP))
        self.category = Category.objects.create(name="Postres")
        self.panque = Product.objects.create(
            category=self.category, name="Panqué", price=Decimal("35.00"),
            tracks_stock=True, stock_quantity=10, low_stock_threshold=3,
        )
        self.cafe = Product.objects.create(category=self.category, name="Café", price=Decimal("30.00"))

    def order(self, quantity, product=None):
        return create_order(
            user=self.employee, order_type=Order.OrderType.PICKUP,
            items=[{"product_id": (product or self.panque).id, "quantity": quantity}],
        )

    def stock(self):
        self.panque.refresh_from_db()
        return self.panque.stock_quantity


class OrderStockCountTests(StockTestCase):
    def test_creating_an_order_discounts_pieces_and_links_the_order(self):
        order = self.order(4)
        self.assertEqual(self.stock(), 6)
        movement = StockMovement.objects.get(product=self.panque)
        self.assertEqual((movement.kind, movement.quantity_change, movement.balance_after), (StockMovement.Kind.SALE, -4, 6))
        self.assertEqual(movement.order, order)
        self.assertEqual(movement.user, self.employee)

    def test_products_without_stock_control_are_not_counted(self):
        self.order(5, product=self.cafe)
        self.assertFalse(StockMovement.objects.exists())

    def test_sale_is_allowed_without_stock_and_goes_negative_with_a_warning(self):
        first = self.order(10)
        self.assertEqual([product.name for product in first.out_of_stock_products], ["Panqué"])
        second = self.order(2)
        self.assertEqual(self.stock(), -2)
        self.assertEqual(second.out_of_stock_products[0].stock_quantity, -2)

    def test_editing_an_order_only_applies_the_difference(self):
        order = self.order(2)
        item = order.items.get()
        update_order_products(order=order, item_quantities={item.id: 5}, new_items=[])
        self.assertEqual(self.stock(), 5)
        update_order_products(order=order, item_quantities={item.id: 1}, new_items=[])
        self.assertEqual(self.stock(), 9)
        kinds = list(StockMovement.objects.order_by("id").values_list("kind", "quantity_change"))
        self.assertEqual(kinds, [("sale", -2), ("order_edit", -3), ("order_edit", 4)])

    def test_cancelling_returns_pieces_and_reactivating_takes_them_again(self):
        order = self.order(3)
        self.client.force_login(self.employee)
        url = reverse("orders:status_update", args=[order.id])
        self.client.post(url, {"status": Order.Status.CANCELED})
        self.assertEqual(self.stock(), 10)
        self.assertEqual(StockMovement.objects.latest("id").kind, StockMovement.Kind.CANCELLATION)
        self.client.post(url, {"status": Order.Status.IN_PROGRESS})
        self.assertEqual(self.stock(), 7)

    def test_reactivating_without_stock_returns_the_warning(self):
        order = self.order(3)
        order.status = Order.Status.CANCELED
        order.save()
        sync_order_stock(order)
        self.panque.refresh_from_db()
        adjust_stock(self.panque, mode="set", quantity=0, user=self.admin)
        self.client.force_login(self.employee)
        response = self.client.post(
            reverse("orders:status_update", args=[order.id]), {"status": Order.Status.IN_PROGRESS},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertIn("Sin stock: Panqué (quedan -3)", response.json()["stock_warning"])

    def test_sync_twice_does_not_discount_twice(self):
        order = self.order(2)
        sync_order_stock(order)
        sync_order_stock(order)
        self.assertEqual(self.stock(), 8)


class OrderScreensStockTests(StockTestCase):
    def test_new_order_screen_shows_available_pieces(self):
        self.client.force_login(self.employee)
        response = self.client.get(reverse("orders:create"))
        self.assertContains(response, 'data-stock-available="10" data-stock-low="3"')
        self.assertContains(response, "js/stock-alert.js")

    def test_edit_screen_counts_the_pieces_this_order_already_took(self):
        order = self.order(4)
        self.client.force_login(self.admin)
        response = self.client.get(reverse("orders:edit", args=[order.id]))
        # 6 en almacén + 4 que ya son de esta comanda.
        self.assertContains(response, 'data-stock-available="10"')

    def public_post(self, quantity):
        return self.client.post(reverse("orders:public_order"), {
            "order_type": Order.OrderType.PICKUP, "customer_name": "Ana Cliente", "phone": "",
            "notes": "", "payment_method": Order.PaymentMethod.CASH, "cash_received": "",
            "tip_amount": "0", "packaging_items": "[]", "custom_items": "[]",
            f"quantity_{self.panque.id}": str(quantity),
        })

    def test_public_qr_cannot_order_more_than_the_pieces_left(self):
        response = self.public_post(11)
        self.assertContains(response, "Sólo quedan 10 piezas de Panqué.")
        self.assertFalse(Order.objects.exists())
        self.assertEqual(self.stock(), 10)

    def test_public_qr_shows_sold_out_products_as_agotado(self):
        self.panque.stock_quantity = 0
        self.panque.save()
        response = self.client.get(reverse("orders:public_order"))
        self.assertContains(response, "Agotado")
        self.assertNotContains(response, f'name="quantity_{self.panque.id}"')
        self.assertContains(self.public_post(1), "Panqué está agotado.")


class StockPageTests(StockTestCase):
    def test_everyone_sees_the_stock_page_but_only_admins_get_the_adjust_form(self):
        self.client.force_login(self.employee)
        response = self.client.get(reverse("orders:stock_list"))
        self.assertContains(response, "Panqué")
        self.assertNotContains(response, "Guardar ajuste")
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse("orders:stock_list")), "Guardar ajuste")

    def test_employee_cannot_adjust_stock(self):
        self.client.force_login(self.employee)
        response = self.client.post(reverse("orders:stock_adjust", args=[self.panque.id]), {"mode": "add", "quantity": "5"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.stock(), 10)

    def test_admin_adds_removes_and_sets_pieces_with_history(self):
        self.client.force_login(self.admin)
        url = reverse("orders:stock_adjust", args=[self.panque.id])
        self.client.post(url, {"mode": "add", "quantity": "12", "note": "Llegaron panqués"})
        self.client.post(url, {"mode": "remove", "quantity": "2"})
        self.client.post(url, {"mode": "set", "quantity": "7"})
        self.assertEqual(self.stock(), 7)
        changes = list(StockMovement.objects.order_by("id").values_list("kind", "quantity_change", "balance_after"))
        self.assertEqual(changes, [("adjustment", 12, 22), ("adjustment", -2, 20), ("adjustment", -13, 7)])
        self.assertEqual(StockMovement.objects.order_by("id").first().note, "Llegaron panqués")

    def test_history_links_each_sale_to_its_order(self):
        order = self.order(2)
        self.client.force_login(self.employee)
        response = self.client.get(reverse("orders:stock_product", args=[self.panque.id]))
        self.assertContains(response, reverse("orders:detail", args=[order.id]))
        self.assertContains(response, f"Comanda {order.formatted_number}")


class ProductFormStockTests(StockTestCase):
    def product_post(self, **extra):
        data = {
            "category": self.category.id, "name": "Brownie", "price": "40.00",
            "image_position_x": "50", "image_position_y": "50", "image_zoom": "1",
            "description": "", "is_available": "on", "preparation_station": "",
            "packaging_type": "", "low_stock_threshold": "2", "customization_data": "[]",
        }
        data.update(extra)
        self.client.force_login(self.admin)
        return self.client.post(reverse("menu:product_create"), data)

    def test_enabling_stock_asks_how_many_pieces(self):
        response = self.product_post(tracks_stock="on")
        self.assertContains(response, "Indica cuántas piezas hay")
        self.assertFalse(Product.objects.filter(name="Brownie").exists())

    def test_new_product_starts_with_its_initial_stock(self):
        self.product_post(tracks_stock="on", initial_stock="10")
        brownie = Product.objects.get(name="Brownie")
        self.assertEqual((brownie.tracks_stock, brownie.stock_quantity, brownie.low_stock_threshold), (True, 10, 2))
        movement = brownie.stock_movements.get()
        self.assertEqual((movement.kind, movement.quantity_change), (StockMovement.Kind.INITIAL, 10))

    def test_set_initial_stock_records_the_difference(self):
        set_initial_stock(self.panque, 4, user=self.admin)
        self.assertEqual(self.stock(), 4)
        self.assertEqual(self.panque.stock_movements.get().quantity_change, -6)

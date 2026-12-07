"""Stock por piezas de productos del menú.

La regla central es `sync_order_stock`: después de crear, editar, cancelar o reactivar
una comanda, compara cuántas piezas *debería* consumir con las que ya se descontaron
(la suma de sus movimientos) y registra sólo la diferencia. Así el conteo no se desfasa
sin importar por dónde cambió la comanda, y llamarla dos veces no descuenta doble.
"""

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum

from menu.models import Product

from .models import Order, StockMovement


def consumed_by_order(order):
    """{product_id: piezas que esta comanda ya descontó}."""
    rows = (
        StockMovement.objects.filter(order=order, kind__in=StockMovement.ORDER_KINDS)
        .values("product_id")
        .annotate(total=Sum("quantity_change"))
    )
    return {row["product_id"]: -row["total"] for row in rows if row["total"]}


def _apply_change(product, change, *, kind, order=None, user=None, note=""):
    product.stock_quantity += change
    product.save(update_fields=["stock_quantity"])
    return StockMovement.objects.create(
        product=product, kind=kind, quantity_change=change,
        balance_after=product.stock_quantity, order=order, user=user, note=note,
    )


@transaction.atomic
def sync_order_stock(order, *, user=None):
    """Concilia el stock con la comanda. Devuelve los productos que quedaron en 0 o menos."""
    desired = {}
    if order.status != Order.Status.CANCELED:
        for product_id, quantity in order.items.exclude(product=None).values_list("product_id", "quantity"):
            desired[product_id] = desired.get(product_id, 0) + quantity
    consumed = consumed_by_order(order)
    product_ids = set(desired) | set(consumed)
    if not product_ids:
        return []
    # Bloqueo en orden de id: dos tablets vendiendo a la vez no cuentan mal ni se atoran.
    products = Product.objects.select_for_update().filter(id__in=product_ids, tracks_stock=True).order_by("id")
    out_of_stock = []
    for product in products:
        difference = desired.get(product.id, 0) - consumed.get(product.id, 0)
        if difference:
            if order.status == Order.Status.CANCELED:
                kind = StockMovement.Kind.CANCELLATION
            elif consumed.get(product.id, 0) == 0 and not StockMovement.objects.filter(order=order, product=product).exists():
                kind = StockMovement.Kind.SALE
            else:
                kind = StockMovement.Kind.ORDER_EDIT
            _apply_change(product, -difference, kind=kind, order=order, user=user)
        if product.id in desired and product.stock_quantity <= 0:
            out_of_stock.append(product)
    return out_of_stock


def stock_warning_message(products):
    names = ", ".join(f"{product.name} (quedan {product.stock_quantity})" for product in products)
    return f"Sin stock: {names}. La venta se guardó; avisa para reponer."


@transaction.atomic
def set_initial_stock(product, quantity, *, user=None):
    product = Product.objects.select_for_update().get(pk=product.pk)
    return _apply_change(
        product, quantity - product.stock_quantity, kind=StockMovement.Kind.INITIAL, user=user,
    )


@transaction.atomic
def adjust_stock(product, *, mode, quantity, user=None, note=""):
    """mode: 'add' suma, 'remove' resta, 'set' fija la cantidad exacta."""
    if mode not in {"add", "remove", "set"}:
        raise ValidationError("Elige si quieres sumar, restar o fijar piezas.")
    if quantity < 0 or (mode != "set" and quantity == 0):
        raise ValidationError("Escribe una cantidad mayor a cero.")
    product = Product.objects.select_for_update().get(pk=product.pk)
    if not product.tracks_stock:
        raise ValidationError("Este producto no lleva control de stock.")
    change = {"add": quantity, "remove": -quantity, "set": quantity - product.stock_quantity}[mode]
    if change == 0:
        raise ValidationError(f"{product.name} ya tiene {product.stock_quantity} piezas.")
    _apply_change(product, change, kind=StockMovement.Kind.ADJUSTMENT, user=user, note=note.strip()[:200])
    return product

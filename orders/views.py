from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import ValidationError
from datetime import timedelta
from decimal import Decimal
import json
import unicodedata

from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Avg, Count, DecimalField, IntegerField, Prefetch, Q, Sum
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from menu.models import BusinessSettings, Category, PackagingType, Product, ProductOption
from accounts.models import AttendanceCheckIn
from accounts.permissions import administrator_required

from .forms import (
    OrderCreateForm,
    DeliveryCustomerForm,
    DailyReconciliationForm,
    ExpenseForm,
    OrderFilterForm,
    OrderInformationEditForm,
    CashierCheckoutForm,
    SalesReportFilterForm,
)
from .models import DailyReconciliation, DeliveryCustomer, Expense, GameRental, Order, OrderItem, normalize_customer_name
from .stock import adjust_stock, consumed_by_order, stock_warning_message, sync_order_stock
from .services import add_game_rental, create_order, game_rental_summary, remove_game_rental, save_delivery_customer, update_complete_order


def add_stock_warning(request, order):
    if getattr(order, "out_of_stock_products", None):
        messages.warning(request, stock_warning_message(order.out_of_stock_products), extra_tags="stock-warning")


def mark_stock_available(products, order=None):
    """Piezas que esta pantalla puede usar: las del almacén más las que ya tomó la comanda."""
    consumed = consumed_by_order(order) if order else {}
    for product in products:
        if product.tracks_stock:
            product.stock_available = product.stock_quantity + consumed.get(product.id, 0)


def packaging_context(order=None, posted_value=None):
    types = list(PackagingType.objects.filter(is_active=True).order_by("sort_order", "name"))
    catalog = [{"id": item.id, "name": item.name, "price": str(item.price)} for item in types]
    if posted_value is not None:
        selected = posted_value
    elif order:
        selected = json.dumps([
            {"packaging_type_id": item.packaging_type_id, "quantity": item.quantity}
            for item in order.packaging_items.all() if item.packaging_type_id
        ])
    else:
        selected = "[]"
    return {
        "packaging_catalog": catalog,
        "packaging_items_value": selected,
        "automatic_packaging": BusinessSettings.load().automatic_packaging_fee,
        "packaging_selection_initialized": order is not None or posted_value is not None,
    }


def parse_packaging_items(request, errors):
    try:
        payload = json.loads(request.POST.get("packaging_items", "[]"))
    except (TypeError, ValueError, json.JSONDecodeError):
        errors.append("No fue posible leer los envases del pedido.")
        return []
    if not isinstance(payload, list) or len(payload) > 30:
        errors.append("La selección de envases no es válida.")
        return []
    items = []
    for item in payload:
        try:
            packaging_type_id = int(item["packaging_type_id"])
            quantity = int(item["quantity"])
        except (KeyError, TypeError, ValueError):
            errors.append("Un envase contiene datos inválidos.")
            continue
        if quantity < 1 or quantity > 99:
            errors.append("La cantidad de un envase no es válida.")
            continue
        items.append({"packaging_type_id": packaging_type_id, "quantity": quantity})
    return items


def prepare_product_customizations(products):
    payload = {}
    for product in products:
        groups_payload = []
        standard_adjustment = Decimal("0.00")
        for group in product.option_groups.all():
            options_payload = []
            for option in group.available_options:
                options_payload.append(
                    {
                        "id": option.id,
                        "name": option.name,
                        "price_adjustment": str(option.price_adjustment),
                        "is_default": option.is_default,
                        "replacement_pair": option.replacement_pair,
                    }
                )
                if option.is_default:
                    standard_adjustment += option.price_adjustment
            groups_payload.append(
                {
                    "id": group.id,
                    "name": group.name,
                    "selection_type": group.selection_type,
                    "is_required": group.is_required,
                    "options": options_payload,
                }
            )
        product.standard_price = product.price + standard_adjustment
        product.has_options = bool(groups_payload)
        payload[str(product.id)] = {
            "id": product.id,
            "name": product.name,
            "base_price": str(product.price),
            "standard_price": str(product.standard_price),
            "requires_customization": product.requires_customization,
            "groups": groups_payload,
        }
    return payload


def parse_custom_items(request, errors):
    raw_payload = request.POST.get("custom_items", "[]")
    try:
        payload = json.loads(raw_payload)
    except (TypeError, ValueError, json.JSONDecodeError):
        errors.append("No fue posible leer los productos personalizados.")
        return []
    if not isinstance(payload, list) or len(payload) > 100:
        errors.append("La cantidad de productos personalizados no es válida.")
        return []

    items = []
    for item in payload:
        try:
            product_id = int(item["product_id"])
            quantity = int(item["quantity"])
            option_ids = [int(value) for value in item.get("option_ids", [])]
            comment = str(item.get("comment", "")).strip()
        except (KeyError, TypeError, ValueError):
            errors.append("Un producto personalizado contiene datos inválidos.")
            continue
        if quantity < 1 or quantity > 99 or len(option_ids) > 50 or len(comment) > 500:
            errors.append("Una cantidad o selección personalizada no es válida.")
            continue
        items.append(
            {"product_id": product_id, "quantity": quantity, "option_ids": option_ids, "comment": comment}
        )
    return items


@login_required
@permission_required("orders.add_order", raise_exception=True)
def delivery_customer_lookup(request):
    raw_query = (request.GET.get("q") or request.GET.get("name") or "").strip()
    normalized_query = normalize_customer_name(raw_query)
    if not normalized_query:
        return JsonResponse({"found": False, "matches": []})

    def customer_payload(customer):
        return {
            "id": customer.id,
            "name": customer.name,
            "phone": customer.phone,
            "street": customer.street,
            "exterior_number": customer.exterior_number,
            "interior_number": customer.interior_number,
            "neighborhood": customer.neighborhood,
            "notes": customer.notes,
        }

    def search_text(value):
        return "".join(
            character for character in unicodedata.normalize("NFKD", value)
            if not unicodedata.combining(character)
        ).casefold()

    folded_query = search_text(normalized_query)
    phone_query = "".join(character for character in raw_query if character.isdigit())
    matches = []
    for customer in DeliveryCustomer.objects.only(
        "id", "name", "normalized_name", "phone", "street", "exterior_number",
        "interior_number", "neighborhood", "notes",
    ).order_by("name"):
        customer_phone = "".join(character for character in customer.phone if character.isdigit())
        if folded_query in search_text(customer.normalized_name) or (
            phone_query and phone_query in customer_phone
        ):
            matches.append(customer)
        if len(matches) == 8:
            break
    exact_customer = next(
        (customer for customer in matches if search_text(customer.normalized_name) == folded_query),
        None,
    )
    return JsonResponse(
        {
            "found": exact_customer is not None,
            "customer": customer_payload(exact_customer) if exact_customer else None,
            "matches": [customer_payload(customer) for customer in matches],
        }
    )


@login_required
def order_detail(request, order_id):
    order = get_object_or_404(
        Order.objects.select_related(
            "created_by",
        ).prefetch_related(
            "items__product",
            "packaging_items",
        ),
        id=order_id,
    )
    # Abrir el pedido es el acuse de la alerta: deja de contar como pendiente.
    if order.needs_attention:
        order.needs_attention = False
        order.save(update_fields=["needs_attention", "updated_at"])


    return render(
        request,
        "orders/order_detail.html",
        {
            "order": order,
            "checkout_form": CashierCheckoutForm(initial={
                "table_reference": order.table_reference,
                "payment_method": order.payment_method,
                "cash_received": order.cash_tendered or order.total,
            }),
        },
    )


@login_required
@permission_required("orders.change_order", raise_exception=True)
def order_edit(request, order_id):
    order = get_object_or_404(
        Order.objects.prefetch_related("items__product", "packaging_items"), id=order_id
    )
    information_form = OrderInformationEditForm(
        request.POST or None,
        instance=order,
        initial={"packaging_items": json.dumps([
            {"packaging_type_id": item.packaging_type_id, "quantity": item.quantity}
            for item in order.packaging_items.all() if item.packaging_type_id
        ])},
    )

    current_items = list(order.items.all())
    available_options = ProductOption.objects.filter(is_available=True).order_by(
        "sort_order", "id"
    )
    addable_products = Product.objects.filter(is_available=True).select_related(
        "category", "category__default_packaging_type", "packaging_type"
    ).prefetch_related(
        Prefetch(
            "option_groups__options",
            queryset=available_options,
            to_attr="available_options",
        )
    ).order_by("name")
    categories = list(
        Category.objects.prefetch_related(
            Prefetch(
                "products",
                queryset=addable_products,
                to_attr="available_to_add",
            )
        ).order_by("name")
    )
    products = [
        product
        for category in categories
        for product in category.available_to_add
    ]
    product_customizations = prepare_product_customizations(products)
    product_errors = []

    for item in current_items:
        item.selected_quantity = item.quantity
    for product in products:
        product.selected_quantity = 0
    mark_stock_available(
        products + [item.product for item in current_items if item.product is not None], order=order,
    )

    if request.method == "POST":
        item_quantities = {}
        new_items = []

        for item in current_items:
            raw_quantity = request.POST.get(
                f"item_quantity_{item.id}", str(item.quantity)
            )
            try:
                quantity = int(raw_quantity) if str(raw_quantity).strip() else 0
            except (TypeError, ValueError):
                quantity = item.quantity
                product_errors.append(
                    f"Cantidad inválida para {item.product_name_snapshot}."
                )
            if quantity < 0:
                quantity = 0
                product_errors.append(
                    f"La cantidad de {item.product_name_snapshot} no puede ser negativa."
                )
            item.selected_quantity = quantity
            item_quantities[item.id] = quantity

        for product in products:
            raw_quantity = request.POST.get(f"product_quantity_{product.id}", "0")
            try:
                quantity = int(raw_quantity) if str(raw_quantity).strip() else 0
            except (TypeError, ValueError):
                quantity = 0
                product_errors.append(f"Cantidad inválida para {product.name}.")
            if quantity < 0:
                quantity = 0
                product_errors.append(
                    f"La cantidad de {product.name} no puede ser negativa."
                )
            product.selected_quantity = quantity
            if quantity > 0:
                new_items.append({"product_id": product.id, "quantity": quantity})

        new_items.extend(parse_custom_items(request, product_errors))
        packaging_items = parse_packaging_items(request, product_errors)

        if information_form.is_valid() and not product_errors:
            try:
                updated_order = update_complete_order(
                    order=order,
                    cleaned_data=information_form.cleaned_data,
                    item_quantities=item_quantities,
                    new_items=new_items,
                    packaging_items=packaging_items,
                )
            except ValidationError as error:
                product_errors.extend(error.messages)
            else:
                messages.success(
                    request,
                    f"El pedido {order.formatted_number} fue actualizado.",
                    extra_tags="order-success",
                )
                add_stock_warning(request, updated_order)
                return redirect("orders:detail", order_id=order.id)

    return render(
        request,
        "orders/order_edit.html",
        {
            "order": order,
            "information_form": information_form,
            "current_items": current_items,
            "products": products,
            "categories": categories,
            "product_errors": product_errors,
            "product_customizations": product_customizations,
            "custom_items_value": request.POST.get("custom_items", "[]"),
            **packaging_context(order, request.POST.get("packaging_items") if request.method == "POST" else None),
        },
    )

@login_required
@require_POST
def order_status_update(request, order_id):
    is_async = request.headers.get("x-requested-with") == "XMLHttpRequest"
    with transaction.atomic():
        order = get_object_or_404(Order.objects.select_for_update(), id=order_id)
        if request.POST.get("cycle") == "1":
            status_cycle = {
                Order.Status.IN_PROGRESS: Order.Status.COMPLETED,
                Order.Status.COMPLETED: Order.Status.CANCELED,
                Order.Status.CANCELED: Order.Status.IN_PROGRESS,
            }
            new_status = status_cycle[order.status]
        else:
            new_status = request.POST.get("status")

        if new_status not in Order.Status.values:
            error_message = "El estado seleccionado no es válido."
            if is_async:
                return JsonResponse({"ok": False, "error": error_message}, status=400)
            messages.error(request, error_message)
        else:
            order.status = new_status
            update_fields = ["status", "updated_at"]
            if new_status in {Order.Status.COMPLETED, Order.Status.IN_PROGRESS}:
                bar_status = (
                    Order.BarStatus.COMPLETED
                    if new_status == Order.Status.COMPLETED
                    else Order.BarStatus.PENDING
                )
                stations = set(order.items.values_list("preparation_station_snapshot", flat=True))
                if Category.PreparationStation.COLD in stations:
                    order.cold_bar_status = bar_status
                    update_fields.append("cold_bar_status")
                if Category.PreparationStation.HOT in stations:
                    order.hot_bar_status = bar_status
                    update_fields.append("hot_bar_status")
                order.items.update(preparation_status=bar_status)
            order.save(update_fields=update_fields)
            # Cancelar regresa las piezas al stock; reactivar las vuelve a descontar.
            order.out_of_stock_products = sync_order_stock(order, user=request.user)

    if new_status in Order.Status.values:
        if is_async:
            return JsonResponse(
                {
                    "ok": True,
                    "status": order.status,
                    "status_label": order.get_status_display(),
                    "stock_warning": (
                        stock_warning_message(order.out_of_stock_products)
                        if getattr(order, "out_of_stock_products", None) else ""
                    ),
                }
            )
        messages.success(
            request,
            f"El pedido {order.formatted_number} fue actualizado.",
        )
        add_stock_warning(request, order)

    next_url = request.POST.get("next")
    if next_url and url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)

    return redirect("orders:list")


@login_required
@permission_required("orders.add_order", raise_exception=True)
def order_create(request):
    available_options = ProductOption.objects.filter(is_available=True).order_by(
        "sort_order", "id"
    )
    products = Product.objects.filter(
        is_available=True,
    ).select_related("category", "category__default_packaging_type", "packaging_type").prefetch_related(
        Prefetch(
            "option_groups__options",
            queryset=available_options,
            to_attr="available_options",
        )
    ).order_by(
        "category__name",
        "name",
    )
    products = list(products)
    product_customizations = prepare_product_customizations(products)
    mark_stock_available(products)

    form = OrderCreateForm(
        request.POST or None,
        initial={"order_type": Order.OrderType.EAT_IN},
    )
    items = []

    if request.method == "POST":
        form_is_valid = form.is_valid()

        for product in products:
            raw_quantity = request.POST.get(
                f"quantity_{product.id}",
                "0",
            )

            try:
                quantity = int(raw_quantity) if str(raw_quantity).strip() else 0
            except (TypeError, ValueError):
                quantity = 0
                form.add_error(
                    None,
                    f"Cantidad inválida para {product.name}.",
                )

            if quantity < 0:
                quantity = 0
                form.add_error(
                    None,
                    f"La cantidad de {product.name} no puede ser negativa.",
                )

            product.selected_quantity = quantity

            if quantity > 0:
                items.append(
                    {
                        "product_id": product.id,
                        "quantity": quantity,
                    }
                )

        custom_item_errors = []
        items.extend(parse_custom_items(request, custom_item_errors))
        packaging_items = parse_packaging_items(request, custom_item_errors)
        for error in custom_item_errors:
            form.add_error(None, error)

        if not items:
            form.add_error(
                None,
                "Selecciona al menos un producto.",
            )

        if form_is_valid and not form.errors:
            customer_data = form.cleaned_data.copy()
            order_type = customer_data.pop("order_type")
            customer_data.pop("packaging_items", None)

            try:
                order = create_order(
                    user=request.user,
                    order_type=order_type,
                    items=items,
                    customer_data=customer_data,
                    packaging_items=packaging_items,
                )
            except ValidationError as error:
                for message in error.messages:
                    form.add_error(None, message)
            else:
                messages.success(
                    request,
                    f"Pedido #{order.daily_number:03d} guardado.",
                    extra_tags="order-success",
                )
                add_stock_warning(request, order)
                create_url = reverse("orders:create")
                return redirect(f"{create_url}?created_order={order.id}")
    else:
        for product in products:
            product.selected_quantity = 0

    return render(
        request,
        "orders/order_create.html",
        {
            "form": form,
            "products": products,
            "product_customizations": product_customizations,
            "custom_items_value": request.POST.get("custom_items", "[]"),
            "game_rentals": game_rental_summary(),
            **packaging_context(posted_value=request.POST.get("packaging_items") if request.method == "POST" else None),
        },
    )


@login_required
@permission_required("orders.add_order", raise_exception=True)
@require_POST
def game_rental_change(request, action):
    """Botones − / + de rentas de juegos en Nuevo pedido (no tocan el pedido en captura)."""
    if action == "add":
        add_game_rental(user=request.user)
    elif action == "remove":
        try:
            remove_game_rental()
        except ValidationError as error:
            return JsonResponse({"ok": False, "error": error.messages[0], **_game_rental_payload()}, status=400)
    else:
        return JsonResponse({"ok": False, "error": "Acción no válida."}, status=400)
    return JsonResponse({"ok": True, **_game_rental_payload()})


def _game_rental_payload():
    summary = game_rental_summary()
    return {"count": summary["count"], "total": f"{summary['total']:.2f}"}


def public_order(request):
    """General QR entrance. Public orders share the same numbered queue."""
    available_options = ProductOption.objects.filter(is_available=True).order_by("sort_order", "id")
    products = list(Product.objects.filter(
        is_available=True,
        is_visible_to_customers=True,
    ).select_related(
        "category", "category__default_packaging_type", "packaging_type"
    ).prefetch_related(Prefetch("option_groups__options", queryset=available_options, to_attr="available_options")).order_by("category__name", "name"))
    product_customizations = prepare_product_customizations(products)
    for product in products:
        product.is_sold_out = product.tracks_stock and product.stock_quantity <= 0
    # El cliente no cobra ni define el cobro: caja lo confirma después.
    public_post = request.POST.copy() if request.method == "POST" else None
    if public_post is not None:
        public_post["payment_method"] = Order.PaymentMethod.CASH
        public_post["cash_received"] = ""
        public_post["tip_amount"] = "0"
    form = OrderCreateForm(public_post, initial={"order_type": Order.OrderType.EAT_IN})
    items = []

    if request.method == "POST":
        form_is_valid = form.is_valid()
        for product in products:
            try:
                quantity = int(request.POST.get(f"quantity_{product.id}", "0") or 0)
            except (TypeError, ValueError):
                quantity = 0
                form.add_error(None, f"Cantidad inválida para {product.name}.")
            product.selected_quantity = max(0, quantity)
            if quantity > 0:
                items.append({"product_id": product.id, "quantity": quantity})

        item_errors = []
        items.extend(parse_custom_items(request, item_errors))
        packaging_items = parse_packaging_items(request, item_errors)
        for error in item_errors:
            form.add_error(None, error)
        if not items:
            form.add_error(None, "Selecciona al menos un producto.")
        if form.cleaned_data.get("order_type") == Order.OrderType.DELIVERY and not form.cleaned_data.get("phone"):
            form.add_error("phone", "El celular es obligatorio para entregas.")

        if form_is_valid and not form.errors:
            customer_data = form.cleaned_data.copy()
            order_type = customer_data.pop("order_type")
            customer_data.pop("packaging_items", None)
            for field in ("table_reference", "street", "exterior_number", "interior_number", "neighborhood"):
                customer_data[field] = ""
            try:
                order = create_order(
                    user=None, order_type=order_type, items=items,
                    customer_data=customer_data, packaging_items=packaging_items,
                    public_order=True,
                )
            except ValidationError as error:
                for error_message in error.messages:
                    form.add_error(None, error_message)
            else:
                # A phone match is private: it is visible only to the cashier.
                phone_digits = "".join(character for character in order.phone if character.isdigit())
                if order.order_type == Order.OrderType.DELIVERY and phone_digits:
                    for customer in DeliveryCustomer.objects.exclude(phone=""):
                        if "".join(character for character in customer.phone if character.isdigit()) == phone_digits:
                            order.delivery_customer = customer
                            order.save(update_fields=["delivery_customer", "updated_at"])
                            break
                return redirect("orders:public_success", order_id=order.id)
    else:
        for product in products:
            product.selected_quantity = 0

    return render(request, "orders/order_create.html", {
        "form": form, "products": products, "product_customizations": product_customizations,
        "custom_items_value": request.POST.get("custom_items", "[]"),
        "public_order": True, "base_template": "orders/public_base.html",
        **packaging_context(posted_value=request.POST.get("packaging_items") if request.method == "POST" else None),
    })


def public_order_success(request, order_id):
    order = get_object_or_404(Order, id=order_id, source=Order.Source.PUBLIC_QR)
    return render(request, "orders/public_order_success.html", {"order": order, "base_template": "orders/public_base.html"})


@login_required
@permission_required("orders.change_order", raise_exception=True)
@require_POST
def order_checkout(request, order_id):
    order = get_object_or_404(Order, id=order_id)
    form = CashierCheckoutForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Revisa los datos de cobro antes de confirmar el pago.")
        return redirect("orders:detail", order_id=order.id)

    with transaction.atomic():
        order = Order.objects.select_for_update().get(id=order_id)
        payment_method = form.cleaned_data["payment_method"]
        received = form.cleaned_data.get("cash_received")
        if order.order_type == Order.OrderType.DELIVERY and not order.street.strip():
            messages.error(request, "Registra y confirma la dirección de entrega antes de marcar el pago.")
            return redirect("orders:detail", order_id=order.id)
        if payment_method == Order.PaymentMethod.CASH and received < order.charged_total:
            messages.error(request, "El efectivo recibido no cubre el total del pedido.")
            return redirect("orders:detail", order_id=order.id)
        if order.order_type == Order.OrderType.EAT_IN:
            order.table_reference = form.cleaned_data.get("table_reference", "").strip()
        order.payment_method = payment_method
        order.cash_received = received if payment_method == Order.PaymentMethod.CASH else None
        order.payment_status = Order.PaymentStatus.PAID
        order.payment_confirmed_at = timezone.now()
        order.save(update_fields=["table_reference", "payment_method", "cash_received", "payment_status", "payment_confirmed_at", "updated_at"])
        if order.order_type == Order.OrderType.DELIVERY and order.customer_name.strip() and order.street.strip():
            save_delivery_customer(order)
    messages.success(request, f"Pago del pedido {order.formatted_number} confirmado.")
    return redirect("orders:detail", order_id=order.id)


@login_required
def order_list(request):
    orders = Order.objects.select_related(
        "created_by",
    ).order_by("-created_at")

    filter_form = OrderFilterForm(request.GET)

    if filter_form.is_valid():
        filters = filter_form.cleaned_data
        date_from = filters["date"]
        date_to = filters["date_to"]

        if date_from and date_to:
            orders = orders.filter(
                operating_date__range=(date_from, date_to),
            )
        elif date_from or date_to:
            orders = orders.filter(
                operating_date=date_from or date_to,
            )
        else:
            orders = orders.filter(operating_date=timezone.localdate())

        if filters["order_number"]:
            orders = orders.filter(
                daily_number=filters["order_number"],
            )

        if filters["customer"]:
            orders = orders.filter(
                customer_name__icontains=filters["customer"],
            )

        if filters["status"]:
            orders = orders.filter(
                status=filters["status"],
            )

        if filters["order_type"]:
            orders = orders.filter(
                order_type=filters["order_type"],
            )

        if filters["employee"]:
            orders = orders.filter(
                employee_name_snapshot__icontains=filters["employee"],
            )
    else:
        orders = orders.filter(operating_date=timezone.localdate())

    paginator = Paginator(orders, 20)
    page = paginator.get_page(request.GET.get("page"))

    query_params = request.GET.copy()
    query_params.pop("page", None)

    return render(
        request,
        "orders/order_list.html",
        {
            "page": page,
            "filter_form": filter_form,
            "filter_query": query_params.urlencode(),
            "status_choices": Order.Status.choices,
        },
    )


@login_required
def orders_live(request):
    orders = Order.objects.select_related("created_by").order_by("-created_at")
    filter_form = OrderFilterForm(request.GET)
    if filter_form.is_valid():
        filters = filter_form.cleaned_data
        date_from, date_to = filters["date"], filters["date_to"]
        if date_from and date_to:
            orders = orders.filter(operating_date__range=(date_from, date_to))
        elif date_from or date_to:
            orders = orders.filter(operating_date=date_from or date_to)
        else:
            orders = orders.filter(operating_date=timezone.localdate())
        if filters["order_number"]: orders = orders.filter(daily_number=filters["order_number"])
        if filters["customer"]: orders = orders.filter(customer_name__icontains=filters["customer"])
        if filters["status"]: orders = orders.filter(status=filters["status"])
        if filters["order_type"]: orders = orders.filter(order_type=filters["order_type"])
        if filters["employee"]: orders = orders.filter(employee_name_snapshot__icontains=filters["employee"])
    else:
        orders = orders.filter(operating_date=timezone.localdate())
    page = Paginator(orders, 20).get_page(request.GET.get("page"))
    return JsonResponse({
        "html": render_to_string("orders/_order_rows.html", {"page": page}, request=request),
        "notification_count": order_notification_count(),
    })


def order_notification_count():
    return Order.objects.filter(
        operating_date=timezone.localdate(),
        needs_attention=True,
    ).count()


@login_required
def order_notifications(request):
    return JsonResponse({"count": order_notification_count()})


@login_required
@permission_required("orders.change_order", raise_exception=True)
@require_POST
def order_attention_toggle(request, order_id):
    order = get_object_or_404(Order, id=order_id)
    order.needs_attention = not order.needs_attention
    order.save(update_fields=["needs_attention", "updated_at"])
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"needs_attention": order.needs_attention, "count": order_notification_count()})
    next_url = request.POST.get("next")
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(next_url)
    return redirect("orders:detail", order_id=order.id)


@login_required
def kitchen_view(request):
    context = build_kitchen_context(request.GET.get("filter"))
    return render(request, "orders/kitchen_view.html", context)


def build_kitchen_context(filter_mode=None):
    filter_mode = filter_mode if filter_mode in {"cold", "hot", "two_players"} else "two_players"
    orders = list(
        Order.objects.prefetch_related("items").filter(
            operating_date=timezone.localdate(),
            status__in=[Order.Status.IN_PROGRESS, Order.Status.COMPLETED],
        ).order_by("-created_at")
    )
    rows = []
    for order in orders:
        items = list(order.items.all())
        cold_items = [item for item in items if item.preparation_station_snapshot == Category.PreparationStation.COLD]
        hot_items = [item for item in items if item.preparation_station_snapshot == Category.PreparationStation.HOT]
        rows.append({
            "order": order,
            "cold_items": cold_items,
            "hot_items": hot_items,
            "cold_quantity": sum(item.quantity for item in cold_items),
            "hot_quantity": sum(item.quantity for item in hot_items),
            "order_ids": [order.id],
            "order_numbers_display": order.formatted_number,
            "ticket_key": f"order:{order.id}",
            "ticket_label": order.formatted_number,
            "display_total": order.total,
            "display_customer": order.customer_name or "Sin nombre",
            "display_notes": order.notes,
            "payment_pending": order.payment_status == Order.PaymentStatus.PENDING,
            "is_table_group": False,
        })

    def grouped_table_rows(station):
        item_key = f"{station}_items"
        quantity_key = f"{station}_quantity"
        pending_groups = {}
        standalone_rows = []

        for row in rows:
            # Una mesa puede tener artículos repartidos entre ambas barras. Cada
            # tarjeta sólo debe agrupar los pedidos que sí contienen trabajo para
            # la barra que está renderizando.
            if not row[item_key]:
                continue
            order = row["order"]
            table_reference = order.table_reference.strip()
            is_open_table = (
                bool(table_reference)
                and order.order_type == Order.OrderType.EAT_IN
                and getattr(order, f"{station}_bar_status") == Order.BarStatus.PENDING
            )
            if is_open_table:
                pending_groups.setdefault(table_reference.casefold(), []).append(row)
            else:
                standalone_rows.append(row)

        grouped_rows = []
        for table_rows in pending_groups.values():
            if len(table_rows) == 1:
                grouped_rows.append(table_rows[0])
                continue

            table_rows.sort(key=lambda row: row["order"].created_at)
            anchor = table_rows[0]["order"]
            order_ids = [row["order"].id for row in table_rows]
            order_numbers = [row["order"].formatted_number for row in table_rows]
            customers = list(dict.fromkeys(
                row["order"].customer_name.strip() for row in table_rows if row["order"].customer_name.strip()
            ))
            notes = [
                f"{row['order'].formatted_number}: {row['order'].notes.strip()}"
                for row in table_rows if row["order"].notes.strip()
            ]
            grouped_rows.append({
                "order": anchor,
                item_key: [item for row in table_rows for item in row[item_key]],
                quantity_key: sum(row[quantity_key] for row in table_rows),
                "order_ids": order_ids,
                "order_numbers_display": " · ".join(order_numbers),
                "ticket_key": f"table:{station}:{'-'.join(map(str, order_ids))}",
                "ticket_label": f"Mesa {anchor.table_reference} · {' · '.join(order_numbers)}",
                "display_total": sum((row["order"].total for row in table_rows), Decimal("0.00")),
                "display_customer": " · ".join(customers) if customers else "Sin nombre",
                "display_notes": " · ".join(notes),
                "payment_pending": any(row["order"].payment_status == Order.PaymentStatus.PENDING for row in table_rows),
                "is_table_group": True,
            })

        return grouped_rows + standalone_rows

    cold_grouped_rows = grouped_table_rows("cold")
    hot_grouped_rows = grouped_table_rows("hot")

    def station_sort_key(row, station):
        order = row["order"]
        status = getattr(order, f"{station}_bar_status")
        completed_at = getattr(order, f"{station}_bar_completed_at")
        if status == Order.BarStatus.COMPLETED:
            return (1, completed_at or order.updated_at, order.created_at)
        return (0, order.created_at, order.created_at)

    cold_rows = sorted(
        (row for row in cold_grouped_rows if row["cold_items"]),
        key=lambda row: station_sort_key(row, "cold"),
    )
    hot_rows = sorted(
        (row for row in hot_grouped_rows if row["hot_items"]),
        key=lambda row: station_sort_key(row, "hot"),
    )
    two_player_rows = []
    for index in range(max(len(cold_rows), len(hot_rows))):
        two_player_rows.append({
            "cold": cold_rows[index] if index < len(cold_rows) else None,
            "hot": hot_rows[index] if index < len(hot_rows) else None,
        })

    return {
        "filter_mode": filter_mode,
        "order_rows": rows,
        "cold_rows": cold_rows,
        "hot_rows": hot_rows,
        "two_player_rows": two_player_rows,
        "cold_count": len(cold_rows),
        "hot_count": len(hot_rows),
    }


@login_required
def kitchen_live(request):
    context = build_kitchen_context(request.GET.get("filter"))
    return JsonResponse({
        "html": render_to_string("orders/_kitchen_board.html", context, request=request),
        # Hora del servidor (ms) para que todos los dispositivos oculten al mismo tiempo
        # aunque el reloj de cada celular esté desfasado.
        "server_now": int(timezone.now().timestamp() * 1000),
    })


@login_required
@require_POST
def kitchen_item_check(request, item_id):
    """Palomea o despalomea un producto de Cocina para todos los dispositivos."""
    try:
        checked = json.loads(request.body or "{}").get("checked")
    except json.JSONDecodeError:
        return JsonResponse({"success": False, "error": "Datos inválidos"}, status=400)
    if not isinstance(checked, bool):
        return JsonResponse({"success": False, "error": "Datos inválidos"}, status=400)
    item = get_object_or_404(OrderItem, pk=item_id)
    if checked and item.kitchen_checked_at is None:
        item.kitchen_checked_at = timezone.now()
    elif not checked:
        item.kitchen_checked_at = None
    item.save(update_fields=["kitchen_checked_at"])
    return JsonResponse({
        "success": True,
        "checked_at": int(item.kitchen_checked_at.timestamp() * 1000) if item.kitchen_checked_at else None,
        "server_now": int(timezone.now().timestamp() * 1000),
    })


@login_required
@require_POST
def update_bar_status(request, order_id):
    """Update the status of a specific bar (cold or hot) for an order."""
    try:
        data = json.loads(request.body)
        bar = data.get("bar")  # "cold" or "hot"
        status = data.get("status")  # "pending" or "completed"
        
        if bar not in ["cold", "hot"]:
            return JsonResponse({"success": False, "error": "Barra no válida"}, status=400)
        
        if status not in Order.BarStatus.values:
            return JsonResponse({"success": False, "error": "Estado no válido"}, status=400)
        
        raw_order_ids = data.get("order_ids") or [order_id]
        if not isinstance(raw_order_ids, list):
            return JsonResponse({"success": False, "error": "La comanda no es válida."}, status=400)
        try:
            order_ids = list(dict.fromkeys(int(candidate) for candidate in raw_order_ids))
        except (TypeError, ValueError):
            return JsonResponse({"success": False, "error": "La comanda no es válida."}, status=400)
        if not order_ids or order_id not in order_ids:
            return JsonResponse({"success": False, "error": "La comanda no es válida."}, status=400)

        with transaction.atomic():
            orders = list(
                Order.objects.select_for_update().prefetch_related("items").filter(id__in=order_ids)
            )
            if len(orders) != len(order_ids):
                return JsonResponse({"success": False, "error": "Uno de los pedidos ya no existe."}, status=404)

            # Una tarjeta agrupada solamente puede cerrar la mesa abierta que la originó.
            if len(orders) > 1:
                table_reference = orders[0].table_reference.strip()
                valid_table_group = (
                    bool(table_reference)
                    and all(
                        order.order_type == Order.OrderType.EAT_IN
                        and order.table_reference.strip().casefold() == table_reference.casefold()
                        and order.operating_date == timezone.localdate()
                        and getattr(order, f"{bar}_bar_status") == Order.BarStatus.PENDING
                        for order in orders
                    )
                )
                if not valid_table_group:
                    return JsonResponse({"success": False, "error": "La mesa ya no está abierta."}, status=400)

            completed_at = timezone.now() if status == Order.BarStatus.COMPLETED else None
            for order in orders:
                station_items = [
                    item for item in order.items.all()
                    if item.preparation_station_snapshot == bar
                ]
                if not station_items:
                    return JsonResponse(
                        {"success": False, "error": "Esta orden no tiene productos para esa barra."},
                        status=400,
                    )

                if bar == "cold":
                    order.cold_bar_status = status
                    order.cold_bar_completed_at = completed_at
                else:
                    order.hot_bar_status = status
                    order.hot_bar_completed_at = completed_at

                order.save(update_fields=[
                    "cold_bar_status", "hot_bar_status",
                    "cold_bar_completed_at", "hot_bar_completed_at", "updated_at",
                ])
                order.items.filter(id__in=[item.id for item in station_items]).update(preparation_status=status)
                order.update_overall_status()

            order = next(order for order in orders if order.id == order_id)
        
        return JsonResponse({
            "success": True,
            "cold_bar_status": order.get_cold_bar_status_display(),
            "hot_bar_status": order.get_hot_bar_status_display(),
            "overall_status": order.get_status_display(),
        })
    
    except json.JSONDecodeError:
        return JsonResponse({"success": False, "error": "Datos inválidos"}, status=400)
    except Exception:
        return JsonResponse({"success": False, "error": "No fue posible actualizar la barra."}, status=500)


# ---------------------------------------------------------------- stock por piezas
def _stock_products():
    return Product.objects.filter(tracks_stock=True).select_related("category").order_by("category__name", "name")


@login_required
def stock_list(request):
    """Productos con stock: piezas que quedan y ajuste rápido (sólo administradores)."""
    products = list(_stock_products())
    return render(request, "orders/stock_list.html", {
        "products": products,
        "out_count": sum(1 for product in products if product.stock_state == "out"),
        "low_count": sum(1 for product in products if product.stock_state == "low"),
        "adjust_modes": STOCK_ADJUST_MODES,
    })


STOCK_ADJUST_MODES = (("add", "Sumar piezas"), ("remove", "Restar piezas"), ("set", "Fijar cantidad exacta"))


@login_required
def stock_product(request, product_id):
    """Historial de un producto: a qué comandas se fueron sus piezas y cada ajuste."""
    product = get_object_or_404(_stock_products(), id=product_id)
    movements = product.stock_movements.select_related("order", "user")
    page = Paginator(movements, 40).get_page(request.GET.get("page"))
    return render(request, "orders/stock_product.html", {
        "product": product, "page": page, "adjust_modes": STOCK_ADJUST_MODES,
    })


@administrator_required
@require_POST
def stock_adjust(request, product_id):
    product = get_object_or_404(_stock_products(), id=product_id)
    try:
        quantity = int(request.POST.get("quantity", ""))
    except (TypeError, ValueError):
        messages.error(request, f"Escribe una cantidad válida para {product.name}.")
    else:
        try:
            product = adjust_stock(
                product, mode=request.POST.get("mode", ""), quantity=quantity,
                user=request.user, note=request.POST.get("note", ""),
            )
        except ValidationError as error:
            messages.error(request, error.messages[0])
        else:
            messages.success(request, f"{product.name}: ahora quedan {product.stock_quantity} piezas.", extra_tags="stock-success")
    next_url = request.POST.get("next", "")
    if url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(next_url)
    return redirect("orders:stock_list")


@administrator_required
def customer_list(request):
    search = request.GET.get("q", "").strip()
    customers = DeliveryCustomer.objects.all()
    if search:
        customers = customers.filter(
            Q(name__icontains=search)
            | Q(phone__icontains=search)
            | Q(street__icontains=search)
            | Q(neighborhood__icontains=search)
        )
    page = Paginator(customers.order_by("name"), 24).get_page(request.GET.get("page"))
    return render(request, "orders/customer_list.html", {"page": page, "search": search})


@administrator_required
def customer_form(request, customer_id=None):
    customer = get_object_or_404(DeliveryCustomer, id=customer_id) if customer_id else None
    form = DeliveryCustomerForm(request.POST or None, instance=customer)
    if request.method == "POST" and form.is_valid():
        saved_customer = form.save()
        messages.success(request, f"El registro de {saved_customer.name} fue guardado.")
        return redirect("orders:customer_list")
    return render(
        request,
        "orders/customer_form.html",
        {"form": form, "customer": customer},
    )


@administrator_required
def customer_delete(request, customer_id):
    customer = get_object_or_404(DeliveryCustomer, id=customer_id)
    if request.method == "POST":
        name = customer.name
        customer.delete()
        messages.success(request, f"El registro de {name} fue eliminado.")
        return redirect("orders:customer_list")
    return render(request, "orders/customer_confirm_delete.html", {"customer": customer})


@administrator_required
def reconciliation_report(request):
    selected_date = parse_date(request.GET.get("date", "")) or timezone.localdate()
    reconciliation, _ = DailyReconciliation.objects.get_or_create(operating_date=selected_date)

    reconciliation_form = DailyReconciliationForm(instance=reconciliation)
    expense_form = ExpenseForm(initial={"operating_date": selected_date})
    form_type = request.POST.get("form_type")
    if request.method == "POST" and form_type == "reconciliation":
        reconciliation_form = DailyReconciliationForm(request.POST, instance=reconciliation)
        if reconciliation_form.is_valid():
            saved = reconciliation_form.save(commit=False)
            saved.operating_date = selected_date
            saved.updated_by = request.user
            saved.save()
            messages.success(request, "La apertura y el cierre fueron guardados.")
            return redirect(f"{reverse('orders:reconciliation')}?date={selected_date.isoformat()}")
    elif request.method == "POST" and form_type == "expense":
        expense_form = ExpenseForm(request.POST)
        if expense_form.is_valid():
            expense = expense_form.save(commit=False)
            expense.operating_date = selected_date
            expense.created_by = request.user
            expense.save()
            messages.success(request, "El gasto fue registrado.")
            return redirect(f"{reverse('orders:reconciliation')}?date={selected_date.isoformat()}")

    completed_orders = Order.objects.filter(
        operating_date=selected_date,
        status=Order.Status.COMPLETED,
    )
    expenses = Expense.objects.filter(operating_date=selected_date).select_related("created_by")
    zero = Decimal("0.00")
    money_field = DecimalField(max_digits=14, decimal_places=2)

    def order_totals(method):
        return completed_orders.filter(payment_method=method).aggregate(
            sales=Coalesce(Sum("total"), zero, output_field=money_field),
            tips=Coalesce(Sum("tip_amount"), zero, output_field=money_field),
        )

    def expense_total(method):
        return expenses.filter(payment_method=method).aggregate(
            total=Coalesce(Sum("amount"), zero, output_field=money_field)
        )["total"]

    cash = order_totals(Order.PaymentMethod.CASH)
    card = order_totals(Order.PaymentMethod.CARD)
    transfer = order_totals(Order.PaymentMethod.TRANSFER)
    # Rentas de juegos: ingreso aparte de los pedidos, siempre en efectivo.
    game_rentals = game_rental_summary(selected_date)
    cash_expenses = expense_total(Expense.PaymentMethod.CASH)
    card_expenses = expense_total(Expense.PaymentMethod.CARD)
    transfer_expenses = expense_total(Expense.PaymentMethod.TRANSFER)
    total_sales = cash["sales"] + card["sales"] + transfer["sales"] + game_rentals["total"]
    total_tips = cash["tips"] + card["tips"] + transfer["tips"]
    total_expenses = cash_expenses + card_expenses + transfer_expenses
    expected = {
        "cash": reconciliation.opening_cash + cash["sales"] + cash["tips"] + game_rentals["total"] - cash_expenses,
        "card": card["sales"] + card["tips"] - card_expenses,
        "transfer": transfer["sales"] + transfer["tips"] - transfer_expenses,
    }
    declared = {
        "cash": reconciliation.closing_cash,
        "card": reconciliation.closing_card,
        "transfer": reconciliation.closing_transfer,
    }
    differences = {
        key: (declared[key] - expected[key]) if declared[key] is not None else None
        for key in expected
    }
    return render(request, "orders/reconciliation_report.html", {
        "selected_date": selected_date,
        "reconciliation": reconciliation,
        "reconciliation_form": reconciliation_form,
        "expense_form": expense_form,
        "expenses": expenses,
        "cash": cash, "card": card, "transfer": transfer,
        "cash_expenses": cash_expenses, "card_expenses": card_expenses,
        "transfer_expenses": transfer_expenses,
        "total_sales": total_sales, "total_tips": total_tips,
        "total_expenses": total_expenses, "net_profit": total_sales - total_expenses,
        "expected": expected, "differences": differences,
        "game_rentals": game_rentals,
    })


@administrator_required
@require_POST
def expense_delete(request, expense_id):
    expense = get_object_or_404(Expense, id=expense_id)
    selected_date = expense.operating_date
    expense.delete()
    messages.success(request, "El gasto fue eliminado.")
    return redirect(f"{reverse('orders:reconciliation')}?date={selected_date.isoformat()}")


@administrator_required
def sales_report(request):
    filter_form = SalesReportFilterForm(request.GET or None)
    today = timezone.localdate()
    date_from = today
    date_to = today

    if filter_form.is_valid():
        filters = filter_form.cleaned_data
        period = filters["period"]
        if period == "yesterday":
            date_from = date_to = today - timedelta(days=1)
        elif period == "week":
            date_from = today - timedelta(days=today.weekday())
        elif period == "month":
            date_from = today.replace(day=1)
        elif period == "custom":
            date_from = filters["date_from"]
            date_to = filters["date_to"]
    else:
        filters = {}

    period_orders = Order.objects.filter(
        operating_date__range=(date_from, date_to)
    )
    completed_orders = period_orders.filter(status=Order.Status.COMPLETED)
    money_field = DecimalField(max_digits=12, decimal_places=2)
    summary = completed_orders.aggregate(
        total_sales=Coalesce(
            Sum("total"), Decimal("0.00"), output_field=money_field
        ),
        completed_count=Count("id"),
        average_order=Coalesce(
            Avg("total"), Decimal("0.00"), output_field=money_field
        ),
    )
    summary["canceled_count"] = period_orders.filter(
        status=Order.Status.CANCELED
    ).count()
    tip_summary = completed_orders.aggregate(
        electronic_tips=Coalesce(
            Sum("tip_amount", filter=Q(payment_method__in=[Order.PaymentMethod.CARD, Order.PaymentMethod.TRANSFER])),
            Decimal("0.00"), output_field=money_field,
        ),
        cash_tips=Coalesce(
            Sum("tip_amount", filter=Q(payment_method=Order.PaymentMethod.CASH)),
            Decimal("0.00"), output_field=money_field,
        ),
        total_tips=Coalesce(Sum("tip_amount"), Decimal("0.00"), output_field=money_field),
    )

    totals_by_type = {
        row["order_type"]: row
        for row in completed_orders.values("order_type").annotate(
            total=Coalesce(
                Sum("total"), Decimal("0.00"), output_field=money_field
            ),
            count=Count("id"),
        )
    }
    maximum_type_total = max(
        (row["total"] for row in totals_by_type.values()),
        default=Decimal("0.00"),
    )
    sales_by_type = []
    for value, label in Order.OrderType.choices:
        row = totals_by_type.get(
            value,
            {"total": Decimal("0.00"), "count": 0},
        )
        bar_width = (
            float(row["total"] / maximum_type_total * 100)
            if maximum_type_total
            else 0
        )
        sales_by_type.append(
            {
                "label": label,
                "total": row["total"],
                "count": row["count"],
                "bar_width": round(bar_width, 2),
            }
        )

    best_selling_products = list(
        OrderItem.objects.filter(
            order__operating_date__range=(date_from, date_to),
            order__status=Order.Status.COMPLETED,
        )
        .values("product_name_snapshot")
        .annotate(
            units_sold=Sum("quantity"),
            sales=Sum("subtotal"),
        )
        .order_by("-units_sold", "product_name_snapshot")[:10]
    )
    maximum_units = max((item["units_sold"] for item in best_selling_products), default=0)
    for rank, product in enumerate(best_selling_products, start=1):
        product["rank"] = rank
        product["bar_width"] = round(product["units_sold"] / maximum_units * 100, 2) if maximum_units else 0

    detail_orders = period_orders.select_related("created_by").annotate(
        item_count=Coalesce(
            Sum("items__quantity"),
            0,
            output_field=IntegerField(),
        )
    )
    if filters:
        if filters["order_type"]:
            detail_orders = detail_orders.filter(order_type=filters["order_type"])
        if filters["status"]:
            detail_orders = detail_orders.filter(status=filters["status"])
        if filters["employee"]:
            detail_orders = detail_orders.filter(
                employee_name_snapshot__icontains=filters["employee"]
            )
        if filters["customer"]:
            detail_orders = detail_orders.filter(
                customer_name__icontains=filters["customer"]
            )
        if filters["order_number"]:
            detail_orders = detail_orders.filter(
                daily_number=filters["order_number"]
            )

    detail_orders = detail_orders.order_by("-created_at")
    paginator = Paginator(detail_orders, 30)
    page = paginator.get_page(request.GET.get("page"))
    query_params = request.GET.copy()
    query_params.pop("page", None)

    return render(
        request,
        "orders/sales_report.html",
        {
            "filter_form": filter_form,
            "date_from": date_from,
            "date_to": date_to,
            "summary": summary,
            "tip_summary": tip_summary,
            "game_rentals": GameRental.objects.filter(operating_date__range=(date_from, date_to)).aggregate(
                count=Count("id"), total=Coalesce(Sum("unit_price"), Decimal("0.00"), output_field=DecimalField(max_digits=14, decimal_places=2)),
            ),
            "sales_by_type": sales_by_type,
            "best_selling_products": best_selling_products,
            "page": page,
            "filter_query": query_params.urlencode(),
        },
    )


@administrator_required
def attendance_report(request):
    today = timezone.localdate()
    date_from = parse_date(request.GET.get("date_from", "")) or today
    date_to = parse_date(request.GET.get("date_to", "")) or date_from
    if date_from > date_to:
        date_from, date_to = date_to, date_from
    if (date_to - date_from).days > 366:
        date_from = date_to - timedelta(days=366)

    selected_employee = request.GET.get("employee", "").strip()
    selected_status = request.GET.get("status", "").strip()
    valid_statuses = {value for value, _label in AttendanceCheckIn.Status.choices}

    check_ins = AttendanceCheckIn.objects.filter(
        work_date__range=(date_from, date_to)
    ).select_related("user")
    if selected_employee.isdigit():
        check_ins = check_ins.filter(user_id=int(selected_employee))
    else:
        selected_employee = ""
    if selected_status in valid_statuses:
        check_ins = check_ins.filter(status=selected_status)
    else:
        selected_status = ""

    summary = check_ins.aggregate(
        total=Count("id"),
        on_time=Count("id", filter=Q(status=AttendanceCheckIn.Status.ON_TIME)),
        late=Count("id", filter=Q(status=AttendanceCheckIn.Status.LATE)),
        no_schedule=Count("id", filter=Q(status=AttendanceCheckIn.Status.NO_SCHEDULE)),
        average_late=Coalesce(
            Avg("late_minutes", filter=Q(status=AttendanceCheckIn.Status.LATE)),
            0.0,
        ),
    )
    summary["without_record"] = None
    if date_from == date_to and not selected_employee and not selected_status:
        checked_user_ids = AttendanceCheckIn.objects.filter(
            work_date=date_from,
            user_id__isnull=False,
        ).values_list("user_id", flat=True)
        summary["without_record"] = get_user_model().objects.filter(
            is_active=True,
        ).exclude(id__in=checked_user_ids).count()

    check_ins = check_ins.order_by("-work_date", "first_check_in_at")
    paginator = Paginator(check_ins, 40)
    page = paginator.get_page(request.GET.get("page"))
    query_params = request.GET.copy()
    query_params.pop("page", None)
    employees = get_user_model().objects.filter(is_active=True).order_by(
        "first_name", "last_name", "username"
    )

    return render(request, "orders/attendance_report.html", {
        "date_from": date_from,
        "date_to": date_to,
        "selected_employee": selected_employee,
        "selected_status": selected_status,
        "status_choices": AttendanceCheckIn.Status.choices,
        "employees": employees,
        "summary": summary,
        "page": page,
        "filter_query": query_params.urlencode(),
    })

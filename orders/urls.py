from django.urls import path

from . import views

app_name = "orders"

urlpatterns = [
    path("ordenar/", views.public_order, name="public_order"),
    path("ordenar/confirmado/<int:order_id>/", views.public_order_success, name="public_success"),
    path("new/", views.order_create, name="create"),
    path("game-rentals/<str:action>/", views.game_rental_change, name="game_rental_change"),
    path(
        "delivery-customer/",
        views.delivery_customer_lookup,
        name="delivery_customer_lookup",
    ),
    path("reports/", views.sales_report, name="reports"),
    path("reports/reconciliation/", views.reconciliation_report, name="reconciliation"),
    path("reports/check-in/", views.attendance_report, name="attendance_report"),
    path("reports/reconciliation/expenses/<int:expense_id>/delete/", views.expense_delete, name="expense_delete"),
    path("customers/", views.customer_list, name="customer_list"),
    path("customers/new/", views.customer_form, name="customer_create"),
    path("customers/<int:customer_id>/edit/", views.customer_form, name="customer_edit"),
    path("customers/<int:customer_id>/delete/", views.customer_delete, name="customer_delete"),
    path("stock/", views.stock_list, name="stock_list"),
    path("stock/<int:product_id>/", views.stock_product, name="stock_product"),
    path("stock/<int:product_id>/adjust/", views.stock_adjust, name="stock_adjust"),
    path("kitchen/", views.kitchen_view, name="kitchen"),
    path("kitchen/live/", views.kitchen_live, name="kitchen_live"),
    path("kitchen/items/<int:item_id>/check/", views.kitchen_item_check, name="kitchen_item_check"),
    path("", views.order_list, name="list"),
    path("live/", views.orders_live, name="live"),
    path("notifications/", views.order_notifications, name="notifications"),
    path("<int:order_id>/attention/", views.order_attention_toggle, name="attention_toggle"),
    path("<int:order_id>/cobrar/", views.order_checkout, name="checkout"),
    path(
        "<int:order_id>/status/",
        views.order_status_update,
        name="status_update",
    ),
    path(
        "<int:order_id>/update-bar-status/",
        views.update_bar_status,
        name="update_bar_status",
    ),
    path(
        "<int:order_id>/edit/",
        views.order_edit,
        name="edit",
    ),
    path(
        "<int:order_id>/",
        views.order_detail,
        name="detail",
    ),
]

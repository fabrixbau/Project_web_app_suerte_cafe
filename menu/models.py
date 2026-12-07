from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models


class Category(models.Model):
    class PreparationStation(models.TextChoices):
        COLD = "cold", "Barra fría"
        HOT = "hot", "Barra caliente"

    name = models.CharField(max_length=100, unique=True)
    preparation_station = models.CharField(
        max_length=10,
        choices=PreparationStation.choices,
        default=PreparationStation.HOT,
    )
    default_packaging_type = models.ForeignKey(
        "PackagingType",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="categories",
    )
    image = models.ImageField(
        upload_to="categories/",
        blank=True,
    )

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "categories"

    def __str__(self):
        return self.name


class PackagingType(models.Model):
    name = models.CharField(max_length=100, unique=True)
    price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "name"]

    def __str__(self):
        return self.name


class Product(models.Model):
    category = models.ForeignKey(
        Category,
        on_delete=models.PROTECT,
        related_name="products",
    )
    name = models.CharField(max_length=150)
    price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(0.01)],
    )
    image = models.ImageField(
        upload_to="products/",
        blank=True,
    )
    image_position_x = models.PositiveSmallIntegerField(default=50, validators=[MaxValueValidator(100)])
    image_position_y = models.PositiveSmallIntegerField(default=50, validators=[MaxValueValidator(100)])
    image_zoom = models.DecimalField(max_digits=3, decimal_places=2, default=1, validators=[MinValueValidator(1), MaxValueValidator(3)])
    description = models.TextField(blank=True)
    is_available = models.BooleanField(default=True)
    is_visible_to_customers = models.BooleanField(
        default=True,
        help_text="Controla si aparece en el menú público del QR.",
    )
    requires_customization = models.BooleanField(
        default=False,
        help_text="Abre la personalización antes de poder agregarlo al pedido.",
    )
    preparation_station = models.CharField(
        max_length=10,
        choices=Category.PreparationStation.choices,
        blank=True,
        default="",
        help_text="Déjalo vacío para utilizar la barra configurada en la categoría.",
    )
    packaging_type = models.ForeignKey(
        PackagingType,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="products",
    )
    # Stock por piezas (p. ej. panqués). Puede quedar en negativo: se permite vender sin
    # piezas y el número negativo indica cuántas se vendieron de más hasta reponer.
    tracks_stock = models.BooleanField(
        default=False,
        help_text="Lleva un conteo de piezas disponibles que baja con cada comanda.",
    )
    stock_quantity = models.IntegerField(default=0)
    low_stock_threshold = models.PositiveIntegerField(
        default=3,
        help_text="Con esta cantidad de piezas o menos se marca como \"quedan pocas\".",
    )

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    @property
    def stock_state(self):
        """'out' (0 o menos), 'low' (en o bajo el límite), 'ok' o None si no lleva stock."""
        if not self.tracks_stock:
            return None
        if self.stock_quantity <= 0:
            return "out"
        if self.stock_quantity <= self.low_stock_threshold:
            return "low"
        return "ok"


    @property
    def effective_packaging_type_id(self):
        return self.packaging_type_id or self.category.default_packaging_type_id

    @property
    def effective_preparation_station(self):
        return self.preparation_station or self.category.preparation_station

class ProductOptionGroup(models.Model):
    class SelectionType(models.TextChoices):
        SINGLE = "single", "Elegir una opción"
        MULTIPLE = "multiple", "Elegir varias opciones"

    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name="option_groups",
    )
    name = models.CharField(max_length=100)
    selection_type = models.CharField(
        max_length=20,
        choices=SelectionType.choices,
        default=SelectionType.SINGLE,
    )
    is_required = models.BooleanField(default=True)
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["product", "name"],
                name="unique_product_option_group_name",
            )
        ]

    def __str__(self):
        return f"{self.product.name} · {self.name}"

    @property
    def has_valid_default(self):
        defaults = sum(1 for option in self.options.all() if option.is_available and option.is_default)
        if self.selection_type == self.SelectionType.SINGLE and defaults > 1:
            return False
        return not self.is_required or defaults >= 1


class BusinessSettings(models.Model):
    singleton_key = models.BooleanField(default=True, unique=True, editable=False)
    automatic_packaging_fee = models.BooleanField(default=True)
    # Renta de juegos de mesa (cobro aparte de los pedidos). Cada renta guarda su precio.
    game_rental_price = models.DecimalField(
        "precio de renta de juego", max_digits=8, decimal_places=2, default=Decimal("5.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
    )

    class Meta:
        verbose_name = "Configuración del negocio"
        verbose_name_plural = "Configuración del negocio"

    @classmethod
    def load(cls):
        settings_object, _ = cls.objects.get_or_create(singleton_key=True)
        return settings_object

    def __str__(self):
        return "Configuración de Suerte Café"


class ProductOption(models.Model):
    group = models.ForeignKey(
        ProductOptionGroup,
        on_delete=models.CASCADE,
        related_name="options",
    )
    name = models.CharField(max_length=100)
    price_adjustment = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
    )
    is_default = models.BooleanField(default=False)
    is_available = models.BooleanField(default=True)
    replacement_pair = models.CharField(max_length=100, blank=True)
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["group", "name"],
                name="unique_product_option_name",
            )
        ]

    def __str__(self):
        return f"{self.group.name} · {self.name}"

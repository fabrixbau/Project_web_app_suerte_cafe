from django import forms

from config.images import optimize_uploaded_image

from .models import BusinessSettings, Category, PackagingType, Product
from .widgets import ProductImageInput


class BusinessSettingsForm(forms.ModelForm):
    class Meta:
        model = BusinessSettings
        fields = ("automatic_packaging_fee",)
        labels = {
            "automatic_packaging_fee": "Agregar cargo automáticamente",
        }


class GameRentalPriceForm(forms.ModelForm):
    class Meta:
        model = BusinessSettings
        fields = ("game_rental_price",)
        labels = {"game_rental_price": "Precio por renta"}


class PackagingTypeForm(forms.ModelForm):
    class Meta:
        model = PackagingType
        fields = ("name", "price", "is_active", "sort_order")
        labels = {
            "name": "Nombre del envase",
            "price": "Precio unitario",
            "is_active": "Disponible",
            "sort_order": "Orden visual",
        }
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "Ej. Envase de comida o vaso"}),
            "price": forms.NumberInput(attrs={"min": "0", "step": "0.50"}),
        }


class CategoryForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._original_packaging_type_id = self.instance.default_packaging_type_id

    class Meta:
        model = Category
        fields = [
            "name",
            "preparation_station",
            "default_packaging_type",
        ]
        labels = {
            "name": "Nombre",
            "preparation_station": "Barra de preparación",
            "default_packaging_type": "Envase automático de la categoría",
        }

    def clean_name(self):
        name = " ".join(self.cleaned_data["name"].split())
        duplicate = Category.objects.filter(name__iexact=name).exclude(
            pk=self.instance.pk
        )
        if duplicate.exists():
            raise forms.ValidationError("Ya existe una categoría con este nombre.")
        return name

    def save(self, commit=True):
        category = super().save(commit=commit)
        if (
            commit
            and category.default_packaging_type_id
            and category.default_packaging_type_id != self._original_packaging_type_id
        ):
            category.products.update(packaging_type=None)
        return category


class ProductForm(forms.ModelForm):
    STOCK_FIELDS = ("tracks_stock", "initial_stock", "low_stock_threshold")

    initial_stock = forms.IntegerField(
        label="¿Cuántas piezas hay?",
        required=False,
        min_value=0,
        widget=forms.NumberInput(attrs={"inputmode": "numeric", "placeholder": "Ej. 10"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Se guarda antes de validar: al validar, el formulario ya copia los datos al producto.
        self.was_tracking_stock = bool(self.instance.pk and self.instance.tracks_stock)

    @property
    def starts_tracking_stock(self):
        return self.cleaned_data.get("tracks_stock") and not self.was_tracking_stock

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("tracks_stock") and not self.was_tracking_stock and cleaned_data.get("initial_stock") is None:
            self.add_error("initial_stock", "Indica cuántas piezas hay para empezar el conteo.")
        return cleaned_data

    class Meta:
        model = Product
        fields = [
            "category",
            "name",
            "price",
            "image",
            "image_position_x",
            "image_position_y",
            "image_zoom",
            "description",
            "is_available",
            "is_visible_to_customers",
            "requires_customization",
            "preparation_station",
            "packaging_type",
            "tracks_stock",
            "low_stock_threshold",
        ]
        labels = {
            "category": "Categoría",
            "name": "Nombre",
            "price": "Precio",
            "image": "Imagen",
            "description": "Descripción",
            "is_available": "Disponible",
            "is_visible_to_customers": "Mostrar a clientes del QR",
            "requires_customization": "Requerir personalización antes de agregar",
            "preparation_station": "Barra de preparación (opcional)",
            "packaging_type": "Envase específico (opcional)",
            "tracks_stock": "Controlar stock",
            "low_stock_threshold": "Avisar \"quedan pocas\" con",
        }
        help_texts = {
            "low_stock_threshold": "Piezas o menos. Ej. con 3, el producto se marca en amarillo al quedar 3.",
        }
        widgets = {
            "description": forms.Textarea(
                attrs={"rows": 3},
            ),
            "image": ProductImageInput(attrs={"accept": "image/*"}),
            "image_position_x": forms.HiddenInput(),
            "image_position_y": forms.HiddenInput(),
            "image_zoom": forms.HiddenInput(),
        }

    def clean_image(self):
        return optimize_uploaded_image(
            self.cleaned_data.get("image"),
            max_dimension=1200,
        )

    def clean_name(self):
        name = " ".join(self.cleaned_data["name"].split())
        if name:
            name = name[0].upper() + name[1:]
        category = self.cleaned_data.get("category")
        if category:
            duplicate = Product.objects.filter(
                category=category,
                name__iexact=name,
            ).exclude(pk=self.instance.pk)
            if duplicate.exists():
                raise forms.ValidationError(
                    "Ya existe un producto con este nombre en la categoría."
                )
        return name



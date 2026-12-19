import datetime
from decimal import Decimal
from functools import wraps

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.db.models import Exists, F, ImageField, OuterRef, Q, Subquery, TextField
from django.shortcuts import redirect
from django.urls import path, reverse
from django.utils.html import format_html
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_POST

from .bot_catalog import BotCatalogError, BotCatalogNotConfigured, refresh_catalog
from .icon_storage import IconUploadError
from .models import (
    BotCatalogSettings,
    Product,
    ProductImage,
    ProductVariant,
    Category,
    Review,
    WhatsAppSettings,
    BankAccount,
    Order,
)
from .storefront import price_in_pkr, website_price, website_price_expression


def reseller_key_status(catalog):
    if catalog and catalog.api_key_ciphertext:
        return "Saved in Admin"
    if settings.BUNNY_BOT_API_KEY:
        return "Using server environment key"
    return "Missing"


# =========================
# Inline Admins
# =========================

class ProductImageInline(admin.TabularInline):
    model = ProductImage
    extra = 1
    fields = ("image", "is_main", "ordering")
    ordering = ("ordering",)


class ReviewInline(admin.TabularInline):
    model = Review
    extra = 0
    readonly_fields = ("created_at",)
    fields = ("customer_name", "rating", "comment", "status", "created_at")


# =========================
# Product Admin
# =========================

class StorefrontImageFilter(admin.SimpleListFilter):
    title = "storefront image"
    parameter_name = "storefront_image"

    def lookups(self, request, model_admin):
        return (("ready", "Image uploaded"), ("missing", "Needs image"))

    def queryset(self, request, queryset):
        if self.value() == "ready":
            return queryset.filter(_has_image=True)
        if self.value() == "missing":
            return queryset.filter(_has_image=False)
        return queryset


class VariantInline(admin.StackedInline):
    model = ProductVariant
    fk_name = 'product'
    extra = 0
    verbose_name = 'variant'
    verbose_name_plural = 'Variants'
    fields = ('source', 'label', ('price_pkr', 'quantity', 'remaining'), 'description', ('position', 'active'))
    readonly_fields = ('remaining',)
    formfield_overrides = {
        TextField: {'widget': forms.Textarea(attrs={'rows': 3})},
    }

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name != 'source':
            return super().formfield_for_foreignkey(db_field, request, **kwargs)
        parent = request.resolver_match.kwargs.get('object_id')
        choices = Product.objects.filter(bot_product_id__isnull=False)
        # Keep previously selected items editable even after the bot removes them.
        choices = choices.filter(Q(bot_active=True) | Q(linked_variants__product_id=parent))
        kwargs['queryset'] = choices.exclude(pk=parent).order_by('title').distinct()
        field = super().formfield_for_foreignkey(db_field, request, **kwargs)
        field.empty_label = 'Manual variant'

        def source_label(product):
            label = f'#{product.bot_product_id} · {product.title}'
            if not product.bot_active:
                return f'{label} (removed)'
            return label if product.status else f'{label} (inactive)'

        field.label_from_instance = source_label
        return field

    @admin.display(description='Available')
    def remaining(self, obj):
        if not obj or not obj.pk:
            return '—'
        if obj.source_id:
            return 'Synced from bot'
        return obj.remaining_stock()


class CircleIconInput(forms.ClearableFileInput):
    template_name = 'admin/product/product/circle_icon.html'


def handle_icon_upload(view):
    @wraps(view)
    def wrapped(self, request, *args, **kwargs):
        try:
            return view(self, request, *args, **kwargs)
        except IconUploadError as exc:
            # Django's admin write transaction has rolled back at this point.
            self.message_user(request, f'Circle icon upload failed. {exc} Changes were not saved.', messages.ERROR)
            return redirect(request.get_full_path())
    return wrapped


class ProductAdminForm(forms.ModelForm):
    text_sources = {'website_title': 'title', 'website_description': 'description'}
    price = forms.DecimalField(
        label='Website price (PKR)', required=False, min_value=Decimal('0.01'),
        max_digits=10, decimal_places=2,
        widget=forms.NumberInput(attrs={'step': '0.01', 'inputmode': 'decimal'}),
    )

    class Meta:
        model = Product
        fields = '__all__'
        labels = {'website_title': 'Title', 'website_description': 'Description'}
        widgets = {
            'website_title': forms.TextInput(attrs={'style': 'width: 100%'}),
            'website_description': forms.Textarea(attrs={'rows': 16, 'style': 'width: 100%'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if 'price' in self.fields:
            converted = price_in_pkr(self.instance.bot_price_usd, getattr(self.instance, '_exchange_rate', None))
            field = self.fields['price']
            field.help_text = 'Set a fixed selling price in PKR. Bot sync will not change it.'
            if converted is not None:
                field.widget.attrs['placeholder'] = f'{converted:.2f}'
                field.help_text += f' Leave blank to use automatic conversion (currently Rs. {converted:,.2f}).'
            else:
                field.help_text += ' Automatic pricing needs a bot price and an exchange rate.'
        for field, original in self.text_sources.items():
            if field not in self.fields:
                continue
            custom = getattr(self.instance, field)
            self.initial[field] = custom or getattr(self.instance, original)
            # Compare against what the editor saw, even if the bot synced during editing.
            self.fields[field].show_hidden_initial = True
            self.fields[field].help_text = (
                'Website edit. Clear and save to restore the latest Telegram text.'
                if custom else 'Synced from Telegram. Edits here apply only to the website.'
            )

    def clean(self):
        data = super().clean()
        for field, original in self.text_sources.items():
            if field not in data:
                continue
            # Browser textareas submit CRLF even when Telegram supplied LF.
            value = data[field].replace('\r\n', '\n')
            source = getattr(self.instance, original).replace('\r\n', '\n').strip()
            data[field] = '' if value == source else value
        return data


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    form = ProductAdminForm
    change_list_template = "admin/product/product/bot_change_list.html"
    formfield_overrides = {ImageField: {"widget": CircleIconInput}}
    list_editable = ("homepage_circle", "circle_icon", "featured", "pinned")
    list_display = (
        "listing_title",
        *list_editable,
        "bot_product_id",
        "price_usd",
        "price_pkr",
        "stock_quantity",
        "listing_state",
    )
    list_filter = (StorefrontImageFilter, "homepage_circle", "featured", "pinned", "bot_active", "status", "categories")
    search_fields = ("title", "website_title", "=bot_product_id")
    filter_horizontal = ("categories",)
    inlines = (VariantInline, ProductImageInline, ReviewInline)
    readonly_fields = (
        "bot_product_id", "bot_warranty_info", "price_usd",
        "stock_quantity", "bot_active", "listing_state",
    )
    fieldsets = (
        ("Telegram product", {
            "fields": ("bot_product_id", "website_title", "website_description", "base_option_label",
                       "bot_warranty_info", "price_usd", "price", "stock_quantity", "bot_active"),
        }),
        ("Storefront listing", {"fields": ("listing_state", "status", *list_editable, "categories")}),
    )
    ordering = ("-created_at",)

    @admin.display(description='Title')
    def listing_title(self, obj):
        return obj.display_title

    def get_list_display(self, request):
        columns = super().get_list_display(request)
        if not self.has_change_permission(request) or "_popup" in request.GET:
            return columns
        return (columns[0], "visibility_button", *columns[1:])

    @admin.display(description="Website", ordering="status")
    def visibility_button(self, obj):
        label = "Make Inactive" if obj.status else "Activate"
        return format_html(
            '<button type="submit" form="product-visibility" name="{}" value="{}" '
            'class="btn btn-sm {} text-nowrap" aria-label="{} · {}">{}</button>',
            "_deactivate" if obj.status else "_activate", obj.pk,
            "btn-outline-danger" if obj.status else "btn-outline-success",
            label, obj.display_title, label,
        )

    def get_queryset(self, request):
        images = ProductImage.objects.filter(product_id=OuterRef("pk"), image__isnull=False).exclude(image="")
        exchange_rate = BotCatalogSettings.objects.filter(pk=1).values("usd_to_pkr")
        return super().get_queryset(request).filter(bot_product_id__isnull=False).annotate(
            _has_image=Exists(images),
            _exchange_rate=Subquery(exchange_rate),
        )

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        if "status" in form.base_fields:
            form.base_fields["status"].label = "Show on website"
            form.base_fields["status"].help_text = (
                "Uncheck to make this product inactive, including as a linked variant. "
                "Publishing a standalone product also requires a Telegram listing and an image."
            )
        if "categories" in form.base_fields and obj and not obj.categories.exists():
            # Telegram imports have no categories until staff assign them.
            form.base_fields["categories"].required = False
        return form

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        # Only write storefront choices so concurrent Telegram updates are preserved.
        editable = ("status", "website_title", "website_description", "base_option_label", "price", *self.list_editable)
        changed = [field for field in editable if field in form.changed_data]
        if changed:
            obj.save(update_fields=[*changed, "updated_at"])

    @admin.display(description="Bot price (USD)", ordering="bot_price_usd", empty_value="—")
    def price_usd(self, obj):
        if obj.bot_price_usd is None:
            return None
        whole, _, fraction = format(obj.bot_price_usd, ",f").partition(".")
        return f"${whole}.{fraction.rstrip('0').ljust(2, '0')}"

    @admin.display(description="Website price (PKR)", ordering=website_price_expression(F('_exchange_rate')),
                   empty_value="Price required")
    def price_pkr(self, obj):
        price = website_price(obj, obj._exchange_rate)
        return f"Rs. {price:,.2f}" if price is not None else None

    @admin.display(description="Bot stock", ordering="stock_count")
    def stock_quantity(self, obj):
        if obj.unlimited_stock:
            return "Unlimited"
        if obj.stock_count is None:
            return "Unknown"
        return f"{obj.stock_count:,}" if obj.stock_count else "0 (out of stock)"

    @admin.display(description="Website listing")
    def listing_state(self, obj):
        if not obj.status:
            return "Inactive"
        if not obj.bot_active:
            return "Removed from bot"
        if not obj._has_image:
            return "Needs image"
        return "Published"

    def set_visibility(self, request, active):
        product = self.get_object(request, request.POST["_activate" if active else "_deactivate"])
        if product is None:
            raise Http404
        if not self.has_change_permission(request, product):
            raise PermissionDenied
        if product.status != active:
            product.status = active
            product.save(update_fields=["status", "updated_at"])
            self.log_change(request, product, [{"changed": {"fields": ["Show on website"]}}])
        self.message_user(request, f"{product.display_title} — {self.listing_state(product)}.", messages.SUCCESS)
        return redirect(request.get_full_path())

    def get_urls(self):
        return [
            path(
                "sync-telegram/",
                self.admin_site.admin_view(require_POST(self.sync_telegram)),
                name="product_product_sync_telegram",
            ),
            *super().get_urls(),
        ]

    def sync_telegram(self, request):
        if not self.has_change_permission(request):
            raise PermissionDenied
        try:
            result = refresh_catalog(force=True)
        except BotCatalogError as exc:
            self.message_user(request, str(exc), level=messages.ERROR)
        else:
            if result.refreshed:
                self.message_user(request, f"Refreshed {result.product_count} Telegram products.", level=messages.SUCCESS)
            else:
                self.message_user(request, "A catalog refresh is already in progress.", level=messages.INFO)
        return redirect(f"{self.admin_site.name}:product_product_changelist")

    @handle_icon_upload
    def changeform_view(self, request, object_id=None, form_url='', extra_context=None):
        return super().changeform_view(request, object_id, form_url, extra_context)

    @handle_icon_upload
    def changelist_view(self, request, extra_context=None):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        if request.method == "POST" and ("_activate" in request.POST or "_deactivate" in request.POST):
            return self.set_visibility(request, active="_activate" in request.POST)
        sync_error = None
        poll_enabled = True
        if request.method == "GET":
            try:
                refresh_catalog()
            except BotCatalogError as exc:
                sync_error = str(exc)
                poll_enabled = not isinstance(exc, BotCatalogNotConfigured)

        catalog = BotCatalogSettings.objects.filter(pk=1).first()
        settings_admin = self.admin_site.get_model_admin(BotCatalogSettings)
        settings_url = None
        if catalog and settings_admin.has_change_permission(request, catalog):
            settings_url = reverse(f"{self.admin_site.name}:product_botcatalogsettings_change", args=[catalog.pk])
        elif not catalog and settings_admin.has_add_permission(request):
            settings_url = reverse(f"{self.admin_site.name}:product_botcatalogsettings_add")

        return super().changelist_view(request, extra_context={
            **(extra_context or {}),
            "bot_catalog": catalog,
            "bot_sync_error": sync_error,
            "bot_poll_enabled": poll_enabled,
            "bot_can_sync": self.has_change_permission(request),
            "bot_settings_url": settings_url,
            "bot_key_status": reseller_key_status(catalog),
        })


class BotCatalogKeyForm(forms.ModelForm):
    reseller_api_key = forms.CharField(
        label="Telegram reseller API key",
        required=False,
        max_length=256,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password", "spellcheck": "false"}),
        help_text="Enter a new key to replace the current one. Leave this blank to keep the current key.",
    )

    @sensitive_variables("key")
    def clean_reseller_api_key(self):
        key = self.cleaned_data["reseller_api_key"]
        if key and any(not 33 <= ord(character) <= 126 for character in key):
            raise forms.ValidationError("Enter a key without spaces or control characters.")
        return key


@admin.register(BotCatalogSettings)
class BotCatalogSettingsAdmin(admin.ModelAdmin):
    readonly_fields = ("api_key_status", "last_synced_at")
    list_display = ("usd_to_pkr", "api_key_status", "last_synced_at")

    @admin.display(description="Reseller API key status")
    def api_key_status(self, obj):
        return reseller_key_status(obj)

    def get_fields(self, request, obj=None):
        key_fields = ("reseller_api_key",) if request.user.is_superuser else ()
        return ("usd_to_pkr", "api_key_status", *key_fields, "last_synced_at")

    def get_form(self, request, obj=None, change=False, **kwargs):
        if request.user.is_superuser:
            kwargs["form"] = BotCatalogKeyForm
        return super().get_form(request, obj, change=change, **kwargs)

    @method_decorator(sensitive_post_parameters("reseller_api_key"))
    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        return super().changeform_view(request, object_id, form_url, extra_context)

    def has_add_permission(self, request):
        return super().has_add_permission(request) and not BotCatalogSettings.objects.filter(pk=1).exists()

    @method_decorator(sensitive_post_parameters("reseller_api_key"))
    def add_view(self, request, form_url="", extra_context=None):
        existing = BotCatalogSettings.objects.filter(pk=1).first()
        if existing and self.has_change_permission(request, existing):
            if request.method == "POST":
                self.message_user(
                    request,
                    "Catalog settings already exist. Enter any changes on the settings page.",
                    level=messages.WARNING,
                )
            return redirect(f"{self.admin_site.name}:product_botcatalogsettings_change", existing.pk)
        return super().add_view(request, form_url, extra_context)

    def has_delete_permission(self, request, obj=None):
        return False

    @sensitive_variables("key")
    def save_model(self, request, obj, form, change):
        changes = {}
        if "usd_to_pkr" in form.changed_data:
            changes["usd_to_pkr"] = obj.usd_to_pkr
        key = form.cleaned_data.get("reseller_api_key")
        if key and request.user.is_superuser:
            obj.set_reseller_api_key(key)
            changes.update(
                api_key_ciphertext=obj.api_key_ciphertext,
                next_refresh_at=obj.next_refresh_at,
                refresh_lease_expires_at=obj.refresh_lease_expires_at,
            )

        if change:
            if changes:
                obj.save(update_fields=tuple(changes))
        else:
            saved, _ = BotCatalogSettings.objects.update_or_create(pk=1, defaults=changes)
            obj.pk = saved.pk


# =========================
# Category Admin
# =========================

@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "status")
    list_filter = ("status",)
    search_fields = ("name",)
    prepopulated_fields = {"slug": ("name",)}


# =========================
# Review Admin
# =========================

@admin.register(Review)
class ReviewAdmin(admin.ModelAdmin):
    list_display = (
        "product",
        "customer_name",
        "rating",
        "status",
        "created_at",
    )
    list_filter = ("status", "rating")
    search_fields = ("customer_name", "product__title")
    readonly_fields = ("created_at",)


# =========================
# WhatsApp Settings (Singleton)
# =========================

@admin.register(WhatsAppSettings)
class WhatsAppSettingsAdmin(admin.ModelAdmin):
    list_display = ("whatsapp_number", "updated_at")

    def has_add_permission(self, request):
        try:
            return not WhatsAppSettings.objects.exists()
        except Exception:
            return True

    def has_delete_permission(self, request, obj=None):
        return False


# =========================
# Bank Account Admin
# =========================

@admin.register(BankAccount)
class BankAccountAdmin(admin.ModelAdmin):
    list_display = (
        "bank_name",
        "account_title",
        "account_number",
        "is_active",
        "created_at",
    )
    list_filter = ("is_active", "bank_name")
    search_fields = ("account_title", "account_number", "iban")
    ordering = ("bank_name", "-created_at")


# =========================
# Order Admin
# =========================

@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "customer_name",
        "product",
        "plan_display",
        "amount",
        "status_badge",
        "payment_proof_preview",
        "created_at",
    )
    list_filter = ("status", "product", "bank_account", "created_at")
    search_fields = (
        "customer_name",
        "customer_email",
        "customer_phone",
        "transaction_id",
        "id",
    )
    readonly_fields = (
        "created_at",
        "updated_at",
        "payment_proof_preview_large", "variant_label", "variant_bot_id",
    )
    fieldsets = (
        ("Customer Information", {
            "fields": (
                "customer_name",
                "customer_email",
                "customer_phone",
                "customer_address",
            )
        }),
        ("Order Details", {
            "fields": (
                "product",
                "plan", "variant_label", "variant_bot_id",
                "amount",
                "bank_account",
            )
        }),
        ("Payment Information", {
            "fields": (
                "transaction_id",
                "payment_proof",
                "payment_proof_preview_large",
            )
        }),
        ("Order Status", {
            "fields": (
                "status",
                "admin_notes",
            )
        }),
        ("Timestamps", {
            "fields": (
                "created_at",
                "updated_at",
            )
        }),
    )
    ordering = ("-created_at",)
    actions = ["mark_as_completed", "mark_as_processing", "mark_as_cancelled"]

    @admin.display(description="Plan")
    def plan_display(self, obj):
        if obj.variant_label:
            return obj.variant_label
        if obj.plan:
            return obj.plan.title
        return "—"

    @admin.display(description="Status")
    def status_badge(self, obj):
        colors = {
            'PENDING': 'orange',
            'PROCESSING': 'blue',
            'COMPLETED': 'green',
            'CANCELLED': 'red',
        }
        color = colors.get(obj.status, 'gray')
        return format_html(
            '<span style="color: white; background-color: {}; padding: 5px 10px; '
            'border-radius: 4px; font-weight: bold;">{}</span>',
            color,
            obj.get_status_display()
        )

    @admin.display(description="Payment Proof")
    def payment_proof_preview(self, obj):
        if obj.payment_proof:
            return format_html(
                '<a href="{}" target="_blank">'
                '<img src="{}" style="max-height: 50px; border-radius: 4px;"/>'
                '</a>',
                obj.payment_proof.url,
                obj.payment_proof.url
            )
        return "No proof uploaded"

    @admin.display(description="Payment Proof (Full Size)")
    def payment_proof_preview_large(self, obj):
        if obj.payment_proof:
            return format_html(
                '<a href="{}" target="_blank">'
                '<img src="{}" style="max-width: 400px; border-radius: 8px;"/>'
                '</a><br/>'
                '<a href="{}" target="_blank" style="margin-top: 10px; display: inline-block; '
                'padding: 5px 10px; background: #007bff; color: white; text-decoration: none; '
                'border-radius: 4px;">Open Full Image</a>',
                obj.payment_proof.url,
                obj.payment_proof.url,
                obj.payment_proof.url
            )
        return "No proof uploaded"

    @admin.action(description="Mark selected orders as Completed")
    def mark_as_completed(self, request, queryset):
        queryset.update(status='COMPLETED')
        self.message_user(request, f"{queryset.count()} orders marked as completed.")

    @admin.action(description="Mark selected orders as Processing")
    def mark_as_processing(self, request, queryset):
        queryset.update(status='PROCESSING')
        self.message_user(request, f"{queryset.count()} orders marked as processing.")

    @admin.action(description="Mark selected orders as Cancelled")
    def mark_as_cancelled(self, request, queryset):
        queryset.update(status='CANCELLED')
        self.message_user(request, f"{queryset.count()} orders marked as cancelled.")


# =========================
# Admin Site Customization
# =========================

# Customize admin site header and title
admin.site.site_header = "Bunny Tools Admin Panel"
admin.site.site_title = "Admin Portal"
admin.site.index_title = "Dashboard"

# Add custom context to admin index
original_index = admin.site.index
def custom_index(request, extra_context=None):
    if extra_context is None:
        extra_context = {}
    
    # Get pending orders count
    pending_orders_count = Order.objects.filter(status='PENDING').count()
    new_orders_today = Order.objects.filter(
        created_at__date=datetime.date.today()
    ).count()
    
    extra_context['pending_orders_count'] = pending_orders_count
    extra_context['new_orders_today'] = new_orders_today
    
    return original_index(request, extra_context)

admin.site.index = custom_index

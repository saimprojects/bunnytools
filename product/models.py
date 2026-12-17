from __future__ import annotations

from base64 import urlsafe_b64encode
from decimal import Decimal

from cryptography.fernet import Fernet, MultiFernet
from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.db import models
from django.core.validators import MinValueValidator
from django.template.defaultfilters import slugify  # type: ignore
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables
from ckeditor.fields import RichTextField  # type: ignore
from cloudinary.models import CloudinaryField
import re
from django.core.exceptions import ValidationError


class Category(models.Model):
    name = models.CharField(max_length=255)
    slug = models.SlugField(unique=True, blank=True)
    status = models.BooleanField(default=True)

    class Meta:
        verbose_name_plural = 'Categories'

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


def circle_icon_storage():
    if getattr(settings, 'CIRCLE_ICON_LOCAL', False):
        return FileSystemStorage()
    from .icon_storage import CircleIconStorage
    return CircleIconStorage()


class Product(models.Model):
    title = models.CharField(max_length=255)
    description = RichTextField()
    website_title = models.CharField(max_length=255, blank=True, default='', db_default='')
    website_description = models.TextField(blank=True, default='', db_default='')
    base_option_label = models.CharField(
        max_length=255, blank=True, default='', db_default='',
        help_text='Label for the original bot offer when variants exist, e.g. 1 month.',
    )
    price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    categories = models.ManyToManyField(Category, related_name='products')
    status = models.BooleanField(default=True)
    homepage_circle = models.BooleanField('Homepage Circle', default=False, db_default=False)
    circle_icon = models.ImageField(
        'Circle icon', upload_to='circle-icons/', storage=circle_icon_storage,
        max_length=255, blank=True, null=True,
        help_text='Optional. The homepage circle uses this icon if uploaded, otherwise it uses the product image.',
    )
    featured = models.BooleanField('Featured', default=False, db_default=False)
    pinned = models.BooleanField('Pin on Tools', default=False, db_default=False)
    bot_product_id = models.PositiveBigIntegerField(null=True, blank=True, unique=True, editable=False)
    bot_price_usd = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True, editable=False)
    stock_count = models.PositiveIntegerField(null=True, blank=True, editable=False)
    unlimited_stock = models.BooleanField(default=False, editable=False)
    bot_active = models.BooleanField(default=False, editable=False)
    bot_warranty_info = models.TextField(blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return self.title

    @property
    def display_title(self):
        return self.website_title or self.title

    @property
    def display_description(self):
        return self.website_description or self.description

    def main_image(self) -> str | None:
        main = self.images.filter(is_main=True).first() or self.images.first()
        return main.image.url if main else None


class ProductVariant(models.Model):
    product = models.ForeignKey(Product, related_name='variants', on_delete=models.CASCADE)
    source = models.ForeignKey(
        Product, related_name='linked_variants', on_delete=models.PROTECT, null=True, blank=True,
        verbose_name='Bot product', help_text='Choose a bot product to sync its price and stock, or leave blank for manual.',
    )
    label = models.CharField(max_length=255, blank=True, help_text='Required for manual options. Defaults to the linked title.')
    description = models.TextField(blank=True, help_text='Optional website description for this option.')
    price_pkr = models.DecimalField('Manual price (PKR)', max_digits=10, decimal_places=2, blank=True, null=True,
                                    validators=[MinValueValidator(Decimal('0.01'))])
    quantity = models.PositiveIntegerField(
        'Manual quantity', blank=True, null=True,
        help_text='Total units allocated. Each non-cancelled website order uses one unit.',
    )
    position = models.PositiveIntegerField(default=0)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ['position', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['product', 'source'], name='unique_bot_variant'),
            models.CheckConstraint(condition=~models.Q(product=models.F('source')), name='variant_not_parent'),
        ]

    @property
    def display_label(self):
        return self.label or (self.source.display_title if self.source_id else '')

    def clean(self):
        super().clean()
        if self.source_id:
            if self.source_id == self.product_id:
                raise ValidationError({'source': 'The original product is already an option.'})
            if self.source.bot_product_id is None:
                raise ValidationError({'source': 'Choose a Telegram product.'})
            if self.price_pkr is not None or self.quantity is not None:
                raise ValidationError('Leave both manual fields empty when using a bot product.')
        elif not self.label.strip() or self.price_pkr is None or self.quantity is None:
            raise ValidationError('Manual variants need a label, PKR price and quantity.')
        if self.pk and type(self).objects.filter(pk=self.pk, orders__isnull=False).exclude(source_id=self.source_id).exists():
            raise ValidationError('This option has orders. Disable it and create a new option to change its source.')

    def remaining_stock(self):
        reserved = getattr(self, 'reserved', None)
        if reserved is None:
            reserved = self.orders.exclude(status='CANCELLED').count()
        return max(0, (self.quantity or 0) - reserved)

    def __str__(self):
        return self.display_label


class BotCatalogSettings(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    api_key_ciphertext = models.BinaryField(null=True, editable=False)
    usd_to_pkr = models.DecimalField(
        max_digits=10,
        decimal_places=4,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.0001'))],
        help_text='Set how many Pakistani rupees equal one US dollar for the storefront.',
    )
    last_synced_at = models.DateTimeField(null=True, blank=True, editable=False)
    next_refresh_at = models.DateTimeField(null=True, blank=True, editable=False)
    refresh_lease_expires_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        verbose_name = 'Bot catalog settings'
        verbose_name_plural = 'Bot catalog settings'
        constraints = [
            models.CheckConstraint(condition=models.Q(pk=1), name='single_bot_catalog_settings'),
            models.CheckConstraint(
                condition=models.Q(usd_to_pkr__isnull=True) | models.Q(usd_to_pkr__gt=0),
                name='positive_catalog_exchange_rate',
            ),
        ]

    @classmethod
    def load(cls):
        catalog, _ = cls.objects.get_or_create(pk=1)
        return catalog

    @staticmethod
    def _reseller_key_cipher(secret):
        digest = salted_hmac('product.bot-reseller-key.v1', '', secret=secret, algorithm='sha256').digest()
        return Fernet(urlsafe_b64encode(digest))

    @sensitive_variables('value')
    def set_reseller_api_key(self, value):
        self.api_key_ciphertext = self._reseller_key_cipher(settings.SECRET_KEY).encrypt(value.encode('utf-8'))
        self.next_refresh_at = None
        self.refresh_lease_expires_at = None

    def get_reseller_api_key(self):
        if not self.api_key_ciphertext:
            return None
        secrets = [settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS]
        cipher = MultiFernet([self._reseller_key_cipher(secret) for secret in secrets])
        return cipher.decrypt(bytes(self.api_key_ciphertext)).decode('utf-8')

    def __str__(self):
        return 'Bot catalog settings'


class ProductImage(models.Model):
    product = models.ForeignKey(
        Product,
        related_name='images',
        on_delete=models.CASCADE
    )
    image = CloudinaryField('image')
    is_main = models.BooleanField(default=False)
    ordering = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['ordering']

    def save(self, *args, **kwargs):
        if self.is_main:
            ProductImage.objects.filter(
                product=self.product,
                is_main=True
            ).exclude(pk=self.pk).update(is_main=False)

        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"Image for {self.product.title}"


class ProductPlan(models.Model):
    product = models.ForeignKey(
        Product,
        related_name='plans',
        on_delete=models.CASCADE
    )
    title = models.CharField(max_length=100)
    duration_months = models.PositiveIntegerField()
    price = models.DecimalField(max_digits=10, decimal_places=2)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['duration_months']
        unique_together = ('product', 'duration_months')

    def __str__(self):
        return f"{self.product.title} - {self.title}"


class Review(models.Model):
    product = models.ForeignKey(Product, related_name='reviews', on_delete=models.CASCADE)
    customer_name = models.CharField(max_length=255)
    rating = models.PositiveIntegerField(default=5)
    comment = models.TextField(blank=True)
    status = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self) -> str:
        return f"{self.customer_name} on {self.product.title}"


def validate_pk_whatsapp(value: str):
    if not re.fullmatch(r"^\+92\d{10}$", value):
        raise ValidationError(
            "WhatsApp number must be in format: +92XXXXXXXXXX"
        )


class WhatsAppSettings(models.Model):
    whatsapp_number = models.CharField(
        max_length=13,
        validators=[validate_pk_whatsapp],
        help_text="Format: +92XXXXXXXXXX"
    )
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    def __str__(self):
        return self.whatsapp_number


class BankAccount(models.Model):
    BANK_CHOICES = [
        ('HBL', 'Habib Bank Limited'),
        ('UBL', 'United Bank Limited'),
        ('ABL', 'Allied Bank Limited'),
        ('NBP', 'National Bank of Pakistan'),
        ('BAF', 'Bank Alfalah'),
        ('EASYPAISA', 'Easypaisa'),
        ('JAZZCASH', 'JazzCash'),
        ('SADAPAY', 'Sadapay'),
        ('NAYAPAY', 'Nayapay'),
        ('Binance', 'Binance'),
        ('Others', 'Others'),
    ]
    
    bank_name = models.CharField(max_length=20, choices=BANK_CHOICES)
    account_title = models.CharField(max_length=255)
    account_number = models.CharField(max_length=50)
    iban = models.CharField(max_length=50, blank=True, help_text="Optional IBAN number")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['bank_name']
        verbose_name = "Bank Account"
        verbose_name_plural = "Bank Accounts"

    def __str__(self):
        return f"{self.get_bank_name_display()} - {self.account_title} ({self.account_number})"


class Order(models.Model):
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('PROCESSING', 'Processing'),
        ('COMPLETED', 'Completed'),
        ('CANCELLED', 'Cancelled'),
    ]
    
    customer_name = models.CharField(max_length=255)
    customer_email = models.EmailField()
    customer_phone = models.CharField(max_length=20)
    customer_address = models.TextField(blank=True)
    
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='orders')
    plan = models.ForeignKey(ProductPlan, on_delete=models.SET_NULL, null=True, blank=True, related_name='orders')
    
    variant = models.ForeignKey(ProductVariant, on_delete=models.SET_NULL, null=True, blank=True, related_name='orders')
    variant_label = models.CharField(max_length=255, blank=True, default='', db_default='', editable=False)
    variant_bot_id = models.PositiveBigIntegerField(null=True, editable=False)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    
    bank_account = models.ForeignKey(BankAccount, on_delete=models.SET_NULL, null=True, related_name='orders')
    transaction_id = models.CharField(max_length=255, help_text="Transaction ID / Reference Number")
    
    payment_proof = CloudinaryField('payment_proof', help_text="Upload screenshot of payment")
    
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='PENDING')
    admin_notes = models.TextField(blank=True, help_text="Internal notes about this order")
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = "Order"
        verbose_name_plural = "Orders"

    def __str__(self):
        return f"Order #{self.id} - {self.customer_name} - {self.product.title}"

"""
Serializers to convert model instances into JSON for API responses and
to validate incoming data for creation and updates.
"""
from decimal import Decimal

from rest_framework import serializers
from rest_framework.exceptions import APIException

from .bot_catalog import BotCatalogError
from .models import (
    Category,
    Product,
    ProductImage,
    Review,
    WhatsAppSettings,
    ProductPlan,
    BankAccount,
    Order,
)
from .storefront import live_offer, offer_state, price_in_pkr, storefront_products


class CategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = ['id', 'name', 'slug']


class ProductImageSerializer(serializers.ModelSerializer):
    image = serializers.SerializerMethodField()

    class Meta:
        model = ProductImage
        fields = ['id', 'image', 'is_main', 'ordering']

    def get_image(self, obj):
        if obj.image:
            return obj.image.url
        return None


class ReviewSerializer(serializers.ModelSerializer):
    class Meta:
        model = Review
        fields = [
            'id',
            'customer_name',
            'rating',
            'comment',
            'created_at',
        ]


class ProductPlanSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductPlan
        fields = [
            'id',
            'title',
            'duration_months',
            'price',
        ]


class ProductSerializer(serializers.ModelSerializer):
    images = ProductImageSerializer(many=True, read_only=True)
    reviews = ReviewSerializer(many=True, read_only=True)
    categories = CategorySerializer(many=True, read_only=True)
    plans = ProductPlanSerializer(many=True, read_only=True)
    main_image = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = [
            'id',
            'title',
            'description',
            'price',
            'status',
            'categories',
            'images',
            'main_image',
            'reviews',
            'plans',
            'created_at',
            'updated_at',
        ]

    def get_main_image(self, obj):
        images = [image for image in obj.images.all() if image.image]
        main = next((image for image in images if image.is_main), images[0] if images else None)
        return main.image.url if main else None


class BotProductSerializer(ProductSerializer):
    warranty_info = serializers.CharField(source='bot_warranty_info', read_only=True)

    class Meta(ProductSerializer.Meta):
        fields = [field for field in ProductSerializer.Meta.fields if field != 'plans'] + [
            'warranty_info', 'homepage_circle', 'featured', 'pinned',
        ]

    plans = None

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data.update(offer_state(
            price_in_pkr(instance.bot_price_usd, self.context['usd_to_pkr']),
            instance.stock_count,
            instance.unlimited_stock,
        ))
        return data


class HomepageProductSerializer(ProductSerializer):
    price = serializers.SerializerMethodField()

    class Meta(ProductSerializer.Meta):
        fields = [
            'id', 'title', 'main_image', 'homepage_circle', 'circle_icon', 'featured',
            'price', 'stock_count', 'unlimited_stock',
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not data['homepage_circle']:
            data['circle_icon'] = None
        elif data['circle_icon'] and data['circle_icon'].startswith('http://res.cloudinary.com/'):
            data['circle_icon'] = data['circle_icon'].replace('http://', 'https://', 1)
        return data

    def get_price(self, obj):
        price = price_in_pkr(obj.bot_price_usd, self.context['usd_to_pkr'])
        return format(price, '.2f') if price is not None else None


class InventoryUnavailable(APIException):
    status_code = 503
    default_detail = 'Stock and price could not be verified. Please try again shortly.'


class WhatsAppSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = WhatsAppSettings
        fields = ['whatsapp_number']


class BankAccountSerializer(serializers.ModelSerializer):
    bank_name_display = serializers.CharField(source='get_bank_name_display', read_only=True)
    
    class Meta:
        model = BankAccount
        fields = [
            'id',
            'bank_name',
            'bank_name_display',
            'account_title',
            'account_number',
            'iban',
            'is_active',
        ]


class OrderCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Order
        fields = [
            'customer_name',
            'customer_email',
            'customer_phone',
            'customer_address',
            'product',
            'plan',
            'amount',
            'bank_account',
            'transaction_id',
            'payment_proof',
        ]

    def validate(self, data):
        product = data['product']
        if not storefront_products().filter(pk=product.pk).exists():
            raise serializers.ValidationError({'product': 'This product is unavailable.'})
        if data.get('plan') is not None:
            raise serializers.ValidationError({'plan': 'This product uses its listed price.'})

        try:
            offer = live_offer(product)
        except BotCatalogError as exc:
            raise InventoryUnavailable() from exc

        if not offer['in_stock']:
            if offer['stock_count'] is None:
                raise InventoryUnavailable()
            raise serializers.ValidationError({'product': 'This product is out of stock.'})
        if not offer['can_purchase']:
            raise serializers.ValidationError({'amount': 'Pricing is unavailable. Please contact support.'})
        if data['amount'] != Decimal(offer['price']):
            raise serializers.ValidationError({'amount': 'The price changed. Return to the product page to check the current price.'})
        return data


class OrderSerializer(serializers.ModelSerializer):
    product_details = ProductSerializer(source='product', read_only=True)
    plan_details = ProductPlanSerializer(source='plan', read_only=True)
    bank_account_details = BankAccountSerializer(source='bank_account', read_only=True)
    payment_proof_url = serializers.SerializerMethodField()
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    
    class Meta:
        model = Order
        fields = [
            'id',
            'customer_name',
            'customer_email',
            'customer_phone',
            'customer_address',
            'product',
            'product_details',
            'plan',
            'plan_details',
            'amount',
            'bank_account',
            'bank_account_details',
            'transaction_id',
            'payment_proof',
            'payment_proof_url',
            'status',
            'status_display',
            'admin_notes',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['status', 'admin_notes']
    
    def get_payment_proof_url(self, obj):
        if obj.payment_proof:
            return obj.payment_proof.url
        return None


class OrderStatusUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Order
        fields = ['status', 'admin_notes']

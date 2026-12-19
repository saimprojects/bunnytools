"""
Serializers to convert model instances into JSON for API responses and
to validate incoming data for creation and updates.
"""
from decimal import Decimal

from django.db import transaction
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
    ProductVariant,
    BankAccount,
    Order,
)
from .storefront import live_offer, offer_state, storefront_products, variant_details, variant_options, website_price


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
    title = serializers.CharField(source='display_title', read_only=True)
    description = serializers.CharField(source='display_description', read_only=True)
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
            website_price(instance, self.context['usd_to_pkr']),
            instance.stock_count,
            instance.unlimited_stock,
        ))
        return data


class ProductCardSerializer(BotProductSerializer):
    rating = serializers.FloatField(read_only=True)
    review_count = serializers.IntegerField(read_only=True)

    class Meta(BotProductSerializer.Meta):
        fields = ['id', 'title', 'price', 'main_image', 'categories', 'rating', 'review_count']

    def get_main_image(self, obj):
        return obj.card_image.url if obj.card_image else None


class ProductDetailSerializer(BotProductSerializer):
    variants = serializers.SerializerMethodField()

    class Meta(BotProductSerializer.Meta):
        fields = [*BotProductSerializer.Meta.fields, 'base_option_label', 'variants']

    def get_variants(self, obj):
        return [variant_details(item, self.context['usd_to_pkr']) for item in variant_options(obj)]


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
        price = website_price(obj, self.context['usd_to_pkr'])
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
    variant = serializers.IntegerField(required=False, min_value=1, max_value=2**63 - 1, write_only=True)

    class Meta:
        model = Order
        fields = [
            'customer_name',
            'customer_email',
            'customer_phone',
            'customer_address',
            'product',
            'plan',
            'variant',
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

        variant_id = data.pop('variant', None)
        variant = None
        if variant_id is not None:
            variant = variant_options(product).filter(pk=variant_id).first()
            if variant is None:
                raise serializers.ValidationError({'variant': 'This option is unavailable. Choose another option.'})
            data.update(variant=variant, variant_label=variant.display_label,
                        variant_bot_id=variant.source.bot_product_id if variant.source_id else None)
        elif variant_options(product).exists():
            data.update(variant_label=product.base_option_label or product.display_title,
                        variant_bot_id=product.bot_product_id)
        try:
            offer = live_offer(product, variant)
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

    def create(self, validated_data):
        variant = validated_data.get('variant')
        if variant is None:
            return super().create(validated_data)
        # Serialize reservations for the final manual unit. Never hold a lock during the bot request.
        with transaction.atomic():
            current = ProductVariant.objects.select_for_update().filter(
                pk=variant.pk, product=validated_data['product'], source_id=variant.source_id, active=True,
            ).first()
            if not current or current.display_label != validated_data['variant_label']:
                raise serializers.ValidationError({'variant': 'The option changed. Please refresh the page.'})
            if current.source_id:
                if (not current.source.status or not current.source.bot_active
                        or current.source.bot_product_id != validated_data['variant_bot_id']):
                    raise serializers.ValidationError({'variant': 'This option is no longer available.'})
            elif current.price_pkr != validated_data['amount'] or current.remaining_stock() < 1:
                raise serializers.ValidationError({'variant': 'Price or stock changed. Please refresh the page.'})
            return super().create(validated_data)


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
            'variant', 'variant_label',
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
        read_only_fields = ['status', 'admin_notes', 'variant', 'variant_label']
    
    def get_payment_proof_url(self, obj):
        if obj.payment_proof:
            return obj.payment_proof.url
        return None


class OrderStatusUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Order
        fields = ['status', 'admin_notes']

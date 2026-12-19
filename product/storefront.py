from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Count, DecimalField, Exists, ExpressionWrapper, F, OuterRef, Q
from django.db.models.functions import Coalesce, Round

from .bot_catalog import fetch_bot_product
from .models import BotCatalogSettings, Product, ProductImage


ORDER_AMOUNT_LIMIT = Decimal('99999999.99')


def storefront_products():
    images = ProductImage.objects.filter(product_id=OuterRef('pk'), image__isnull=False).exclude(image='')
    return Product.objects.filter(
        Exists(images),
        bot_product_id__isnull=False,
        bot_active=True,
        status=True,
    )


def current_exchange_rate():
    return BotCatalogSettings.objects.filter(pk=1).values_list('usd_to_pkr', flat=True).first()


def price_in_pkr(price_usd, usd_to_pkr):
    if price_usd is None or usd_to_pkr is None or usd_to_pkr <= 0:
        return None
    return (price_usd * usd_to_pkr).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def website_price(product, rate, *, live_usd=None):
    if product.price is not None:
        return product.price
    return price_in_pkr(product.bot_price_usd if live_usd is None else live_usd, rate)


def website_price_expression(rate):
    """Match website_price for SQL price filters and ordering."""
    money = DecimalField(max_digits=22, decimal_places=10)
    converted = ExpressionWrapper(F('bot_price_usd') * rate, output_field=money)
    return Coalesce('price', Round(converted, precision=2), output_field=money)


def offer_state(price, stock_count, unlimited_stock):
    in_stock = unlimited_stock or (stock_count is not None and stock_count > 0)
    return {
        'price': format(price, '.2f') if price is not None else None,
        'stock_count': stock_count,
        'unlimited_stock': unlimited_stock,
        'in_stock': in_stock,
        'can_purchase': in_stock and price is not None and 0 < price <= ORDER_AMOUNT_LIMIT,
    }


def variant_options(product):
    return product.variants.filter(active=True).filter(
        Q(source__isnull=True) | Q(source__status=True, source__bot_active=True, source__bot_product_id__isnull=False)
    ).select_related('source').annotate(
        reserved=Count('orders', filter=~Q(orders__status='CANCELLED'))
    )


def variant_details(variant, rate):
    source = variant.source
    if source:
        state = offer_state(website_price(source, rate), source.stock_count, source.unlimited_stock)
    else:
        state = offer_state(variant.price_pkr, variant.remaining_stock(), False)
    return {
        'id': variant.pk,
        'label': variant.display_label,
        'description': variant.description or (source.display_description if source else ''),
        'warranty_info': source.bot_warranty_info if source else '',
        **state,
    }


def live_offer(product, variant=None):
    if variant is not None:
        if not variant.source_id:
            return offer_state(variant.price_pkr, variant.remaining_stock(), False)
        product = variant.source
    offer = fetch_bot_product(product.bot_product_id)
    if offer is None:
        return offer_state(None, 0, False)
    return offer_state(
        website_price(product, current_exchange_rate(), live_usd=offer.price_usd),
        offer.stock_count,
        offer.unlimited_stock,
    )

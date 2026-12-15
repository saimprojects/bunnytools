from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Exists, OuterRef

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


def offer_state(price, stock_count, unlimited_stock):
    in_stock = unlimited_stock or (stock_count is not None and stock_count > 0)
    return {
        'price': format(price, '.2f') if price is not None else None,
        'stock_count': stock_count,
        'unlimited_stock': unlimited_stock,
        'in_stock': in_stock,
        'can_purchase': in_stock and price is not None and 0 < price <= ORDER_AMOUNT_LIMIT,
    }


def live_offer(product):
    offer = fetch_bot_product(product.bot_product_id)
    if offer is None:
        return offer_state(None, 0, False)
    return offer_state(
        price_in_pkr(offer.price_usd, current_exchange_rate()),
        offer.stock_count,
        offer.unlimited_stock,
    )

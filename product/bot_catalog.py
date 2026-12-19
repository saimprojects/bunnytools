import json
import logging
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from time import monotonic
from threading import Lock, Thread

import requests
from cryptography.fernet import InvalidToken
from django.conf import settings
from django.db import connections, transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .models import BotCatalogSettings, Product


PRODUCTS_URL = 'https://bunnytoolsbot.tech/api/v1/products'
REFRESH_INTERVAL = timedelta(seconds=60)
_refresh_lock = Lock()
_next_check = 0
REFRESH_LEASE = timedelta(seconds=30)
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
HTTP_TIMEOUT = (2, 4)
MAX_BODY_SECONDS = 8
MAX_PRODUCT_ID = 2**63 - 1
MAX_STOCK = 2**31 - 1
USD_PRECISION = Decimal('0.000001')
MAX_USD = Decimal('999999.999999')


class BotCatalogError(Exception):
    """Catalog availability or response error safe to present to staff."""


class BotCatalogNotConfigured(BotCatalogError):
    pass


@dataclass(frozen=True)
class BotProduct:
    id: int
    title: str
    description: str
    price_usd: Decimal
    stock_count: int | None
    unlimited_stock: bool
    warranty_info: str


@dataclass(frozen=True)
class CatalogRefreshResult:
    refreshed: bool
    product_count: int | None = None


def _api_key(catalog):
    if catalog and catalog.api_key_ciphertext:
        try:
            return catalog.get_reseller_api_key()
        except InvalidToken:
            raise BotCatalogError('The saved reseller API key could not be read. Replace it in Bot catalog settings.') from None
    if settings.BUNNY_BOT_API_KEY:
        return settings.BUNNY_BOT_API_KEY
    raise BotCatalogNotConfigured('Add the reseller API key in Bot catalog settings to sync Telegram products.')


def _read_response(response):
    deadline = monotonic() + MAX_BODY_SECONDS
    body = bytearray()
    for chunk in response.iter_content(chunk_size=8192):
        if monotonic() >= deadline:
            raise BotCatalogError('The Telegram catalog response timed out.')
        if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
            raise BotCatalogError('The Telegram catalog response is too large.')
        body.extend(chunk)
    return json.loads(body, parse_float=Decimal)


@sensitive_variables('api_key')
def _read_catalog(api_key):
    try:
        with requests.get(
            PRODUCTS_URL,
            headers={'X-API-Key': api_key, 'Accept': 'application/json'},
            timeout=HTTP_TIMEOUT,
            allow_redirects=False,
            stream=True,
        ) as response:
            if response.status_code in (401, 403):
                raise BotCatalogError('The Telegram catalog rejected the reseller API key.')
            if response.status_code != 200:
                raise BotCatalogError('The Telegram catalog is temporarily unavailable.')
            payload = _read_response(response)
    except requests.RequestException:
        raise BotCatalogError('Unable to reach the Telegram catalog.') from None
    except (ValueError, InvalidOperation):
        raise BotCatalogError('The Telegram catalog returned invalid JSON.') from None

    if not isinstance(payload, dict) or not isinstance(payload.get('products'), list):
        raise BotCatalogError('The Telegram catalog did not return a products list.')
    if payload.get('status') == 'error' or payload.get('success') is False:
        raise BotCatalogError('The Telegram catalog is temporarily unavailable.')
    total = _parse_integer(payload.get('count', payload.get('total')), MAX_PRODUCT_ID)
    if payload.get('next') or payload.get('has_more') is True or (
        total is not None and total > len(payload['products'])
    ):
        raise BotCatalogError('The Telegram catalog returned an incomplete list.')

    products = {}
    for item in payload['products']:
        product = _parse_product(item)
        if product.id in products:
            raise BotCatalogError('The Telegram catalog returned duplicate product IDs.')
        products[product.id] = product
    return products


def _parse_integer(value, maximum):
    if isinstance(value, str) and len(value) <= 19 and value.isascii() and value.isdecimal():
        value = int(value)
    return value if type(value) is int and 0 <= value <= maximum else None


def _parse_price(value):
    if isinstance(value, bool) or not isinstance(value, (int, str, Decimal)):
        raise BotCatalogError('The Telegram catalog returned an invalid USD price.')
    if isinstance(value, str) and len(value) > 32:
        raise BotCatalogError('The Telegram catalog returned an invalid USD price.')
    try:
        value = Decimal(value)
        if value.is_finite() and 0 <= value <= MAX_USD and value.quantize(USD_PRECISION) == value:
            return value
    except InvalidOperation:
        pass
    raise BotCatalogError('The Telegram catalog returned an invalid USD price.')


def _optional_text(value):
    if value is None:
        return ''
    if not isinstance(value, str) or '\x00' in value:
        raise BotCatalogError('The Telegram catalog returned invalid product text.')
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        raise BotCatalogError('The Telegram catalog returned invalid product text.') from None
    return value


def _parse_product(item):
    if not isinstance(item, dict):
        raise BotCatalogError('The Telegram catalog returned an invalid product.')
    product_id = _parse_integer(item.get('product_id', item.get('id')), MAX_PRODUCT_ID)
    title = _optional_text(item.get('name'))
    if not product_id or not title.strip() or len(title) > 255:
        raise BotCatalogError('The Telegram catalog returned a product without a valid ID or name.')

    stock = item.get('stock_count')
    stock_count = _parse_integer(stock, MAX_STOCK)
    unlimited = stock_count is None and (
        item.get('unlimited_stock') is True
        or (isinstance(stock, str) and stock.strip().lower() in {'∞', 'unlimited', 'infinite'})
    )
    return BotProduct(
        id=product_id,
        title=title,
        description=_optional_text(item.get('description')),
        price_usd=_parse_price(item.get('base_price', item.get('price'))),
        stock_count=stock_count,
        unlimited_stock=unlimited,
        warranty_info=_optional_text(item.get('warranty_info')),
    )


def fetch_bot_product(bot_product_id):
    """Get current upstream price and availability with no cache or upstream writes."""
    catalog = BotCatalogSettings.objects.only('api_key_ciphertext').filter(pk=1).first()
    return _read_catalog(_api_key(catalog)).get(bot_product_id)


def _reserve_refresh(force):
    existing = BotCatalogSettings.objects.only('api_key_ciphertext', 'next_refresh_at').filter(pk=1).first()
    _api_key(existing)
    if not force and existing and existing.next_refresh_at and existing.next_refresh_at > timezone.now():
        return None
    with transaction.atomic():
        catalog, _ = BotCatalogSettings.objects.select_for_update().get_or_create(pk=1)
        now = timezone.now()
        if catalog.refresh_lease_expires_at and catalog.refresh_lease_expires_at > now:
            return None
        if not force and catalog.next_refresh_at and catalog.next_refresh_at > now:
            return None

        key = _api_key(catalog)
        catalog.refresh_lease_expires_at = now + REFRESH_LEASE
        catalog.next_refresh_at = now + REFRESH_INTERVAL
        catalog.save(update_fields=['refresh_lease_expires_at', 'next_refresh_at'])
        return catalog.refresh_lease_expires_at, key


def _write_products(snapshot, now):
    existing = Product.objects.in_bulk(snapshot, field_name='bot_product_id')
    new_products = []
    changed_products = []
    for product in snapshot.values():
        fields = {
            'title': product.title,
            'description': product.description,
            'bot_price_usd': product.price_usd,
            'stock_count': product.stock_count,
            'unlimited_stock': product.unlimited_stock,
            'bot_active': True,
            'bot_warranty_info': product.warranty_info,
        }
        current = existing.get(product.id)
        if current is None:
            new_products.append(Product(bot_product_id=product.id, **fields))
        elif any(getattr(current, name) != value for name, value in fields.items()):
            for name, value in fields.items():
                setattr(current, name, value)
            current.updated_at = now
            changed_products.append(current)

    Product.objects.bulk_create(new_products)
    Product.objects.bulk_update(
        changed_products,
        ['title', 'description', 'bot_price_usd', 'stock_count', 'unlimited_stock', 'bot_active',
         'bot_warranty_info', 'updated_at'],
    )
    Product.objects.filter(bot_product_id__isnull=False, bot_active=True).exclude(
        bot_product_id__in=snapshot,
    ).update(bot_active=False, updated_at=now)


@sensitive_variables('key', 'reservation')
def refresh_catalog(*, force=False):
    """Refresh the local mirror no more than once a minute across application workers."""
    reservation = _reserve_refresh(force)
    if reservation is None:
        return CatalogRefreshResult(refreshed=False)
    lease, key = reservation

    try:
        snapshot = _read_catalog(key)
        with transaction.atomic():
            catalog = BotCatalogSettings.objects.select_for_update().get(pk=1)
            if catalog.refresh_lease_expires_at != lease:
                return CatalogRefreshResult(refreshed=False)

            now = timezone.now()
            _write_products(snapshot, now)
            catalog.last_synced_at = now
            catalog.next_refresh_at = now + REFRESH_INTERVAL
            catalog.refresh_lease_expires_at = None
            catalog.save(update_fields=['last_synced_at', 'next_refresh_at', 'refresh_lease_expires_at'])
        return CatalogRefreshResult(refreshed=True, product_count=len(snapshot))
    finally:
        BotCatalogSettings.objects.filter(pk=1, refresh_lease_expires_at=lease).update(refresh_lease_expires_at=None)


def schedule_catalog_refresh():
    """Serve cards from the mirror while one worker checks the shared refresh lease."""
    global _next_check
    with _refresh_lock:
        if monotonic() < _next_check:
            return
        _next_check = monotonic() + REFRESH_INTERVAL.total_seconds()
        Thread(target=_refresh_in_background, name='catalog-refresh', daemon=True).start()


def _refresh_in_background():
    try:
        refresh_catalog()
    except BotCatalogNotConfigured:
        pass
    except BotCatalogError as exc:
        logging.getLogger(__name__).warning('Using the last available Telegram catalog: %s', exc)
    finally:
        connections.close_all()

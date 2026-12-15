import json
from decimal import Decimal
from unittest.mock import patch

from cloudinary import CloudinaryResource
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from .bot_catalog import BotCatalogError, BotProduct, fetch_bot_product, refresh_catalog
from .models import BankAccount, BotCatalogSettings, Order, Product, ProductImage, ProductPlan
from .storefront import price_in_pkr


@override_settings(BUNNY_BOT_API_KEY='')
class BotStorefrontTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.legacy = Product.objects.create(title='Legacy product', price='25.00')
        cls.legacy_plan = ProductPlan.objects.create(
            product=cls.legacy, title='Historical plan', duration_months=1, price='25.00',
        )
        cls.listed = Product.objects.create(
            title='Telegram product', description='Original <text> from the supplier',
            bot_product_id=42, bot_active=True, bot_price_usd='1.005000', stock_count=3,
            bot_warranty_info='One month',
        )
        cls.needs_image = Product.objects.create(
            title='Pending image', bot_product_id=43, bot_active=True, bot_price_usd='2.00', stock_count=2,
        )
        ProductImage.objects.create(product=cls.legacy, image='legacy.jpg', is_main=True)
        ProductImage.objects.create(product=cls.listed, image='telegram.jpg', is_main=True)
        cls.bank = BankAccount.objects.create(bank_name='HBL', account_title='Test', account_number='test')
        BotCatalogSettings.objects.create(usd_to_pkr='300.0000')

    def setUp(self):
        self.api = APIClient()

    def make_offer(self, stock_count=3, price_usd='1.005000'):
        return BotProduct(42, 'Telegram product', '', Decimal(price_usd), stock_count, False, '')

    def order_fields(self, product=None, amount='301.50'):
        return {
            'customer_name': 'Test shopper',
            'customer_email': 'shopper@example.test',
            'customer_phone': '03000000000',
            'product': (product or self.listed).pk,
            'amount': amount,
            'bank_account': self.bank.pk,
            'transaction_id': 'test-reference',
            'payment_proof': 'test-receipt.png',
        }

    def test_catalog_publishes_only_imaged_telegram_products(self):
        response = self.api.get('/api/products/?ordering=price-low&min_price=301.50')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 1)
        product = response.data['results'][0]
        self.assertEqual(product['id'], self.listed.pk)
        self.assertEqual(product['price'], '301.50')
        self.assertEqual(product['stock_count'], 3)
        self.assertEqual(product['description'], 'Original <text> from the supplier')
        self.assertEqual(product['warranty_info'], 'One month')
        self.assertTrue(product['can_purchase'])
        for item in (self.legacy, self.needs_image):
            self.assertEqual(self.api.get(f'/api/products/{item.pk}/').status_code, 404)

        ProductImage.objects.create(product=self.needs_image, image='new.jpg')
        response = self.api.get('/api/products/?max_price=301.49')
        self.assertEqual(response.data['count'], 0)
        self.assertEqual(self.api.get(f'/api/products/{self.needs_image.pk}/').status_code, 200)
        ProductImage.objects.filter(product=self.listed).delete()
        self.assertEqual(self.api.get(f'/api/products/{self.listed.pk}/').status_code, 404)

    def test_admin_rate_applies_without_a_catalog_resync(self):
        BotCatalogSettings.objects.filter(pk=1).update(usd_to_pkr='275.0000')
        response = self.api.get(f'/api/products/{self.listed.pk}/')
        self.assertEqual(response.data['price'], '276.38')
        self.assertEqual(price_in_pkr(Decimal('1.005'), Decimal('1')), Decimal('1.01'))
        BotCatalogSettings.objects.filter(pk=1).update(usd_to_pkr=None)
        response = self.api.get(f'/api/products/{self.listed.pk}/')
        self.assertIsNone(response.data['price'])
        self.assertFalse(response.data['can_purchase'])

    @patch('product.storefront.fetch_bot_product')
    def test_live_out_of_stock_blocks_checkout_even_with_a_stocked_snapshot(self, fetch):
        fetch.return_value = self.make_offer(stock_count=0)
        availability = self.api.get(f'/api/products/{self.listed.pk}/availability/')
        self.assertEqual(availability.data['stock_count'], 0)
        self.assertFalse(availability.data['can_purchase'])
        self.assertEqual(availability['Cache-Control'], 'no-store')
        response = self.api.post('/api/orders/', self.order_fields(), format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('out of stock', str(response.data['product']))
        self.assertFalse(Order.objects.exists())

    @patch('product.storefront.fetch_bot_product')
    def test_live_price_mismatch_and_failed_supplier_lookup_prevent_payment_record(self, fetch):
        fetch.return_value = self.make_offer(price_usd='1.10')
        response = self.api.post('/api/orders/', self.order_fields(), format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('price changed', str(response.data['amount']))
        fetch.side_effect = BotCatalogError('Supplier unavailable')
        response = self.api.post('/api/orders/', self.order_fields(), format='json')
        self.assertEqual(response.status_code, 503)
        self.assertFalse(Order.objects.exists())

    @patch('product.storefront.fetch_bot_product')
    def test_website_order_remains_pending_and_legacy_tracking_still_works(self, fetch):
        fetch.return_value = self.make_offer()
        fields = {**self.order_fields(), 'payment_proof': SimpleUploadedFile('test.png', b'test', 'image/png')}
        with patch('cloudinary.uploader.upload_resource', return_value=CloudinaryResource('test-receipt')) as upload:
            response = self.api.post('/api/orders/', fields, format='multipart')
        self.assertEqual(response.status_code, 201, response.data)
        upload.assert_called_once()
        self.assertEqual(response.data['status'], 'PENDING')
        self.assertIsNone(response.data['plan'])

        order = Order.objects.create(
            **{**self.order_fields(self.legacy, '25.00'), 'product': self.legacy, 'bank_account': self.bank},
            plan=self.legacy_plan,
        )
        tracked = self.api.get('/api/orders/track/', {'order_id': order.pk})
        self.assertEqual(tracked.data['plan_details']['title'], self.legacy_plan.title)
        self.assertEqual(tracked.data['amount'], '25.00')
        refused = self.api.post('/api/orders/', self.order_fields(self.legacy, '25.00'), format='json')
        self.assertEqual(refused.status_code, 400)


@override_settings(BUNNY_BOT_API_KEY='bn_fixture_environment')
class BotCatalogCredentialTests(TestCase):
    @patch('product.bot_catalog._read_catalog', return_value={})
    def test_saved_key_takes_precedence_over_environment_and_is_encrypted(self, read_catalog):
        fetch_bot_product(1)
        read_catalog.assert_called_with('bn_fixture_environment')

        catalog = BotCatalogSettings.load()
        catalog.set_reseller_api_key('bn_fixture_admin')
        catalog.save()
        catalog.refresh_from_db()
        self.assertNotIn(b'bn_fixture_admin', bytes(catalog.api_key_ciphertext))
        self.assertEqual(catalog.get_reseller_api_key(), 'bn_fixture_admin')

        fetch_bot_product(1)
        read_catalog.assert_called_with('bn_fixture_admin')
        self.assertTrue(refresh_catalog(force=True).refreshed)
        read_catalog.assert_called_with('bn_fixture_admin')

    @patch('product.bot_catalog._read_catalog')
    def test_corrupted_saved_key_requires_replacement(self, read_catalog):
        BotCatalogSettings.objects.create(api_key_ciphertext=b'not-a-valid-token')
        with self.assertRaisesMessage(BotCatalogError, 'Replace it in Bot catalog settings'):
            fetch_bot_product(1)
        read_catalog.assert_not_called()

    @patch('product.bot_catalog._read_catalog')
    def test_replacing_the_key_invalidates_an_in_flight_refresh(self, read_catalog):
        catalog = BotCatalogSettings.load()
        catalog.set_reseller_api_key('bn_fixture_previous')
        catalog.save()

        def replace_key(_key):
            catalog.set_reseller_api_key('bn_fixture_replacement')
            catalog.save(update_fields=['api_key_ciphertext', 'next_refresh_at', 'refresh_lease_expires_at'])
            return {1: BotProduct(1, 'Superseded response', '', Decimal('2.00'), 1, False, '')}

        read_catalog.side_effect = replace_key
        self.assertFalse(refresh_catalog(force=True).refreshed)
        self.assertFalse(Product.objects.filter(bot_product_id=1).exists())

        read_catalog.side_effect = None
        read_catalog.return_value = {}
        self.assertTrue(refresh_catalog().refreshed)
        read_catalog.assert_called_with('bn_fixture_replacement')


@override_settings(BUNNY_BOT_API_KEY='bn_test_catalog')
class BotCatalogResponseTests(TestCase):
    @patch('product.bot_catalog.requests.get')
    def test_sync_and_live_stock_accept_reseller_and_documented_fields(self, get):
        response = get.return_value.__enter__.return_value
        response.status_code = 200
        response.iter_content.return_value = [json.dumps({'products': [
            {
                'product_id': 42, 'name': 'Live format', 'base_price': '1.805',
                'description': 'Exact product description', 'stock_count': '∞',
            },
            {'id': 43, 'name': 'Documented format', 'price': 0.25, 'stock_count': 0},
        ]}).encode('utf-8')]

        self.assertEqual(refresh_catalog(force=True).product_count, 2)
        imported = Product.objects.get(bot_product_id=42)
        self.assertEqual(imported.bot_price_usd, Decimal('1.805'))
        self.assertEqual(imported.description, 'Exact product description')
        self.assertTrue(imported.unlimited_stock)
        self.assertFalse(imported.images.exists())

        live_offer = fetch_bot_product(43)
        self.assertEqual(live_offer.price_usd, Decimal('0.25'))
        self.assertEqual(live_offer.stock_count, 0)

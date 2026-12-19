from decimal import Decimal
from unittest.mock import patch

from cloudinary import CloudinaryResource
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from .bot_catalog import BotProduct, refresh_catalog
from .models import BankAccount, BotCatalogSettings, Order, Product, ProductImage, ProductVariant
from .serializers import OrderCreateSerializer


@override_settings(BUNNY_BOT_API_KEY='', SECURE_SSL_REDIRECT=False)
class VariantTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        BotCatalogSettings.objects.create(usd_to_pkr=300)
        cls.main = Product.objects.create(title='Base', description='Original', bot_active=True, featured=True,
                                          bot_product_id=31, bot_price_usd=1, stock_count=0)
        ProductImage.objects.create(product=cls.main, image='test.jpg')
        cls.other = Product.objects.create(title='Plus', description='Plus copy', bot_active=True,
                                           bot_product_id=42, bot_price_usd=2, stock_count=8)
        cls.bank = BankAccount.objects.create(bank_name='HBL', account_title='test', account_number='test')

    def setUp(self):
        self.api = APIClient()
        self.url = f'/api/products/{self.main.pk}/'
        self.enterContext(patch('cloudinary.uploader.upload_resource', return_value=CloudinaryResource('receipt')))

    def fields(self, variant, amount='100'):
        return dict(product=self.main.pk, variant=variant.pk, amount=amount, bank_account=self.bank.pk,
                    customer_name='Test', customer_email='test@example.org', customer_phone='03000000000',
                    transaction_id='Test', payment_proof=SimpleUploadedFile('test.png', b'image', 'image/png'))

    def test_admin_can_set_and_clear_a_fixed_pkr_price(self):
        self.client.force_login(get_user_model().objects.create_superuser(username='pricing'))
        url = reverse('admin:product_product_change', args=[self.main.pk])
        page = self.client.get(url)
        self.assertContains(page, 'Website price (PKR)')
        self.assertContains(page, 'name="price"')
        self.assertNotContains(page, 'name="bot_price_usd"')
        data = {
            'status': 'on', 'featured': 'on', 'bot_price_usd': '900', '_save': 'Save',
            'images-TOTAL_FORMS': '0', 'images-INITIAL_FORMS': '0',
            'reviews-TOTAL_FORMS': '0', 'reviews-INITIAL_FORMS': '0',
            'variants-TOTAL_FORMS': '0', 'variants-INITIAL_FORMS': '0',
        }
        for invalid in ('0', '-1', '1.123'):
            response = self.client.post(url, {**data, 'price': invalid})
            self.assertIn('price', response.context['adminform'].form.errors)
        self.assertEqual(self.client.post(url, {**data, 'price': '749.50'}).status_code, 302)
        self.main.refresh_from_db()
        self.assertEqual(self.main.price, Decimal('749.50'))
        self.assertEqual(self.main.bot_price_usd, Decimal('1'))
        with override_settings(BUNNY_BOT_API_KEY='fixture'), patch('product.bot_catalog._read_catalog', return_value={
            31: BotProduct(31, 'Base', '', Decimal('2'), 5, False, ''),
        }):
            refresh_catalog(force=True)
        self.assertEqual(self.api.get(self.url).json()['price'], '749.50')
        self.assertEqual(self.api.get('/api/products/homepage/').json()[0]['price'], '749.50')
        self.assertContains(self.client.get(reverse('admin:product_product_changelist')), 'Rs. 749.50')
        self.assertEqual(self.client.post(url, {**data, 'price': ''}).status_code, 302)
        self.assertEqual(self.api.get(self.url).json()['price'], '600.00')

    @patch('product.storefront.fetch_bot_product')
    def test_fixed_prices_apply_to_live_checkout_and_linked_options(self, fetch):
        Product.objects.filter(pk=self.main.pk).update(price='799.99', stock_count=4)
        Product.objects.filter(pk=self.other.pk).update(price='1250')
        BotCatalogSettings.objects.update(usd_to_pkr=None)
        linked = self.main.variants.create(source=self.other)
        detail = self.api.get(self.url).json()
        self.assertEqual(detail['price'], '799.99')
        self.assertEqual(detail['variants'][0]['price'], '1250.00')
        fetch.return_value = BotProduct(42, 'Plus', '', Decimal('25'), 1, False, '')
        self.assertEqual(self.api.get(self.url + 'availability/', {'variant': linked.pk}).json()['price'], '1250.00')
        self.assertEqual(self.api.post('/api/orders/', self.fields(linked, '799.99')).status_code, 400)
        self.assertEqual(self.api.post('/api/orders/', self.fields(linked, '1250')).status_code, 201)
        fetch.return_value = BotProduct(31, 'Base', '', Decimal('1'), 1, False, '')
        self.assertEqual(self.api.get(self.url + 'availability/').json()['price'], '799.99')
        data = self.fields(linked, '799.99')
        del data['variant']
        self.assertEqual(self.api.post('/api/orders/', data).status_code, 201)
        fetch.return_value = BotProduct(31, 'Base', '', Decimal('1'), 0, False, '')
        self.assertFalse(self.api.get(self.url + 'availability/').json()['can_purchase'])

    def test_store_sort_and_filters_use_selling_price(self):
        ProductImage.objects.create(product=self.other, image='other.jpg')
        Product.objects.filter(pk=self.main.pk).update(price='700.50')
        def prices(**params):
            return [p['price'] for p in self.api.get('/api/products/', params).json()['results']]
        self.assertEqual(prices(ordering='price-low'), ['600.00', '700.50'])
        self.assertEqual(prices(max_price='650'), ['600.00'])
        BotCatalogSettings.objects.update(usd_to_pkr=None)
        self.assertEqual(prices(min_price='700'), ['700.50'])

    def test_edit_prefilled_text_and_restore_bot_values(self):
        self.client.force_login(get_user_model().objects.create_superuser(username='editor'))
        url = reverse('admin:product_product_change', args=[self.main.pk])
        original = '<tg-emoji emoji-id="123">⭐</tg-emoji>\nOriginal'
        Product.objects.filter(pk=self.main.pk).update(description=original)
        page = self.client.get(url)
        form = page.context['adminform'].form
        self.assertEqual(form['website_title'].value(), 'Base')
        self.assertEqual(form['website_description'].value(), original)
        self.assertContains(page, 'name="initial-website_description"')
        self.assertContains(page, 'name="initial-website_title"')
        data = {
            'status': 'on', 'featured': 'on', '_save': 'Save',
            'website_title': 'Edited', 'initial-website_title': 'Base',
            'website_description': original.replace('\n', '\r\n'),
            'initial-website_description': original.replace('\n', '\r\n'),
            'images-TOTAL_FORMS': '0', 'images-INITIAL_FORMS': '0',
            'reviews-TOTAL_FORMS': '0', 'reviews-INITIAL_FORMS': '0',
            'variants-TOTAL_FORMS': '0', 'variants-INITIAL_FORMS': '0',
        }
        # An unrelated edit must not freeze the previous bot description.
        Product.objects.filter(pk=self.main.pk).update(description='New description')
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.main.refresh_from_db()
        self.assertEqual(self.main.title, 'Base')
        self.assertEqual(self.main.display_title, 'Edited')
        self.assertEqual(self.main.website_description, '')
        self.assertEqual(self.main.display_description, 'New description')
        self.assertContains(self.client.get(reverse('admin:product_product_changelist')), 'Edited')
        data.update({'initial-website_title': 'Edited', 'website_title': '',
                     'initial-website_description': 'New description', 'website_description': original})
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.main.refresh_from_db()
        self.assertEqual(self.main.website_title, '')
        self.assertEqual(self.main.description, 'New description')
        self.assertEqual(self.main.display_description, original)
        self.assertEqual(self.client.get(url).context['adminform'].form['website_description'].value(), original)

    def test_inline_and_storefront_overrides_survive_refresh(self):
        self.client.force_login(get_user_model().objects.create_superuser(username='tester'))
        url = reverse('admin:product_product_change', args=[self.main.pk])
        self.assertContains(self.client.get(url), '#42')
        data = {
            'status': 'on', 'featured': 'on', 'website_title': 'My listing', 'website_description': 'Edited copy',
            'base_option_label': 'Starter', 'variants-TOTAL_FORMS': '2', 'variants-INITIAL_FORMS': '0',
            'variants-0-label': 'Manual', 'variants-0-price_pkr': '100', 'variants-0-quantity': '1',
            'variants-0-active': 'on', 'variants-0-position': '0', 'variants-1-source': self.other.pk,
            'variants-1-active': 'on', 'variants-1-position': '1', 'images-TOTAL_FORMS': '0',
            'images-INITIAL_FORMS': '0', 'reviews-TOTAL_FORMS': '0', 'reviews-INITIAL_FORMS': '0', '_save': 'Save',
        }
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertContains(self.client.get(url), 'Manual')
        with override_settings(BUNNY_BOT_API_KEY='fixture'), patch('product.bot_catalog._read_catalog', return_value={
            31: BotProduct(31, 'Bot update', 'Updated', Decimal('1'), 0, False, ''),
            42: BotProduct(42, 'New Plus', 'New copy', Decimal('3'), 2, False, ''),
        }):
            refresh_catalog(force=True)
        detail = self.api.get(self.url).json()
        self.assertEqual((detail['title'], detail['description'], detail['base_option_label']),
                         ('My listing', 'Edited copy', 'Starter'))
        self.assertEqual([(v['label'], v['price'], v['stock_count']) for v in detail['variants']],
                         [('Manual', '100.00', 1), ('New Plus', '900.00', 2)])
        self.assertEqual(detail['variants'][1]['description'], 'New copy')
        self.assertEqual(self.api.get('/api/products/homepage/').json()[0]['title'], 'My listing')
        self.assertEqual(self.api.get('/api/products/', {'search': 'Edited copy'}).json()['count'], 1)
        Product.objects.filter(pk=self.main.pk).update(website_title='', website_description='')
        detail = self.api.get(self.url).json()
        self.assertEqual((detail['title'], detail['description']), ('Bot update', 'Updated'))

    @patch('product.storefront.fetch_bot_product')
    def test_base_option_label_is_saved_with_order(self, fetch):
        self.main.base_option_label = 'Original offer'
        self.main.save(update_fields=['base_option_label'])
        self.main.variants.create(source=self.other)
        fetch.return_value = BotProduct(31, 'Base', '', Decimal('1'), 2, False, '')
        data = self.fields(self.main, '300')
        del data['variant']
        response = self.api.post('/api/orders/', data)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['variant_label'], 'Original offer')
        self.assertEqual(Order.objects.get().variant_bot_id, 31)

    @patch('product.storefront.fetch_bot_product')
    def test_linked_variant_uses_own_live_offer_and_snapshot(self, fetch):
        linked = ProductVariant.objects.create(product=self.main, source=self.other)
        fetch.return_value = BotProduct(42, 'Plus', '', Decimal('4'), 9, False, '')
        state = self.api.get(self.url + 'availability/', {'variant': linked.pk}).json()
        self.assertEqual(state['price'], '1200.00')
        fetch.assert_called_once_with(42)
        self.assertEqual(self.api.post('/api/orders/', self.fields(linked, '600')).status_code, 400)
        r = self.api.post('/api/orders/', self.fields(linked, '1200'))
        self.assertEqual(r.status_code, 201, r.data)
        order = Order.objects.get()
        self.assertEqual((order.product, order.variant_label, order.variant_bot_id), (self.main, 'Plus', 42))
        fetch.return_value = None
        self.assertEqual(self.api.post('/api/orders/', self.fields(linked, '1200')).status_code, 400)
        linked.delete()
        tracked = self.api.get('/api/orders/track/', {'order_id': order.pk}).json()
        self.assertEqual(tracked['variant_label'], 'Plus')

    @patch('product.storefront.fetch_bot_product')
    def test_last_manual_unit_rechecked_and_cancellation_releases_it(self, fetch):
        manual = self.main.variants.create(label='Weekend', price_pkr=100, quantity=1)
        self.assertEqual(self.api.post('/api/orders/', self.fields(manual, '1')).status_code, 400)
        second = OrderCreateSerializer(data=self.fields(manual))
        self.assertTrue(second.is_valid(), second.errors)
        self.assertEqual(self.api.post('/api/orders/', self.fields(manual)).status_code, 201)
        from rest_framework.exceptions import ValidationError as InvalidOrder
        with self.assertRaises(InvalidOrder):
            second.save()
        self.assertFalse(self.api.get(self.url + 'availability/', {'variant': manual.pk}).json()['can_purchase'])
        Order.objects.update(status='CANCELLED')
        self.assertEqual(self.api.get(self.url).json()['variants'][0]['stock_count'], 1)
        fetch.assert_not_called()

    @patch('product.views.schedule_catalog_refresh')
    @patch('product.storefront.fetch_bot_product')
    def test_inactive_product_hidden_and_blocked_even_as_variant(self, fetch, _schedule):
        linked = self.main.variants.create(source=self.other)
        ProductImage.objects.create(product=self.other, image='other.jpg')
        Product.objects.filter(pk=self.other.pk).update(status=False, featured=True, homepage_circle=True)
        url = f'/api/products/{self.other.pk}/'
        for path in (url, url + 'availability/'):
            self.assertEqual(self.api.get(path).status_code, 404)
        for path in ('/api/products/', '/api/products/?view=cards'):
            self.assertEqual([p['id'] for p in self.api.get(path).json()['results']], [self.main.pk])
        self.assertEqual([p['id'] for p in self.api.get('/api/products/homepage/').json()], [self.main.pk])
        self.assertEqual(self.api.get(self.url).json()['variants'], [])
        self.assertEqual(self.api.get(self.url + 'availability/', {'variant': linked.pk}).status_code, 400)
        self.assertEqual(self.api.post('/api/orders/', self.fields(linked)).status_code, 400)
        data = self.fields(linked)
        data.pop('variant')
        data['product'] = self.other.pk
        self.assertEqual(self.api.post('/api/orders/', data).status_code, 400)
        fetch.assert_not_called()
        self.assertFalse(Order.objects.exists())
        Product.objects.filter(pk=self.other.pk).update(status=True)
        self.assertEqual(self.api.get(self.url).json()['variants'][0]['id'], linked.pk)

    def test_unavailable_or_foreign_variants_cannot_be_purchased(self):
        foreign = self.other.variants.create(label='Elsewhere', price_pkr=100, quantity=1)
        disabled = self.main.variants.create(label='Off', price_pkr=100, quantity=1, active=False)
        archived = self.main.variants.create(source=self.other)
        Product.objects.filter(pk=self.other.pk).update(bot_active=False)
        self.assertEqual(self.api.get(self.url).json()['variants'], [])
        for option in (foreign, disabled, archived):
            self.assertEqual(self.api.get(self.url + 'availability/', {'variant': option.pk}).status_code, 400)
            self.assertEqual(self.api.post('/api/orders/', self.fields(option)).status_code, 400)
        self.assertFalse(Order.objects.exists())

    def test_invalid_configuration(self):
        for attrs in ({}, {'source': self.main}, {'source': self.other, 'price_pkr': 1},
                      {'label': 'Zero', 'price_pkr': 0, 'quantity': 4}):
            with self.assertRaises(ValidationError):
                ProductVariant(product=self.main, **attrs).full_clean()

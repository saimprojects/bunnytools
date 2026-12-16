from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from .bot_catalog import BotProduct, refresh_catalog
from .models import Product


@override_settings(BUNNY_BOT_API_KEY='test-catalog', SECURE_SSL_REDIRECT=False)
class ProductPlacementAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = get_user_model().objects.create_superuser(username='placements')
        cls.product = Product.objects.create(title='Tool', bot_product_id=42, bot_active=True)

    def setUp(self):
        self.client.force_login(self.staff)

    @patch('product.admin.refresh_catalog')
    def test_list_checkboxes_save_independently_and_filter(self, _refresh):
        url = reverse('admin:product_product_changelist')
        response = self.client.get(url)
        for field in ('homepage_circle', 'featured', 'pinned'):
            self.assertContains(response, f'name="form-0-{field}"')
            self.assertFalse(getattr(self.product, field))
        self.assertContains(response, 'Save placements')
        self.assertContains(response, 'window.setInterval')

        data = {'form-TOTAL_FORMS': '1', 'form-INITIAL_FORMS': '1', 'form-0-id': self.product.pk, '_save': ''}
        response = self.client.post(url, {**data, 'form-0-homepage_circle': 'on', 'form-0-pinned': 'on'})
        self.assertEqual(response.status_code, 302)
        self.product.refresh_from_db()
        self.assertTrue(self.product.homepage_circle)
        self.assertFalse(self.product.featured)
        self.assertTrue(self.product.pinned)
        self.assertEqual(self.client.get(url, {'featured__exact': '1'}).context['cl'].result_count, 0)

        response = self.client.post(url, {**data, 'form-0-featured': 'on'})
        self.assertEqual(response.status_code, 302)
        self.product.refresh_from_db()
        self.assertFalse(self.product.homepage_circle)
        self.assertTrue(self.product.featured)
        self.assertFalse(self.product.pinned)

    @patch('product.bot_catalog._read_catalog')
    def test_detail_placements_and_visibility_survive_telegram_refresh(self, read_catalog):
        url = reverse('admin:product_product_change', args=[self.product.pk])
        response = self.client.post(url, {
            'homepage_circle': 'on', 'featured': 'on', 'pinned': 'on',
            'images-TOTAL_FORMS': '0', 'images-INITIAL_FORMS': '0',
            'reviews-TOTAL_FORMS': '0', 'reviews-INITIAL_FORMS': '0', '_save': 'Save',
        })
        self.assertEqual(response.status_code, 302)
        read_catalog.return_value = {42: BotProduct(42, 'New title', '', Decimal('1.00'), 3, False, '')}
        refresh_catalog(force=True)
        self.product.refresh_from_db()
        self.assertEqual(self.product.title, 'New title')
        self.assertFalse(self.product.status)
        self.assertTrue(self.product.homepage_circle)
        self.assertTrue(self.product.featured)
        self.assertTrue(self.product.pinned)

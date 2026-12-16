from base64 import b64decode
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.storage import InMemoryStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from .bot_catalog import BotProduct, refresh_catalog
from .models import Product


def sample_icon():
    return SimpleUploadedFile('logo.png', b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
    ), content_type='image/png')


@override_settings(BUNNY_BOT_API_KEY='test-catalog', SECURE_SSL_REDIRECT=False)
class ProductPlacementAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = get_user_model().objects.create_superuser(username='placements')
        cls.product = Product.objects.create(title='Tool', bot_product_id=42, bot_active=True)

    def setUp(self):
        self.enterContext(patch.object(Product._meta.get_field('circle_icon'), 'storage', InMemoryStorage()))
        self.client.force_login(self.staff)

    @patch('product.admin.refresh_catalog')
    def test_list_checkboxes_save_independently_and_filter(self, _refresh):
        url = reverse('admin:product_product_changelist')
        response = self.client.get(url)
        for field in ('homepage_circle', 'circle_icon', 'featured', 'pinned'):
            self.assertContains(response, f'name="form-0-{field}"')
            self.assertFalse(getattr(self.product, field))
        self.assertContains(response, 'Save placements')
        self.assertContains(response, 'enctype="multipart/form-data"')
        self.assertContains(response, 'window.setInterval')

        data = {'form-TOTAL_FORMS': '1', 'form-INITIAL_FORMS': '1', 'form-0-id': self.product.pk, '_save': ''}
        response = self.client.post(url, {**data, 'form-0-homepage_circle': 'on'})
        self.assertEqual(response.status_code, 302)
        self.product.refresh_from_db()
        self.assertTrue(self.product.homepage_circle)
        self.assertFalse(self.product.circle_icon)
        response = self.client.post(url, {
            **data, 'form-0-homepage_circle': 'on', 'form-0-pinned': 'on', 'form-0-circle_icon': sample_icon(),
        })
        self.assertEqual(response.status_code, 302)
        self.product.refresh_from_db()
        self.assertTrue(self.product.homepage_circle)
        self.assertTrue(self.product.circle_icon)
        self.assertFalse(self.product.featured)
        self.assertTrue(self.product.pinned)
        self.assertEqual(self.client.get(url, {'featured__exact': '1'}).context['cl'].result_count, 0)

        response = self.client.post(url, {**data, 'form-0-circle_icon-clear': 'on', 'form-0-homepage_circle': 'on'})
        self.assertEqual(response.status_code, 302)
        self.product.refresh_from_db()
        self.assertTrue(self.product.homepage_circle)
        self.assertFalse(self.product.circle_icon)
        response = self.client.post(url, {**data, 'form-0-featured': 'on'})
        self.assertEqual(response.status_code, 302)
        self.product.refresh_from_db()
        self.assertFalse(self.product.homepage_circle)
        self.assertFalse(self.product.circle_icon)
        self.assertTrue(self.product.featured)
        self.assertFalse(self.product.pinned)

    @patch('product.bot_catalog._read_catalog')
    def test_detail_placements_and_visibility_survive_telegram_refresh(self, read_catalog):
        url = reverse('admin:product_product_change', args=[self.product.pk])
        data = {
            'homepage_circle': 'on', 'featured': 'on', 'pinned': 'on',
            'images-TOTAL_FORMS': '0', 'images-INITIAL_FORMS': '0',
            'reviews-TOTAL_FORMS': '0', 'reviews-INITIAL_FORMS': '0', '_save': 'Save',
        }
        self.assertEqual(self.client.post(url, data).status_code, 302)
        response = self.client.post(url, {**data, 'circle_icon': sample_icon()})
        self.assertEqual(response.status_code, 302)
        read_catalog.return_value = {42: BotProduct(42, 'New title', '', Decimal('1.00'), 3, False, '')}
        refresh_catalog(force=True)
        self.product.refresh_from_db()
        self.assertEqual(self.product.title, 'New title')
        self.assertFalse(self.product.status)
        self.assertTrue(self.product.homepage_circle)
        self.assertTrue(self.product.circle_icon.name.startswith('circle-icons/'))
        self.assertTrue(self.product.featured)
        self.assertTrue(self.product.pinned)

    @patch('product.admin.refresh_catalog')
    def test_legacy_missing_icon_does_not_block_another_row(self, _refresh):
        Product.objects.filter(pk=self.product.pk).update(homepage_circle=True)
        other = Product.objects.create(title='Other', bot_product_id=43, bot_active=True)
        response = self.client.post(reverse('admin:product_product_changelist'), {
            'form-TOTAL_FORMS': '2', 'form-INITIAL_FORMS': '2', '_save': 'Save',
            'form-0-id': other.pk, 'form-0-featured': 'on',
            'form-1-id': self.product.pk, 'form-1-homepage_circle': 'on',
        })
        self.assertEqual(response.status_code, 302)
        other.refresh_from_db()
        self.assertTrue(other.featured)
        self.assertFalse(other.circle_icon)

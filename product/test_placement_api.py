from unittest.mock import patch

from django.core.files.storage import FileSystemStorage
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from .models import BotCatalogSettings, Category, Product, ProductImage, Review


@override_settings(BUNNY_BOT_API_KEY='')
class ProductPlacementAPITests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.storage = FileSystemStorage(base_url='/media/')
        self.enterContext(patch.object(Product._meta.get_field('circle_icon'), 'storage', self.storage))
        BotCatalogSettings.objects.create(usd_to_pkr='275.0000')

    def product(self, number, title, *, image=True, price='1.005', **options):
        item = Product.objects.create(
            title=title, bot_product_id=number, bot_active=True, bot_price_usd=price, **options,
        )
        if image:
            ProductImage.objects.create(product=item, image=f'product-{number}.jpg')
        return item

    @patch('product.views.refresh_catalog')
    @patch('product.views.schedule_catalog_refresh')
    def test_cards_read_snapshot_without_waiting_for_bot(self, schedule, refresh):
        product = self.product(1, 'Bot', website_title='Edited', pinned=True, stock_count=3)
        product.categories.add(Category.objects.create(name='AI'))
        ProductImage.objects.create(product=product, image='preferred.jpg', is_main=True, ordering=2)
        Review.objects.create(product=product, customer_name='A', rating=4)
        Review.objects.create(product=product, customer_name='B', rating=1, status=False)
        self.product(2, 'Second', stock_count=0)
        self.product(3, 'Hidden', image=False)
        with self.assertNumQueries(4):
            response = self.api.get('/api/products/', {'view': 'cards', 'ordering': 'price-low'})
        schedule.assert_called_once()
        refresh.assert_not_called()
        first, second = response.json()['results']
        self.assertEqual(first['title'], 'Edited')
        self.assertEqual(first['main_image'], product.main_image())
        self.assertEqual(first['categories'][0]['name'], 'AI')
        self.assertEqual((first['rating'], first['review_count']), (4, 1))
        self.assertEqual(first['price'], '276.38')
        self.assertFalse(second['in_stock'])
        self.assertFalse({'description', 'reviews', 'images', 'warranty_info'} & first.keys())
        filtered = self.api.get('/api/products/', {'view': 'cards', 'search': 'Edited', 'category': 'ai'})
        self.assertEqual(filtered.json()['results'], [first])

    @patch('product.views.refresh_catalog')
    def test_homepage_only_includes_selected_visible_products_once(self, refresh):
        circle = self.product(1, 'Circle', homepage_circle=True, circle_icon='icons/circle.png', pinned=True)
        featured = self.product(2, 'Featured', featured=True, stock_count=0)
        both = self.product(3, 'Both', homepage_circle=True, circle_icon='icons/both.png',
                            featured=True, unlimited_stock=True)
        ProductImage.objects.create(product=both, image='preferred.jpg', is_main=True, ordering=2)
        self.product(4, 'Pin only', pinned=True)
        self.product(5, 'No picture', image=False, featured=True, homepage_circle=True, circle_icon='orphan.png')
        self.product(6, 'Hidden', status=False, homepage_circle=True, circle_icon='hidden.png')
        archived = self.product(7, 'Archived', featured=True)
        Product.objects.filter(pk=archived.pk).update(bot_active=False)
        self.product(None, 'Legacy', homepage_circle=True, circle_icon='legacy.png')

        # One product query, one image prefetch and one exchange-rate lookup.
        with self.assertNumQueries(3):
            response = self.api.get('/api/products/homepage/', {'page_size': 1})
        refresh.assert_not_called()
        self.assertEqual(response.status_code, 200)
        products = response.json()
        self.assertEqual([p['id'] for p in products], [both.pk, featured.pk, circle.pk])
        self.assertEqual(products[0], {
            'id': both.pk, 'title': 'Both', 'main_image': both.main_image(),
            'homepage_circle': True, 'circle_icon': 'http://testserver/media/icons/both.png',
            'featured': True, 'price': '276.38',
            'stock_count': None, 'unlimited_stock': True,
        })
        self.assertEqual(products[1]['stock_count'], 0)
        self.assertFalse(products[1]['homepage_circle'])
        self.assertIsNone(products[1]['circle_icon'])
        self.assertFalse(products[2]['featured'])
        self.assertEqual(products[2]['main_image'], circle.main_image())
        self.assertEqual(products[2]['circle_icon'], 'http://testserver/media/icons/circle.png')

    def test_circle_works_without_icons_and_inactive_icons_are_not_exposed(self):
        missing = self.product(1, 'Missing icon', homepage_circle=True)
        featured = self.product(2, 'Also featured', homepage_circle=True, featured=True, circle_icon='')
        inactive = self.product(3, 'Unticked', circle_icon='unused.png', featured=True)
        self.product(4, 'Icon alone', circle_icon='other.png')
        products = self.api.get('/api/products/homepage/').json()
        self.assertEqual([item['id'] for item in products], [inactive.pk, featured.pk, missing.pk])
        for product, item in zip([inactive, featured, missing], products):
            self.assertEqual(item['featured'], product.featured)
            self.assertEqual(item['homepage_circle'], product.homepage_circle)
            self.assertIsNone(item['circle_icon'])
            self.assertEqual(item['main_image'], product.main_image())

    @patch('product.views.refresh_catalog')
    def test_cloudinary_icon_is_secure_and_exclusive_to_homepage(self, _refresh):
        product = self.product(1, 'Circle', homepage_circle=True, circle_icon='icons/brand.png')
        icon = 'http://res.cloudinary.com/demo/image/upload/icons/brand.png'
        with patch.object(self.storage, 'url', return_value=icon):
            item = self.api.get('/api/products/homepage/').json()[0]
        self.assertEqual(item['circle_icon'], 'https://res.cloudinary.com/demo/image/upload/icons/brand.png')
        for item in (
            self.api.get('/api/products/').json()['results'][0],
            self.api.get(f'/api/products/{product.pk}/').json(),
        ):
            self.assertNotIn('circle_icon', item)
            self.assertEqual(item['main_image'], product.main_image())
            self.assertEqual([image['image'] for image in item['images']], [product.main_image()])

    def test_no_selections_does_not_fall_back_to_latest(self):
        self.product(1, 'Ordinary')
        self.assertEqual(self.api.get('/api/products/homepage/').json(), [])

    def test_pinning_precedes_ordering_and_pagination_but_respects_filters(self):
        first = self.product(1, 'Zephyr', price='4', pinned=True)
        second = self.product(2, 'Beta', price='2', featured=True, pinned=True)
        third = self.product(3, 'Alpha', price='1', homepage_circle=True)
        fourth = self.product(4, 'Delta', price='3')
        category = Category.objects.create(name='Design')
        second.categories.add(category)
        third.categories.add(category)

        def results(**params):
            return self.api.get('/api/products/', params).json()['results']

        self.assertEqual([p['id'] for p in results(page_size=2)], [second.pk, first.pk])
        self.assertEqual([p['id'] for p in results(page_size=2, page=2)], [fourth.pk, third.pk])
        self.assertEqual([p['id'] for p in results(ordering='price-high')], [
            first.pk, second.pk, fourth.pk, third.pk,
        ])
        items = results(category=category.slug, ordering='name')
        self.assertEqual([p['id'] for p in items], [second.pk, third.pk])
        self.assertTrue(items[0]['pinned'])
        self.assertTrue(items[0]['featured'])
        self.assertTrue(items[1]['homepage_circle'])
        self.assertEqual([p['id'] for p in results(search='Alpha')], [third.pk])
        self.assertEqual([p['id'] for p in results(max_price='300')], [third.pk])

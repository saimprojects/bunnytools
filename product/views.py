from decimal import Decimal, InvalidOperation
import logging

from django.db.models import Avg, Count, DecimalField, OuterRef, Q, Subquery, TextField, Value
from django.db.models.functions import Coalesce, Lower, NullIf
from django.utils.functional import cached_property
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import serializers, viewsets, permissions, status
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from .bot_catalog import BotCatalogError, BotCatalogNotConfigured, refresh_catalog, schedule_catalog_refresh
from .models import Category, Product, ProductImage, Review, WhatsAppSettings, BankAccount, Order
from .serializers import (
    CategorySerializer,
    BotProductSerializer,
    ProductCardSerializer,
    ProductDetailSerializer,
    HomepageProductSerializer,
    InventoryUnavailable,
    ReviewSerializer,
    WhatsAppSettingsSerializer,
    BankAccountSerializer,
    OrderSerializer,
    OrderCreateSerializer,
    OrderStatusUpdateSerializer,
)
from .storefront import current_exchange_rate, live_offer, storefront_products, variant_options, website_price_expression


logger = logging.getLogger(__name__)


class IsAdminOrReadOnly(permissions.BasePermission):
    """Custom permission to allow only admins to modify data."""

    def has_permission(self, request, view):
        if request.method in permissions.SAFE_METHODS:
            return True
        return request.user and request.user.is_staff


class IsAdminUser(permissions.BasePermission):
    """Permission for admin-only endpoints."""
    
    def has_permission(self, request, view):
        return request.user and request.user.is_staff


class StoreListPagination(PageNumberPagination):
    page_size_query_param = 'page_size'
    max_page_size = 50


class CategoryViewSet(viewsets.ModelViewSet):
    """CRUD viewset for categories."""
    queryset = Category.objects.order_by('pk')
    serializer_class = CategorySerializer
    permission_classes = [IsAdminOrReadOnly]
    pagination_class = StoreListPagination

    def get_queryset(self):
        qs = super().get_queryset()
        if self.request.method in permissions.SAFE_METHODS:
            qs = qs.filter(status=True)
        return qs


class ProductViewSet(viewsets.ReadOnlyModelViewSet):
    """Image-approved products from the Telegram catalog."""
    queryset = Product.objects.all()
    serializer_class = BotProductSerializer
    permission_classes = [permissions.AllowAny]
    pagination_class = StoreListPagination
    list_ordering = {
        'newest': ('-created_at', '-pk'),
        'oldest': ('created_at', 'pk'),
        'price-low': ('catalog_price', '-created_at', '-pk'),
        'price-high': ('-catalog_price', '-created_at', '-pk'),
        'name': (Lower('store_title'), '-created_at', '-pk'),
    }

    @property
    def cards_only(self):
        return self.action == 'list' and self.request.query_params.get('view') == 'cards'

    def get_serializer_class(self):
        if self.cards_only:
            return ProductCardSerializer
        return ProductDetailSerializer if self.action == 'retrieve' else super().get_serializer_class()

    @cached_property
    def exchange_rate(self):
        return current_exchange_rate()

    def get_serializer_context(self):
        return {**super().get_serializer_context(), 'usd_to_pkr': self.exchange_rate}

    def get_queryset(self):
        if self.cards_only:
            schedule_catalog_refresh()
        elif self.action in ('list', 'retrieve'):
            try:
                refresh_catalog()
            except BotCatalogNotConfigured:
                pass
            except BotCatalogError as exc:
                logger.warning('Using the last available Telegram catalog: %s', exc)

        qs = storefront_products().prefetch_related('categories')
        if self.cards_only:
            images = (ProductImage.objects.filter(product_id=OuterRef('pk'), image__isnull=False)
                      .exclude(image='').order_by('-is_main', 'ordering', 'pk'))
            published = Q(reviews__status=True, reviews__rating__range=(1, 5))
            qs = qs.only('id', 'title', 'website_title', 'price', 'bot_price_usd',
                         'stock_count', 'unlimited_stock').annotate(
                card_image=Subquery(images.values('image')[:1]),
                rating=Avg('reviews__rating', filter=published),
                review_count=Count('reviews', filter=published, distinct=True),
            )
        else:
            qs = qs.prefetch_related('images', 'reviews')
        if self.action != 'list':
            return qs

        params = self.request.query_params
        qs = qs.alias(
            store_title=Coalesce(NullIf('website_title', Value('')), 'title'),
            store_description=Coalesce(NullIf('website_description', Value('', output_field=TextField())), 'description', output_field=TextField()),
        )
        search = params.get('search', '').strip()
        if search:
            qs = qs.filter(Q(store_title__icontains=search) | Q(store_description__icontains=search))

        category = params.get('category')
        if category:
            matches = Q(categories__slug=category)
            if category.isascii() and category.isdigit():
                matches |= Q(categories__pk=category)
            qs = qs.filter(matches).distinct()

        ordering = params.get('ordering', 'newest')
        min_price = self.parse_price(params.get('min_price'))
        max_price = self.parse_price(params.get('max_price'))
        if min_price is not None or max_price is not None or ordering in ('price-low', 'price-high'):
            rate = Value(self.exchange_rate, output_field=DecimalField(max_digits=12, decimal_places=4))
            qs = qs.alias(catalog_price=website_price_expression(rate))
        if min_price is not None:
            qs = qs.filter(catalog_price__gte=min_price)
        if max_price is not None:
            qs = qs.filter(catalog_price__lte=max_price)

        return qs.order_by('-pinned', *self.list_ordering.get(ordering, self.list_ordering['newest']))

    @action(detail=False, methods=['get'], serializer_class=HomepageProductSerializer, pagination_class=None)
    def homepage(self, request):
        # The hero and featured rows share a single snapshot of the local catalog.
        products = (
            storefront_products()
            .filter(Q(homepage_circle=True) | Q(featured=True))
            .only('id', 'title', 'website_title', 'homepage_circle', 'circle_icon', 'featured',
                  'price', 'bot_price_usd', 'stock_count', 'unlimited_stock')
            .prefetch_related('images')
            .order_by('-created_at', '-pk')
        )
        return Response(self.get_serializer(products, many=True).data)

    @action(detail=True, methods=['get'])
    def availability(self, request, pk=None):
        product = self.get_object()
        variant = None
        if 'variant' in request.query_params:
            variant_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1).run_validation(request.query_params['variant'])
            variant = variant_options(product).filter(pk=variant_id).first()
            if not variant:
                raise serializers.ValidationError({'variant': 'This option is no longer available.'})
        try:
            offer = live_offer(product, variant)
        except BotCatalogError as exc:
            raise InventoryUnavailable() from exc
        return Response(offer, headers={'Cache-Control': 'no-store'})

    @staticmethod
    def parse_price(value):
        if value is None:
            return None
        try:
            amount = Decimal(value)
        except InvalidOperation:
            return None
        return amount if amount.is_finite() and amount >= 0 else None


class ReviewViewSet(viewsets.ModelViewSet):
    """CRUD viewset for reviews. Reviews are managed by admins only."""
    queryset = Review.objects.all()
    serializer_class = ReviewSerializer
    permission_classes = [IsAdminOrReadOnly]

    def get_queryset(self):
        qs = super().get_queryset().select_related('product')
        if self.request.method in permissions.SAFE_METHODS:
            qs = qs.filter(status=True)
        return qs


class WhatsAppSettingsPublicView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        obj, _ = WhatsAppSettings.objects.get_or_create(pk=1, defaults={"whatsapp_number": "+923001234567"})
        return Response(WhatsAppSettingsSerializer(obj).data)


class BankAccountViewSet(viewsets.ModelViewSet):
    """CRUD viewset for bank accounts - Admin only for write, public for read."""
    queryset = BankAccount.objects.filter(is_active=True)
    serializer_class = BankAccountSerializer
    
    def get_permissions(self):
        if self.request.method in permissions.SAFE_METHODS:
            return [permissions.AllowAny()]
        return [IsAdminUser()]


class OrderViewSet(viewsets.ModelViewSet):
    """Viewset for handling orders."""
    queryset = Order.objects.select_related('product', 'plan', 'bank_account')
    
    def get_permissions(self):
        # ✅ IMPORTANT: create aur track endpoints PUBLIC hain (no auth required)
        if self.action == 'create' or self.action == 'track':
            return [permissions.AllowAny()]
        # Baaki sab endpoints (list, retrieve, update, delete) admin only
        return [IsAdminUser()]
    
    def get_serializer_class(self):
        if self.action == 'create':
            return OrderCreateSerializer
        if self.action in ['update_status', 'partial_update_status']:
            return OrderStatusUpdateSerializer
        return OrderSerializer
    
    def create(self, request, *args, **kwargs):
        """Override create to return full order details."""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        order = serializer.save()
        
        # Return full order data using OrderSerializer
        output_serializer = OrderSerializer(order, context={'request': request})
        return Response(output_serializer.data, status=status.HTTP_201_CREATED)
    
    def get_queryset(self):
        qs = super().get_queryset()
        
        # Filter by status if provided
        status_filter = self.request.query_params.get('status')
        if status_filter:
            qs = qs.filter(status=status_filter.upper())
        
        # Filter by product if provided
        product_id = self.request.query_params.get('product')
        if product_id:
            qs = qs.filter(product_id=product_id)
            
        return qs
    
    @action(detail=True, methods=['patch'], permission_classes=[IsAdminUser])
    def update_status(self, request, pk=None):
        """Admin endpoint to update order status."""
        order = self.get_object()
        serializer = OrderStatusUpdateSerializer(order, data=request.data, partial=True)
        
        if serializer.is_valid():
            serializer.save()
            return Response(OrderSerializer(order).data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    
    @action(detail=False, methods=['get'], permission_classes=[permissions.AllowAny])
    def track(self, request):
        """Public endpoint to track order by ID or email. NO AUTH REQUIRED."""
        order_id = request.query_params.get('order_id')
        email = request.query_params.get('email')
        
        if order_id:
            try:
                order = Order.objects.get(id=order_id)
                serializer = OrderSerializer(order, context={'request': request})
                return Response(serializer.data)
            except Order.DoesNotExist:
                return Response(
                    {'error': 'Order not found'}, 
                    status=status.HTTP_404_NOT_FOUND
                )
        elif email:
            orders = Order.objects.filter(customer_email__iexact=email)
            if orders.exists():
                serializer = OrderSerializer(orders, many=True, context={'request': request})
                return Response(serializer.data)
            return Response(
                {'error': 'No orders found for this email'}, 
                status=status.HTTP_404_NOT_FOUND
            )
        else:
            return Response(
                {'error': 'Please provide order_id or email parameter'}, 
                status=status.HTTP_400_BAD_REQUEST
            )

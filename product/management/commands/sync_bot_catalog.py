from time import sleep

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from product.bot_catalog import BotCatalogError, BotCatalogNotConfigured, REFRESH_INTERVAL, refresh_catalog


class Command(BaseCommand):
    help = 'Sync product details, USD prices, and inventory from the Telegram reseller catalog.'

    def add_arguments(self, parser):
        parser.add_argument('--watch', action='store_true', help='Refresh on a one-minute schedule.')
        parser.add_argument('--force', action='store_true', help='Ignore the refresh interval on the first attempt.')

    def handle(self, *args, **options):
        watch = options['watch']
        force = options['force']
        try:
            while True:
                close_old_connections()
                try:
                    result = refresh_catalog(force=force)
                except BotCatalogNotConfigured as error:
                    raise CommandError(str(error)) from None
                except BotCatalogError as error:
                    if not watch:
                        raise CommandError(str(error)) from None
                    self.stderr.write(str(error))
                else:
                    if result.refreshed:
                        self.stdout.write(self.style.SUCCESS(f'Synced {result.product_count} Telegram products.'))
                    elif not watch:
                        self.stdout.write('The Telegram catalog was refreshed recently or a refresh is in progress.')
                finally:
                    close_old_connections()

                if not watch:
                    return
                force = False
                sleep(REFRESH_INTERVAL.total_seconds())
        except KeyboardInterrupt:
            if not watch:
                raise

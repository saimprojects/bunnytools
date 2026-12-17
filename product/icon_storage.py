import logging

from cloudinary import exceptions, uploader
from cloudinary_storage.storage import MediaCloudinaryStorage


logger = logging.getLogger(__name__)


class IconUploadError(Exception):
    """Safe to display to staff. Provider responses can contain credentials."""


class CircleIconStorage(MediaCloudinaryStorage):
    def _upload(self, name, content):
        try:
            content.seek(0)
            # Cloudinary generates a short public ID independent of the uploaded
            # filename. Keep the same folder and URL scheme for existing icons.
            return uploader.upload(
                content, folder=name.rsplit('/', 1)[0], resource_type='image',
                use_filename=False, filename='icon', tags=self.TAG, timeout=12,
            )
        except (exceptions.AuthorizationRequired, exceptions.NotAllowed, ValueError):
            message = 'Check the Cloudinary credentials and upload permissions.'
        except exceptions.BadRequest:
            message = 'Cloudinary rejected the image. Try a smaller PNG, JPEG or WebP file.'
        except (exceptions.Error, OSError):
            message = 'Image storage is unavailable. Try again in a moment.'
        logger.warning('Circle icon upload failed. %s', message)
        raise IconUploadError(message)

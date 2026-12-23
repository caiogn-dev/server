"""
WhatsApp Business API Service.
"""
import logging
import copy
import requests
from typing import Dict, Any, Optional, List
from django.conf import settings
from apps.core.exceptions import WhatsAppAPIError
from ..models import WhatsAppAccount

logger = logging.getLogger(__name__)


class WhatsAppAPIService:
    """Service for interacting with WhatsApp Business API."""

    def __init__(self, account: WhatsAppAccount):
        self.account = account
        self.base_url = settings.WHATSAPP_API_BASE_URL
        self.phone_number_id = account.phone_number_id
        self.access_token = account.access_token

    def _get_headers(self) -> Dict[str, str]:
        """Get request headers."""
        return {
            'Authorization': f'Bearer {self.access_token}',
            'Content-Type': 'application/json',
        }

    def _make_request(
        self,
        method: str,
        endpoint: str,
        data: Optional[Dict] = None,
        params: Optional[Dict] = None
    ) -> Dict[str, Any]:
        """Make HTTP request to WhatsApp API."""
        url = f"{self.base_url}/{endpoint}"
        
        logger.debug(
            'WhatsApp API request',
            extra={'endpoint': endpoint, 'payload': data, 'params': params}
        )
        try:
            response = requests.request(
                method=method,
                url=url,
                headers=self._get_headers(),
                json=data,
                params=params,
                timeout=30
            )
            
            response_data = response.json() if response.content else {}
            
            if response.status_code >= 400:
                error = response_data.get('error', {})
                
                # Build a meaningful error message
                error_message = error.get('message', '')
                error_code = error.get('code', 'unknown')
                error_type = error.get('type', '')
                error_subcode = error.get('error_subcode', '')
                
                # If message is empty, build one from available info
                if not error_message:
                    error_message = f"WhatsApp API error (code: {error_code})"
                    if error_type:
                        error_message += f", type: {error_type}"
                    if error_subcode:
                        error_message += f", subcode: {error_subcode}"
                
                # Include error code in message for easier debugging
                full_message = f"(#{error_code}) {error_message}" if error_code != 'unknown' else error_message
                
                logger.error(
                    f"WhatsApp API error: {full_message}",
                    extra={
                        'status_code': response.status_code,
                        'endpoint': endpoint,
                        'error': error,
                        'error_code': error_code,
                        'error_message': error_message,
                    }
                )
                raise WhatsAppAPIError(
                    message=full_message,
                    code=str(error_code),
                    details=error
                )
            
            return response_data
            
        except requests.exceptions.RequestException as e:
            logger.error(f"WhatsApp API request failed: {str(e)}")
            raise WhatsAppAPIError(
                message=f"Request failed: {str(e)}",
                code='request_failed'
            )

    def _clean_template_components(self, components: List[Dict]) -> List[Dict]:
        """Remove dashboard-only metadata before sending components to Meta."""
        cleaned = copy.deepcopy(components)

        def strip_internal_keys(value):
            if isinstance(value, dict):
                value.pop('variable', None)
                for nested in value.values():
                    strip_internal_keys(nested)
            elif isinstance(value, list):
                for item in value:
                    strip_internal_keys(item)

        strip_internal_keys(cleaned)
        return cleaned

    def send_text_message(
        self,
        to: str,
        text: str,
        preview_url: bool = False,
        reply_to: Optional[str] = None
    ) -> Dict[str, Any]:
        """Send a text message."""
        logger.info(f"[send_text_message] START - to={to}, text_len={len(text)}, phone_number_id={self.phone_number_id}")
        
        if not self.phone_number_id:
            logger.error(f"[send_text_message] phone_number_id is missing or empty!")
            raise WhatsAppAPIError(
                message='WhatsApp phone_number_id is not configured',
                code='missing_phone_number_id'
            )

        if not self.access_token:
            logger.error(f"[send_text_message] access_token is missing or empty!")
            raise WhatsAppAPIError(
                message='WhatsApp access_token is not configured',
                code='missing_access_token'
            )

        payload = {
            'messaging_product': 'whatsapp',
            'recipient_type': 'individual',
            'to': to,
            'type': 'text',
            'text': {
                'body': text
            }
        }

        if preview_url:
            payload['text']['preview_url'] = True

        if reply_to:
            payload['context'] = {'message_id': reply_to}

        logger.info(f"[send_text_message] About to call _make_request with payload: {payload}")
        
        result = self._make_request(
            'POST',
            f'{self.phone_number_id}/messages',
            data=payload
        )
        
        logger.info(f"[send_text_message] API call successful: {result}")
        return result

    def send_template_message(
        self,
        to: str,
        template_name: str,
        language_code: str = 'pt_BR',
        components: Optional[List[Dict]] = None
    ) -> Dict[str, Any]:
        """Send a template message."""
        payload = {
            'messaging_product': 'whatsapp',
            'recipient_type': 'individual',
            'to': to,
            'type': 'template',
            'template': {
                'name': template_name,
                'language': {
                    'code': language_code
                }
            }
        }
        
        if components:
            payload['template']['components'] = self._clean_template_components(components)
        
        return self._make_request(
            'POST',
            f'{self.phone_number_id}/messages',
            data=payload
        )

    def send_interactive_buttons(
        self,
        to: str,
        body_text: str,
        buttons: List[Dict[str, str]],
        header: Optional[Dict] = None,
        footer: Optional[str] = None,
        reply_to: Optional[str] = None
    ) -> Dict[str, Any]:
        """Send interactive button message."""
        button_list = []
        for i, btn in enumerate(buttons[:3]):
            button_list.append({
                'type': 'reply',
                'reply': {
                    'id': btn.get('id', f'btn_{i}'),
                    'title': btn['title'][:20]
                }
            })
        
        payload = {
            'messaging_product': 'whatsapp',
            'recipient_type': 'individual',
            'to': to,
            'type': 'interactive',
            'interactive': {
                'type': 'button',
                'body': {'text': body_text},
                'action': {'buttons': button_list}
            }
        }
        
        if header:
            payload['interactive']['header'] = header
        if footer:
            payload['interactive']['footer'] = {'text': footer}
        if reply_to:
            payload['context'] = {'message_id': reply_to}
        
        return self._make_request(
            'POST',
            f'{self.phone_number_id}/messages',
            data=payload
        )

    def send_location_request(
        self,
        to: str,
        body_text: str,
        reply_to: Optional[str] = None
    ) -> Dict[str, Any]:
        """Botão nativo "Enviar localização" (interactive location_request_message)."""
        payload = {
            'messaging_product': 'whatsapp',
            'recipient_type': 'individual',
            'to': to,
            'type': 'interactive',
            'interactive': {
                'type': 'location_request_message',
                'body': {'text': body_text},
                'action': {'name': 'send_location'},
            }
        }
        if reply_to:
            payload['context'] = {'message_id': reply_to}

        return self._make_request(
            'POST',
            f'{self.phone_number_id}/messages',
            data=payload
        )

    def send_interactive_list(
        self,
        to: str,
        body_text: str,
        button_text: str,
        sections: List[Dict],
        header: Optional[str] = None,
        footer: Optional[str] = None,
        reply_to: Optional[str] = None
    ) -> Dict[str, Any]:
        """Send interactive list message."""
        payload = {
            'messaging_product': 'whatsapp',
            'recipient_type': 'individual',
            'to': to,
            'type': 'interactive',
            'interactive': {
                'type': 'list',
                'body': {'text': body_text},
                'action': {
                    'button': button_text,
                    'sections': sections
                }
            }
        }
        
        if header:
            payload['interactive']['header'] = {'type': 'text', 'text': header}
        if footer:
            payload['interactive']['footer'] = {'text': footer}
        if reply_to:
            payload['context'] = {'message_id': reply_to}
        
        return self._make_request(
            'POST',
            f'{self.phone_number_id}/messages',
            data=payload
        )

    def get_product_catalogs(self) -> Dict[str, Any]:
        """List product catalogs connected to the account WABA."""
        if not self.account.waba_id:
            return {'data': []}
        return self._make_request('GET', f'{self.account.waba_id}/product_catalogs')

    def get_default_product_catalog_id(self) -> str:
        """Return the first configured/connected product catalog id for this WABA."""
        metadata_catalog_id = (self.account.metadata or {}).get('product_catalog_id')
        if metadata_catalog_id:
            return str(metadata_catalog_id)

        catalogs = self.get_product_catalogs().get('data', [])
        if not catalogs:
            raise WhatsAppAPIError(
                message='No WhatsApp product catalog connected to this WABA',
                code='catalog_not_found'
            )
        return str(catalogs[0]['id'])

    def send_product_list(
        self,
        to: str,
        sections: List[Dict],
        body_text: str,
        catalog_id: Optional[str] = None,
        header_text: Optional[str] = None,
        footer: Optional[str] = None,
        reply_to: Optional[str] = None
    ) -> Dict[str, Any]:
        """Send a WhatsApp native multi-product catalog message."""
        catalog_id = catalog_id or self.get_default_product_catalog_id()
        payload = {
            'messaging_product': 'whatsapp',
            'recipient_type': 'individual',
            'to': to,
            'type': 'interactive',
            'interactive': {
                'type': 'product_list',
                'header': {
                    'type': 'text',
                    'text': (header_text or 'Catalogo')[:60],
                },
                'body': {'text': body_text[:1024]},
                'action': {
                    'catalog_id': catalog_id,
                    'sections': sections[:10],
                },
            },
        }

        if footer:
            payload['interactive']['footer'] = {'text': footer[:60]}
        if reply_to:
            payload['context'] = {'message_id': reply_to}

        return self._make_request(
            'POST',
            f'{self.phone_number_id}/messages',
            data=payload
        )

    def send_catalog_message(
        self,
        to: str,
        body_text: str,
        footer: Optional[str] = None,
        thumbnail_product_retailer_id: Optional[str] = None,
        reply_to: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Send an interactive catalog_message — opens the full official
        WhatsApp catalog with the native cart (add/remove multiple items)."""
        payload = {
            'messaging_product': 'whatsapp',
            'recipient_type': 'individual',
            'to': to,
            'type': 'interactive',
            'interactive': {
                'type': 'catalog_message',
                'body': {'text': body_text[:1024]},
                'action': {
                    'name': 'catalog_message',
                },
            },
        }
        if thumbnail_product_retailer_id:
            payload['interactive']['action']['parameters'] = {
                'thumbnail_product_retailer_id': thumbnail_product_retailer_id,
            }
        if footer:
            payload['interactive']['footer'] = {'text': footer[:60]}
        if reply_to:
            payload['context'] = {'message_id': reply_to}

        return self._make_request(
            'POST',
            f'{self.phone_number_id}/messages',
            data=payload
        )

    def send_cta_url(
        self,
        to: str,
        body_text: str,
        url: str,
        display_text: str = 'Ver cardápio',
        header_image_url: Optional[str] = None,
        footer: Optional[str] = None,
        reply_to: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Mensagem com botão que abre um link (interactive cta_url).

        Dono, 23/12: o cardápio vai com foto NOSSA no cabeçalho (JPEG/PNG; WebP o
        WhatsApp recusa) e botão em português — o catalog_message tem "View
        catalog" fixo e capa estourada.
        """
        interactive = {
            'type': 'cta_url',
            'body': {'text': body_text[:1024]},
            'action': {
                'name': 'cta_url',
                'parameters': {'display_text': display_text[:20], 'url': url},
            },
        }
        if header_image_url:
            interactive['header'] = {'type': 'image', 'image': {'link': header_image_url}}
        if footer:
            interactive['footer'] = {'text': footer[:60]}
        payload = {
            'messaging_product': 'whatsapp',
            'recipient_type': 'individual',
            'to': to,
            'type': 'interactive',
            'interactive': interactive,
        }
        if reply_to:
            payload['context'] = {'message_id': reply_to}
        return self._make_request('POST', f'{self.phone_number_id}/messages', data=payload)

    def send_image(
        self,
        to: str,
        image_url: Optional[str] = None,
        image_id: Optional[str] = None,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None
    ) -> Dict[str, Any]:
        """Send an image message."""
        image_data = {}
        if image_url:
            image_data['link'] = image_url
        elif image_id:
            image_data['id'] = image_id
        
        if caption:
            image_data['caption'] = caption
        
        payload = {
            'messaging_product': 'whatsapp',
            'recipient_type': 'individual',
            'to': to,
            'type': 'image',
            'image': image_data
        }
        
        if reply_to:
            payload['context'] = {'message_id': reply_to}
        
        return self._make_request(
            'POST',
            f'{self.phone_number_id}/messages',
            data=payload
        )

    def send_document(
        self,
        to: str,
        document_url: Optional[str] = None,
        document_id: Optional[str] = None,
        filename: Optional[str] = None,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None
    ) -> Dict[str, Any]:
        """Send a document message."""
        document_data = {}
        if document_url:
            document_data['link'] = document_url
        elif document_id:
            document_data['id'] = document_id
        
        if filename:
            document_data['filename'] = filename
        if caption:
            document_data['caption'] = caption
        
        payload = {
            'messaging_product': 'whatsapp',
            'recipient_type': 'individual',
            'to': to,
            'type': 'document',
            'document': document_data
        }
        
        if reply_to:
            payload['context'] = {'message_id': reply_to}
        
        return self._make_request(
            'POST',
            f'{self.phone_number_id}/messages',
            data=payload
        )

    def send_audio(
        self,
        to: str,
        audio_url: Optional[str] = None,
        audio_id: Optional[str] = None,
        reply_to: Optional[str] = None,
        voice: bool = False,
    ) -> Dict[str, Any]:
        """Send an audio message. `voice=True`: nota de voz (OGG/Opus mono)."""
        audio_data = {}
        if audio_url:
            audio_data['link'] = audio_url
        elif audio_id:
            audio_data['id'] = audio_id
        if voice:
            audio_data['voice'] = True

        payload = {
            'messaging_product': 'whatsapp',
            'recipient_type': 'individual',
            'to': to,
            'type': 'audio',
            'audio': audio_data
        }

        if reply_to:
            payload['context'] = {'message_id': reply_to}

        return self._make_request('POST', f'{self.phone_number_id}/messages', data=payload)

    def send_video(
        self,
        to: str,
        video_url: Optional[str] = None,
        video_id: Optional[str] = None,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None
    ) -> Dict[str, Any]:
        """Send a video message."""
        video_data = {}
        if video_url:
            video_data['link'] = video_url
        elif video_id:
            video_data['id'] = video_id
        if caption:
            video_data['caption'] = caption

        payload = {
            'messaging_product': 'whatsapp',
            'recipient_type': 'individual',
            'to': to,
            'type': 'video',
            'video': video_data
        }

        if reply_to:
            payload['context'] = {'message_id': reply_to}

        return self._make_request('POST', f'{self.phone_number_id}/messages', data=payload)

    def send_location(
        self,
        to: str,
        latitude: float,
        longitude: float,
        name: Optional[str] = None,
        address: Optional[str] = None,
        reply_to: Optional[str] = None
    ) -> Dict[str, Any]:
        """Send a location message."""
        location_data = {
            'latitude': latitude,
            'longitude': longitude
        }
        
        if name:
            location_data['name'] = name
        if address:
            location_data['address'] = address
        
        payload = {
            'messaging_product': 'whatsapp',
            'recipient_type': 'individual',
            'to': to,
            'type': 'location',
            'location': location_data
        }
        
        if reply_to:
            payload['context'] = {'message_id': reply_to}
        
        return self._make_request(
            'POST',
            f'{self.phone_number_id}/messages',
            data=payload
        )

    def send_reaction(
        self,
        to: str,
        message_id: str,
        emoji: str
    ) -> Dict[str, Any]:
        """Send a reaction to a message."""
        payload = {
            'messaging_product': 'whatsapp',
            'recipient_type': 'individual',
            'to': to,
            'type': 'reaction',
            'reaction': {
                'message_id': message_id,
                'emoji': emoji
            }
        }
        
        return self._make_request(
            'POST',
            f'{self.phone_number_id}/messages',
            data=payload
        )

    def mark_as_read(self, message_id: str) -> Dict[str, Any]:
        """Mark a message as read."""
        payload = {
            'messaging_product': 'whatsapp',
            'status': 'read',
            'message_id': message_id
        }
        
        return self._make_request(
            'POST',
            f'{self.phone_number_id}/messages',
            data=payload
        )

    def get_media_url(self, media_id: str) -> str:
        """Get media URL from media ID."""
        response = self._make_request('GET', media_id)
        return response.get('url', '')

    def download_media(self, media_url: str) -> bytes:
        """Download media from URL."""
        try:
            response = requests.get(
                media_url,
                headers={'Authorization': f'Bearer {self.access_token}'},
                timeout=60
            )
            response.raise_for_status()
            return response.content
        except requests.exceptions.RequestException as e:
            logger.error(f"Failed to download media: {str(e)}")
            raise WhatsAppAPIError(
                message=f"Failed to download media: {str(e)}",
                code='media_download_failed'
            )

    def upload_media(
        self,
        file_data: bytes,
        mime_type: str,
        filename: str
    ) -> Dict[str, Any]:
        """Upload media to WhatsApp."""
        url = f"{self.base_url}/{self.phone_number_id}/media"
        
        files = {
            'file': (filename, file_data, mime_type)
        }
        data = {
            'messaging_product': 'whatsapp',
            'type': mime_type
        }
        
        try:
            response = requests.post(
                url,
                headers={'Authorization': f'Bearer {self.access_token}'},
                files=files,
                data=data,
                timeout=120
            )
            response.raise_for_status()
            return response.json()
        except requests.exceptions.HTTPError as e:
            body = ''
            try:
                body = e.response.text
            except Exception:
                pass
            logger.error(f"Failed to upload media: {str(e)} | response: {body}")
            raise WhatsAppAPIError(
                message=f"Failed to upload media: {str(e)} | {body}",
                code='media_upload_failed'
            )
        except requests.exceptions.RequestException as e:
            logger.error(f"Failed to upload media: {str(e)}")
            raise WhatsAppAPIError(
                message=f"Failed to upload media: {str(e)}",
                code='media_upload_failed'
            )

    def get_business_profile(self) -> Dict[str, Any]:
        """Get business profile information."""
        return self._make_request(
            'GET',
            f'{self.phone_number_id}/whatsapp_business_profile',
            params={'fields': 'about,address,description,email,profile_picture_url,websites,vertical'}
        )

    def update_business_profile(self, profile_data: Dict[str, Any]) -> Dict[str, Any]:
        """Update business profile."""
        payload = {
            'messaging_product': 'whatsapp',
            **profile_data
        }
        
        return self._make_request(
            'POST',
            f'{self.phone_number_id}/whatsapp_business_profile',
            data=payload
        )

    def get_templates(self, limit: int = 100) -> Dict[str, Any]:
        """Get message templates."""
        return self._make_request(
            'GET',
            f'{self.account.waba_id}/message_templates',
            params={'limit': limit}
        )

    def get_phone_numbers(self) -> Dict[str, Any]:
        """Get phone numbers associated with WABA."""
        return self._make_request(
            'GET',
            f'{self.account.waba_id}/phone_numbers'
        )

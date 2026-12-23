import logging
import hmac
import requests
from datetime import timedelta
from urllib.parse import quote as urlquote

from django.conf import settings
from django.db.models import OuterRef, Subquery
from django.contrib.auth import get_user_model
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from ..models import (
    InstagramAccount,
    InstagramCatalog,
    InstagramConversation,
    InstagramInsight,
    InstagramLive,
    InstagramMedia,
    InstagramMessage,
    InstagramProduct,
    InstagramScheduledPost,
)
from ..services import (
    InstagramAPI,
    InstagramDirectService,
    InstagramGraphService,
    InstagramLiveService,
    InstagramShoppingService,
)
from .serializers import (
    InstagramAccountSerializer,
    InstagramCatalogSerializer,
    InstagramConversationSerializer,
    InstagramInsightSerializer,
    InstagramLiveSerializer,
    InstagramMediaSerializer,
    InstagramMessageSerializer,
    InstagramProductSerializer,
    InstagramScheduledPostSerializer,
)

logger = logging.getLogger(__name__)


class InstagramAccountViewSet(viewsets.ModelViewSet):
    """Manage connected Instagram accounts."""

    queryset = InstagramAccount.objects.all()
    permission_classes = [IsAuthenticated]
    serializer_class = InstagramAccountSerializer

    def get_queryset(self):
        # Nenhuma flag de conta abre cross-tenant — nem is_staff nem is_superuser.
        return self.queryset.filter(user=self.request.user)

    @action(detail=True, methods=["get"], url_path="publicacoes")
    def publicacoes(self, request, pk=None):
        """As publicações da própria conta, prontas para a grade de escolha.

        Vem direto da Meta: o banco local (InstagramMedia) só tem o que algum
        fluxo antigo sincronizou, e o lojista precisa ver o post que ele acabou
        de publicar no celular.
        """
        conta = self.get_object()
        campos = 'id,caption,media_type,media_url,thumbnail_url,permalink,timestamp,comments_count'
        try:
            resposta = InstagramAPI(conta).get(
                f'{conta.instagram_business_id}/media',
                params={'fields': campos, 'limit': 24},
            )
        except Exception as erro:
            logger.warning('Instagram: não deu para listar publicações de %s: %s', conta.username, erro)
            return Response(
                {
                    'codigo': 'reconectar',
                    'detail': 'A Meta recusou o acesso a esta conta. Conecte o Instagram de novo.',
                },
                status=status.HTTP_409_CONFLICT,
            )

        return Response([
            {
                'id': item.get('id'),
                'legenda': item.get('caption') or '',
                # Vídeo não renderiza em <img>: a miniatura é o que a grade mostra.
                'imagem': item.get('thumbnail_url') or item.get('media_url'),
                'link': item.get('permalink'),
                'tipo': item.get('media_type'),
                'quando': item.get('timestamp'),
                'comentarios': item.get('comments_count') or 0,
            }
            for item in resposta.get('data', [])
        ])

    @action(detail=False, methods=["get"], url_path="connect-url", permission_classes=[IsAuthenticated])
    def connect_url(self, request):
        """Endereço do Login com Instagram para o lojista conectar a conta dele."""
        from ..services import login_instagram

        if not login_instagram.disponivel():
            return Response(
                {
                    "codigo": "instagram_indisponivel",
                    "error": "A conexão com o Instagram ainda não está disponível.",
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response({"url": login_instagram.url_de_autorizacao(request.user)})

    @action(detail=False, methods=["post"], url_path="connect", permission_classes=[IsAuthenticated])
    def connect(self, request):
        """Recebe o authorization code do Instagram Business Login e cria/atualiza a conta.

        Payload: { code: str }
        O frontend abre o popup OAuth do Instagram, que redireciona para /ig/callback,
        que por sua vez redireciona para o frontend com o code na URL.
        O frontend autenticado então chama este endpoint com o code.
        """
        code = request.data.get("code")

        if not code:
            return Response(
                {"error": "code é obrigatório"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        app_id = getattr(settings, "INSTAGRAM_APP_ID", "")
        app_secret = getattr(settings, "INSTAGRAM_APP_SECRET", "")
        if not app_id or not app_secret:
            return Response(
                {"error": "INSTAGRAM_APP_ID/INSTAGRAM_APP_SECRET não configurados no servidor"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # O redirect_uri deve ser exatamente o registrado no app Meta
        redirect_uri = getattr(
            settings,
            "INSTAGRAM_OAUTH_REDIRECT_URI",
            "https://backend.pastita.com.br/ig/callback",
        )

        # 1. Troca o code por short-lived token via Instagram Business Login
        try:
            token_resp = requests.post(
                "https://api.instagram.com/oauth/access_token",
                data={
                    "client_id": app_id,
                    "client_secret": app_secret,
                    "grant_type": "authorization_code",
                    "redirect_uri": redirect_uri,
                    "code": code,
                },
                timeout=30,
            )
            token_resp.raise_for_status()
            short_token = token_resp.json().get("access_token")
        except Exception:
            logger.exception("Instagram code exchange failed")
            return Response(
                {"error": "Falha ao trocar código por token Instagram. Verifique as configurações do app."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 2. Troca por long-lived token (~60 dias)
        try:
            ll_resp = requests.get(
                "https://graph.instagram.com/access_token",
                params={
                    "grant_type": "ig_exchange_token",
                    "client_id": app_id,
                    "client_secret": app_secret,
                    "access_token": short_token,
                },
                timeout=30,
            )
            ll_resp.raise_for_status()
            long_token = ll_resp.json().get("access_token", short_token)
        except Exception as exc:
            logger.warning("Instagram long-lived token exchange failed, using short token: %s", exc)
            long_token = short_token

        # 3. Busca informações da conta Instagram
        try:
            me_resp = requests.get(
                f"{settings.INSTAGRAM_GRAPH_URL}/me",
                params={
                    "fields": "id,username,name,biography,followers_count,follows_count,media_count,profile_picture_url,website",
                    "access_token": long_token,
                },
                timeout=30,
            )
            me_resp.raise_for_status()
            info = me_resp.json()
        except Exception as exc:
            logger.error("Instagram /me fetch failed: %s", exc)
            info = {}

        ig_id = info.get("id")
        if not ig_id:
            return Response(
                {"error": "Não foi possível obter ID da conta Instagram. Verifique as permissões do app."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 4. Cria ou atualiza a InstagramAccount
        account, created = InstagramAccount.objects.update_or_create(
            user=request.user,
            instagram_business_id=ig_id,
            defaults={
                "username": info.get("username", ig_id),
                "platform": "instagram",
                "access_token": long_token,
                "biography": info.get("biography", ""),
                "website": info.get("website", ""),
                "followers_count": info.get("followers_count", 0),
                "follows_count": info.get("follows_count", 0),
                "media_count": info.get("media_count", 0),
                "profile_picture_url": info.get("profile_picture_url", ""),
                "is_active": True,
            },
        )

        serializer = self.get_serializer(account)
        return Response(serializer.data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    @action(detail=True, methods=["post"])
    def sync(self, request, pk=None):
        account = self.get_object()
        api = InstagramAPI(account)
        try:
            info = api.get_account_info()
            account.username = info.get("username", account.username)
            account.biography = info.get("biography", "")
            account.website = info.get("website", "")
            account.followers_count = info.get("followers_count", 0)
            account.follows_count = info.get("follows_count", 0)
            account.media_count = info.get("media_count", 0)
            account.profile_picture_url = info.get("profile_picture_url", "")
            if "verified" in info:
                account.is_verified = info.get("verified", False)
            from django.utils import timezone
            account.last_sync_at = timezone.now()
            account.save()
            return Response({"status": "success", "message": "Conta sincronizada"})
        except Exception:
            logger.exception("Instagram account sync failed for account %s", account.id)
            return Response(
                {"status": "error", "message": "Erro ao sincronizar conta Instagram. Tente novamente."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=True, methods=["post"], url_path="refresh-page-token")
    def refresh_page_token(self, request, pk=None):
        """Renova o Page Access Token a partir do User Access Token já salvo.

        Chame este endpoint sempre que receber o erro
        'Page Access Token inválido ou expirado'.
        """
        account = self.get_object()
        api = InstagramAPI(account)
        try:
            api.refresh_page_token()
            return Response({"status": "success", "message": "Page Access Token renovado com sucesso."})
        except Exception:
            logger.exception("Instagram refresh_page_token failed for account %s", account.id)
            return Response(
                {"error": "Falha ao renovar Page Access Token. Verifique as permissões da conta."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=True, methods=["get"])
    def insights(self, request, pk=None):
        account = self.get_object()
        days = int(request.query_params.get("days", 30))
        since = timezone.now() - timedelta(days=days)
        until = timezone.now()

        api = InstagramAPI(account)
        graph_service = InstagramGraphService(api)

        try:
            insights = graph_service.get_account_insights(since, until)
            return Response(insights)
        except Exception:
            logger.exception("Instagram account insights failed for account %s", account.id)
            return Response(
                {"error": "Erro ao obter insights da conta Instagram. Tente novamente."},
                status=status.HTTP_400_BAD_REQUEST,
            )


class InstagramMediaViewSet(viewsets.ModelViewSet):
    """Manage Instagram media."""

    queryset = InstagramMedia.objects.all()
    permission_classes = [IsAuthenticated]
    serializer_class = InstagramMediaSerializer

    def get_queryset(self):
        # Nenhuma flag de conta abre cross-tenant.
        # O serializer embute `items` e `product_tags`: sem prefetch, 2 queries por mídia.
        return self.queryset.filter(account__user=self.request.user).prefetch_related(
            'items', 'product_tags',
        )

    def _resolve_own_account(self, account_id):
        """Devolve a InstagramAccount se pertencer ao usuário; levanta 403 caso contrário."""
        if not account_id:
            raise PermissionDenied('account_id é obrigatório.')
        user = self.request.user
        account = InstagramAccount.objects.filter(id=account_id, user=user).first()
        if account is None:
            raise PermissionDenied('Sem acesso a esta conta Instagram.')
        return account

    def perform_create(self, serializer):
        account_id = self.request.data.get('account')
        account = self._resolve_own_account(account_id)
        serializer.save(account=account)

    @action(detail=False, methods=["get"])
    def feed(self, request):
        queryset = self.get_queryset().filter(
            media_type__in=["IMAGE", "VIDEO", "CAROUSEL_ALBUM"]
        )
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=["get"])
    def stories(self, request):
        queryset = self.get_queryset().filter(media_type="STORY")
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=["get"])
    def reels(self, request):
        queryset = self.get_queryset().filter(media_type="REELS")
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=["post"])
    def publish(self, request, pk=None):
        media = self.get_object()
        api = InstagramAPI(media.account)
        graph_service = InstagramGraphService(api)

        try:
            result = graph_service.publish_media(
                media.media_type,
                media.media_url,
                media.caption,
            )
            media.instagram_media_id = result.get("id")
            media.status = "PUBLISHED"
            media.published_at = timezone.now()
            media.save(update_fields=["instagram_media_id", "status", "published_at", "updated_at"])
            return Response({"status": "success", "id": result.get("id")})
        except Exception:
            logger.exception("Instagram media publish failed for media %s", media.id)
            return Response(
                {"error": "Falha ao publicar mídia no Instagram. Tente novamente."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=True, methods=["post"])
    def schedule(self, request, pk=None):
        media = self.get_object()
        schedule_time = request.data.get("schedule_time")

        if not schedule_time:
            return Response(
                {"error": "schedule_time e obrigatorio"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        media.status = "SCHEDULED"
        media.scheduled_at = schedule_time
        media.save(update_fields=["status", "scheduled_at", "updated_at"])
        return Response({"status": "scheduled"})

    @action(detail=True, methods=["get"])
    def insights(self, request, pk=None):
        media = self.get_object()
        api = InstagramAPI(media.account)
        graph_service = InstagramGraphService(api)

        try:
            insights = graph_service.get_media_insights(media.instagram_media_id)
            return Response(insights)
        except Exception:
            logger.exception("Instagram media insights failed for media %s", media.id)
            return Response(
                {"error": "Erro ao obter insights da mídia. Tente novamente."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=True, methods=["get"])
    def comments(self, request, pk=None):
        media = self.get_object()
        api = InstagramAPI(media.account)
        graph_service = InstagramGraphService(api)

        try:
            comments = graph_service.get_comments(media.instagram_media_id)
            return Response(comments)
        except Exception:
            logger.exception("Instagram comments fetch failed for media %s", media.id)
            return Response(
                {"error": "Erro ao obter comentários da mídia. Tente novamente."},
                status=status.HTTP_400_BAD_REQUEST,
            )


class InstagramShoppingViewSet(viewsets.ViewSet):
    """Instagram shopping helpers."""

    permission_classes = [IsAuthenticated]

    def get_account(self):
        account_id = self.request.query_params.get("account_id")
        queryset = InstagramAccount.objects.filter(user=self.request.user)
        return get_object_or_404(queryset, id=account_id)

    @action(detail=False, methods=["get"])
    def catalogs(self, request):
        account = self.get_account()
        api = InstagramAPI(account)
        service = InstagramShoppingService(api)
        return Response(service.list_catalogs())

    @action(detail=False, methods=["get"])
    def products(self, request):
        account = self.get_account()
        catalog_id = request.query_params.get("catalog_id")
        api = InstagramAPI(account)
        service = InstagramShoppingService(api)
        return Response(service.list_products(catalog_id))

    @action(detail=False, methods=["post"])
    def tag_product(self, request):
        account_id = request.data.get("account_id") or request.query_params.get("account_id")
        queryset = InstagramAccount.objects.filter(user=request.user)
        account = get_object_or_404(queryset, id=account_id)

        media_id = request.data.get("media_id")
        product_id = request.data.get("product_id")
        x = request.data.get("x", 0.5)
        y = request.data.get("y", 0.5)

        api = InstagramAPI(account)
        service = InstagramShoppingService(api)

        try:
            tag = service.add_tag_to_media(media_id, product_id, x, y)
            return Response({"status": "success", "tag_id": str(tag.id)})
        except Exception:
            logger.exception("Instagram shopping tag failed for account %s", account.id)
            return Response(
                {"error": "Erro ao adicionar tag de produto. Tente novamente."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=False, methods=["get"])
    def settings(self, request):
        account = self.get_account()
        api = InstagramAPI(account)
        service = InstagramShoppingService(api)
        return Response(service.get_shopping_settings())


class InstagramLiveViewSet(viewsets.ModelViewSet):
    """Manage Instagram live records."""

    queryset = InstagramLive.objects.all()
    permission_classes = [IsAuthenticated]
    serializer_class = InstagramLiveSerializer

    def get_queryset(self):
        # Nenhuma flag de conta abre cross-tenant.
        # `comments` é embutido pelo serializer: sem prefetch, 1 query por live.
        return self.queryset.filter(account__user=self.request.user).prefetch_related('comments')

    @action(detail=True, methods=["post"])
    def start(self, request, pk=None):
        live = self.get_object()
        api = InstagramAPI(live.account)
        service = InstagramLiveService(api)

        try:
            result = service.start_live(str(live.id))
            return Response(result)
        except Exception:
            logger.exception("Instagram live start failed for live %s", live.id)
            return Response(
                {"error": "Erro ao iniciar transmissão ao vivo. Tente novamente."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=True, methods=["post"])
    def end(self, request, pk=None):
        live = self.get_object()
        api = InstagramAPI(live.account)
        service = InstagramLiveService(api)

        if service.end_live(str(live.id)):
            return Response({"status": "ended"})

        return Response({"error": "Falha ao finalizar"}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=["get"])
    def comments(self, request, pk=None):
        live = self.get_object()
        api = InstagramAPI(live.account)
        service = InstagramLiveService(api)
        return Response(service.get_comments(str(live.id)))


class InstagramConversationViewSet(viewsets.ModelViewSet):
    """Manage Instagram DM conversations."""

    queryset = InstagramConversation.objects.all()
    permission_classes = [IsAuthenticated]
    serializer_class = InstagramConversationSerializer

    def get_queryset(self):
        queryset = self.queryset.filter(
            is_active=True, account__user=self.request.user
        )
        account_id = self.request.query_params.get("account")
        if account_id:
            queryset = queryset.filter(account_id=account_id)
        latest = InstagramMessage.objects.filter(
            conversation=OuterRef('pk'), is_unsent=False
        ).order_by('-created_at')
        return queryset.annotate(
            _last_msg_type=Subquery(latest.values('message_type')[:1]),
            _last_msg_content=Subquery(latest.values('content')[:1]),
            _last_msg_created_at=Subquery(latest.values('created_at')[:1]),
        )

    def _resolve_own_account(self, account_id):
        if not account_id:
            raise PermissionDenied('account_id é obrigatório.')
        user = self.request.user
        account = InstagramAccount.objects.filter(id=account_id, user=user).first()
        if account is None:
            raise PermissionDenied('Sem acesso a esta conta Instagram.')
        return account

    def perform_create(self, serializer):
        account_id = self.request.data.get('account')
        account = self._resolve_own_account(account_id)
        serializer.save(account=account)

    @action(detail=True, methods=["get"])
    def messages(self, request, pk=None):
        conversation = self.get_object()
        queryset = conversation.messages.filter(is_unsent=False).order_by("created_at")
        serializer = InstagramMessageSerializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=["post"], url_path="send_message")
    def send_message(self, request, pk=None):
        conversation = self.get_object()
        message_type = (
            request.data.get("message_type")
            or request.data.get("type")
            or "TEXT"
        )
        content = request.data.get("content", "")
        media_url = request.data.get("media_url")
        reply_to_id = request.data.get("reply_to")

        api = InstagramAPI(conversation.account)
        service = InstagramDirectService(api)

        try:
            logger.info(
                "Instagram send request received: account=%s conversation=%s participant=%s message_type=%s user=%s",
                conversation.account_id,
                conversation.id,
                conversation.participant_id,
                str(message_type).upper(),
                request.user.id,
            )
            message = service.send_message(
                str(conversation.id),
                str(message_type).upper(),
                content=content,
                media_url=media_url,
                reply_to_id=reply_to_id,
            )
            serializer = InstagramMessageSerializer(message)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        except Exception:
            logger.exception(
                "Instagram send request failed: account=%s conversation=%s participant=%s",
                conversation.account_id,
                conversation.id,
                conversation.participant_id,
            )
            return Response(
                {"error": "Falha ao enviar mensagem Instagram. Tente novamente."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=True, methods=["post"], url_path="mark_as_read")
    def mark_as_read(self, request, pk=None):
        conversation = self.get_object()
        api = InstagramAPI(conversation.account)
        service = InstagramDirectService(api)

        if service.mark_as_read(str(conversation.id)):
            conversation.refresh_from_db()
            serializer = self.get_serializer(conversation)
            return Response(serializer.data)

        return Response({"error": "Falha ao marcar"}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=["post"])
    def archive(self, request, pk=None):
        conversation = self.get_object()
        api = InstagramAPI(conversation.account)
        service = InstagramDirectService(api)

        if service.archive_conversation(str(conversation.id)):
            return Response({"status": "archived"})

        return Response({"error": "Falha ao arquivar"}, status=status.HTTP_400_BAD_REQUEST)


class InstagramMessageViewSet(viewsets.ViewSet):
    """Operate on individual Instagram messages."""

    permission_classes = [IsAuthenticated]

    @action(detail=False, methods=["post"])
    def react(self, request):
        return Response({"status": "success"})

    @action(detail=False, methods=["post"])
    def unsend(self, request):
        return Response({"status": "success"})


class InstagramWebhookViewSet(viewsets.ViewSet):
    """Webhook endpoints used by Meta verification and delivery."""

    permission_classes = []

    def create(self, request):
        from ..services.instagram_webhook_service import InstagramWebhookService
        from ..webhooks.handlers import InstagramWebhookHandler

        signature = request.headers.get("X-Hub-Signature-256", "")
        if not InstagramWebhookHandler().verify_signature(request.body, signature):
            logger.warning("Instagram webhook: invalid or missing signature")
            return Response({"status": "error", "message": "Invalid signature"}, status=403)

        payload = request.data
        result = InstagramWebhookService().process_webhook(payload)
        return Response({"status": "received", **result})

    @action(detail=False, methods=["get"])
    def verify(self, request):
        mode = request.query_params.get("hub.mode")
        token = request.query_params.get("hub.verify_token")
        challenge = request.query_params.get("hub.challenge")

        verify_token = getattr(settings, "INSTAGRAM_WEBHOOK_VERIFY_TOKEN", "") or ""
        tokens_match = bool(verify_token) and hmac.compare_digest(
            (token or "").encode(),
            verify_token.encode(),
        )
        if mode == "subscribe" and tokens_match:
            return Response(int(challenge))
        return Response("Verification failed", status=403)


@csrf_exempt
def ig_oauth_callback(request):
    """Facebook Business Login OAuth callback — Messenger API for Instagram.

    Fluxo:
      1. Frontend abre popup para facebook.com/dialog/oauth com state assinado
      2. Facebook redireciona aqui com code + state
      3. Valida state → identifica o user
      4. Troca code por user token (graph.facebook.com)
      5. Troca por long-lived token (60 dias)
      6. GET /me/accounts → encontra página com instagram_business_account
      7. Busca info da conta Instagram
      8. Cria/atualiza InstagramAccount com page_access_token
      9. Redireciona popup para frontend com ?ig_connected=1
    """
    from ..services import login_instagram

    code = request.GET.get("code")
    state = request.GET.get("state", "")
    error = request.GET.get("error_description") or request.GET.get("error")

    if login_instagram.eh_deste_fluxo(state) or (error and not state):
        if error or not code:
            return HttpResponseRedirect(login_instagram.volta_ao_painel("cancelado"))
        try:
            user = login_instagram.usuario_do_state(state)
            login_instagram.concluir(user, code)
        except login_instagram.LoginFalhou as falha:
            return HttpResponseRedirect(login_instagram.volta_ao_painel(str(falha)))
        return HttpResponseRedirect(login_instagram.volta_ao_painel())

    # Fluxo antigo (login do Facebook). FRONTEND_URL é lista de CORS e quebrava
    # o endereço de volta; o painel tem endereço próprio.
    callback_base = f"{settings.PAINEL_URL}/instagram/callback"

    if error or not code:
        msg = urlquote(error or "authorization_failed", safe="")
        return HttpResponseRedirect(f"{callback_base}?ig_error={msg}")

    # 1. Valida o state → identifica o usuário (expira em 10 min)
    try:
        signer = TimestampSigner()
        user_id = signer.unsign(state, max_age=600)
    except (BadSignature, SignatureExpired):
        return HttpResponseRedirect(f"{callback_base}?ig_error=invalid_state")

    User = get_user_model()
    try:
        user = User.objects.get(id=user_id)
    except User.DoesNotExist:
        return HttpResponseRedirect(f"{callback_base}?ig_error=user_not_found")

    app_id = getattr(settings, "INSTAGRAM_APP_ID", "")
    app_secret = getattr(settings, "INSTAGRAM_APP_SECRET", "")
    redirect_uri = getattr(
        settings, "INSTAGRAM_OAUTH_REDIRECT_URI",
        f"{getattr(settings, 'BASE_URL', 'https://backend.pastita.com.br')}/ig/callback",
    )

    # 2. Troca code → short-lived user token (Facebook Graph API)
    try:
        token_resp = requests.get(
            f"{settings.META_GRAPH_URL}/oauth/access_token",
            params={
                "client_id": app_id,
                "client_secret": app_secret,
                "redirect_uri": redirect_uri,
                "code": code,
            },
            timeout=30,
        )
        token_resp.raise_for_status()
        short_token = token_resp.json().get("access_token")
        if not short_token:
            raise ValueError(f"Sem access_token: {token_resp.text}")
    except Exception as exc:
        logger.error("Facebook code exchange failed: %s", exc)
        return HttpResponseRedirect(f"{callback_base}?ig_error=token_exchange_failed")

    # 3. Troca por long-lived user token (~60 dias)
    try:
        ll_resp = requests.get(
            f"{settings.META_GRAPH_URL}/oauth/access_token",
            params={
                "grant_type": "fb_exchange_token",
                "client_id": app_id,
                "client_secret": app_secret,
                "fb_exchange_token": short_token,
            },
            timeout=30,
        )
        ll_resp.raise_for_status()
        long_token = ll_resp.json().get("access_token", short_token)
    except Exception:
        long_token = short_token

    # 4. Busca páginas com instagram_business_account inline
    try:
        pages_resp = requests.get(
            f"{settings.META_GRAPH_URL}/me/accounts",
            params={
                "access_token": long_token,
                "fields": "id,name,access_token,instagram_business_account",
            },
            timeout=30,
        )
        pages_resp.raise_for_status()
        pages = pages_resp.json().get("data", [])
    except Exception as exc:
        logger.error("Facebook /me/accounts failed: %s", exc)
        return HttpResponseRedirect(f"{callback_base}?ig_error=pages_fetch_failed")

    # 5. Encontra Instagram Business — tenta 3 caminhos em sequência

    ig_biz_id = None
    page_id = None
    page_token = None
    pages_info = ", ".join(p.get("name", p["id"]) for p in pages) or "nenhuma"

    # Caminho A: instagram_business_account inline nas páginas (conexão direta via Page Settings)
    for page in pages:
        biz = (page.get("instagram_business_account") or {}).get("id")
        if biz:
            ig_biz_id = biz
            page_id = page["id"]
            page_token = page.get("access_token", "")
            break

    # Caminho B: cada página com seu próprio Page Access Token (às vezes o user token não retorna o campo)
    if not ig_biz_id:
        for page in pages:
            p_token = page.get("access_token", "")
            if not p_token:
                continue
            try:
                p_resp = requests.get(
                    f"{settings.META_GRAPH_URL}/{page['id']}",
                    params={"fields": "instagram_business_account", "access_token": p_token},
                    timeout=15,
                )
                biz = (p_resp.json().get("instagram_business_account") or {}).get("id")
                if biz:
                    ig_biz_id = biz
                    page_id = page["id"]
                    page_token = p_token
                    break
            except Exception:
                continue

    # Caminho C: Business Manager → instagram_accounts (Meta Business Suite asset association)
    if not ig_biz_id:
        try:
            biz_resp = requests.get(
                f"{settings.META_GRAPH_URL}/me/businesses",
                params={"access_token": long_token, "fields": "id,name"},
                timeout=15,
            )
            businesses = biz_resp.json().get("data", [])
            for biz in businesses:
                ig_resp = requests.get(
                    f"{settings.META_GRAPH_URL}/{biz['id']}/instagram_accounts",
                    params={"access_token": long_token, "fields": "id,username"},
                    timeout=15,
                )
                ig_accounts = ig_resp.json().get("data", [])
                if ig_accounts:
                    ig_biz_id = ig_accounts[0]["id"]
                    logger.info("Instagram encontrado via Business Manager: %s", ig_biz_id)
                    break
        except Exception as exc:
            logger.warning("Business Manager path failed: %s", exc)

    if not ig_biz_id:
        msg = urlquote(
            f"Instagram Business não encontrado. Páginas verificadas: {pages_info}. "
            "Acesse sua Página do Facebook → Configurações → Instagram → Conectar Conta (não o Business Suite).",
            safe="",
        )
        return HttpResponseRedirect(f"{callback_base}?ig_error={msg}")

    # 6. Busca informações da conta Instagram via Graph API
    token_for_info = page_token or long_token
    try:
        info_resp = requests.get(
            f"{settings.META_GRAPH_URL}/{ig_biz_id}",
            params={
                "fields": "id,username,name,biography,website,followers_count,follows_count,media_count,profile_picture_url",
                "access_token": token_for_info,
            },
            timeout=30,
        )
        info_resp.raise_for_status()
        info = info_resp.json()
    except Exception as exc:
        logger.warning("Instagram info fetch failed (non-fatal): %s", exc)
        info = {"id": ig_biz_id}

    # 7. Cria ou atualiza InstagramAccount
    InstagramAccount.objects.update_or_create(
        user=user,
        instagram_business_id=ig_biz_id,
        defaults={
            "username": info.get("username", ig_biz_id),
            "platform": "instagram",
            "facebook_page_id": page_id,
            "access_token": long_token,
            "page_access_token": page_token or "",
            "biography": info.get("biography", ""),
            "website": info.get("website", ""),
            "followers_count": info.get("followers_count", 0),
            "follows_count": info.get("follows_count", 0),
            "media_count": info.get("media_count", 0),
            "profile_picture_url": info.get("profile_picture_url", ""),
            "is_active": True,
        },
    )

    return HttpResponseRedirect(f"{callback_base}?ig_connected=1")

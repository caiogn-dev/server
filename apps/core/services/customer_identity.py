"""
Shared customer identity helpers for storefront checkout and WhatsApp auth.
"""
from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Optional, Tuple

from django.contrib.auth import get_user_model

from apps.core.models import UserProfile
from apps.core.utils import clean_cpf, normalize_phone_number

if TYPE_CHECKING:
    from apps.stores.models import Store

logger = logging.getLogger(__name__)


#: Largura real de cada coluna de `store_customer_addresses`. Mantida aqui
#: porque e o ultimo ponto antes do INSERT — e porque o banco recusar por
#: estouro custa a venda inteira, nao o campo.
CAMPOS_DO_ENDERECO = {
    "street": 255,
    "number": 20,
    "complement": 100,
    "neighborhood": 100,
    "city": 100,
    "state": 2,
    "zip_code": 10,
    "reference": 255,
}
LARGURA_DO_FORMATTED = 500


class CustomerIdentityService:
    """Resolve and persist customer identity across checkout and auth flows."""

    PLACEHOLDER_DOMAIN = "@pastita.local"

    @staticmethod
    def digits_only(value: str) -> str:
        return "".join(ch for ch in str(value or "") if ch.isdigit())

    @classmethod
    def is_placeholder_email(cls, email: str) -> bool:
        """True para e-mails de fallback interno (não devem ir ao cliente)."""
        value = (email or "").strip().lower()
        return (
            not value
            or value.endswith(cls.PLACEHOLDER_DOMAIN)
            or value.endswith("@cardapidex.local")
            or value.endswith("@anonimizado.local")
        )

    @classmethod
    def public_email(cls, email: str):
        """E-mail seguro para exibição: None se for placeholder interno (LGPD)."""
        return None if cls.is_placeholder_email(email) else email

    @staticmethod
    def is_placeholder_name(name: str) -> bool:
        """True para nomes de fallback (cliente_..., desconhecido, vazio, telefone).

        Telefone no lugar do nome (ex.: "63981275718") vinha do login por código
        do WhatsApp e contava como nome real: o nome dos pedidos nunca entrava e a
        cliente sumia da busca por nome no Novo pedido (Marleny, 05/10).
        """
        value = (name or "").strip().lower()
        if not value or value.startswith("cliente_") or value == "desconhecido":
            return True
        # Os nomes reserva que o próprio sistema escreve quando não sabe o nome.
        # "Cliente WhatsApp" contava como nome real e sobrescreveu o cadastro da
        # Enna (CE-2610141687, 14/10).
        if re.fullmatch(r"cliente( (whatsapp|web|pdv|balc[aã]o|site|app))?", value):
            return True
        return bool(re.fullmatch(r"[\d\s()+.\-]+", value)) and len(re.sub(r"\D", "", value)) >= 8

    @classmethod
    def nome_para_pedido(cls, nome: str, *, phone: str = "", user=None) -> str:
        """Nome que vai no pedido: o digitado, salvo quando é só o telefone e o
        cadastro conhece o nome de verdade (Marleny, CE-2610052174, 05/10)."""
        if not cls.is_placeholder_name(nome):
            return nome
        try:
            from apps.users.models import UnifiedUser
            candidatos = []
            if user is not None:
                candidatos.append(
                    UnifiedUser.objects.filter(django_user=user).values_list("name", flat=True).first()
                )
                candidatos.append(f"{user.first_name} {user.last_name}".strip())
            digitos = cls.digits_only(phone)
            if len(digitos) >= 10:
                candidatos.append(
                    UnifiedUser.objects.filter(phone_number__endswith=digitos[-10:])
                    .values_list("name", flat=True).first()
                )
            for candidato in candidatos:
                if candidato and not cls.is_placeholder_name(candidato):
                    return candidato
        except Exception:
            logger.debug("[IDENTITY] nome_para_pedido: sem cadastro para %s", phone)
        return nome

    @classmethod
    def melhor_nome(cls, phone: str, *, store=None) -> str:
        """O nome de verdade do cliente para um pedido novo, ou ''.

        Ordem: o último pedido nesta loja com nome real (é o que o cliente
        escreveu ou a loja confirmou), o cadastro, e por fim o nome do contato
        no WhatsApp — sem emoji ("🌸 Enna  Hannes 🌸" → "Enna Hannes").
        """
        digitos = cls.digits_only(phone)
        candidatos = []
        if store is not None and len(digitos) >= 8:
            from apps.stores.models import StoreOrder
            candidatos.extend(
                StoreOrder.objects.filter(store=store, customer_phone__endswith=digitos[-8:])
                .order_by("-created_at").values_list("customer_name", flat=True)[:5]
            )
        candidatos.append(cls.nome_para_pedido("", phone=phone))
        try:
            candidatos.append(cls.whatsapp_name(phone))
        except Exception:
            logger.debug("[IDENTITY] melhor_nome: sem contato para %s", phone)
        for candidato in candidatos:
            limpo = cls.clean_name(candidato or "")
            if limpo:
                return limpo
        return ""

    @classmethod
    def public_name(cls, name: str):
        """Nome seguro para exibição: None se for placeholder interno."""
        return None if cls.is_placeholder_name(name) else name

    @classmethod
    def clean_name(cls, raw: str) -> str:
        """Nome de exibição limpo: remove emojis/símbolos, colapsa espaços.
        Retorna '' se o resultado for placeholder (não usar como nome real)."""
        if not raw:
            return ""
        limpo = re.sub(r"[^\w\s.'\-]", "", raw, flags=re.UNICODE)
        limpo = re.sub(r"\s+", " ", limpo).strip(" .-'")
        return "" if cls.is_placeholder_name(limpo) else limpo

    @classmethod
    def whatsapp_name(cls, phone: str) -> str:
        """Melhor nome vindo do contato do WhatsApp para este telefone.

        O webhook já salva o nome do perfil em Conversation.contact_name. Aqui a
        gente reaproveita isso para NÃO criar cliente como 'Desconhecido' — é a
        raiz do problema. Limpa emojis/símbolos; '' se não houver nome usável.
        """
        digits = cls.digits_only(phone)
        if not digits:
            return ""
        tail = digits[-10:]
        try:
            from apps.conversations.models import Conversation
            conv = (
                Conversation.objects
                .filter(phone_number__endswith=tail)
                .exclude(contact_name="")
                .order_by("-updated_at")
                .first()
            )
        except Exception:
            return ""
        if not conv or not conv.contact_name:
            return ""
        return cls.clean_name(conv.contact_name)

    @classmethod
    def phone_candidates(cls, phone_number: str) -> list[str]:
        digits = cls.digits_only(phone_number)
        if not digits:
            return []

        normalized = normalize_phone_number(digits)
        candidates = {digits, normalized, f"+{digits}", f"+{normalized}"}

        if normalized.startswith("55") and len(normalized) > 11:
            local_digits = normalized[2:]
            candidates.add(local_digits)
            candidates.add(f"+{local_digits}")

        # O wa_id do WhatsApp chega na forma anterior ao nono dígito
        # (556384354052) e o cadastro grava com o 9 (5563984354052): sem a
        # forma antiga, pedido do bot não contava no histórico do cliente.
        # Só celular BR — 55 + DDD + 9 + assinante que começa com 6-9.
        if (
            len(normalized) == 13 and normalized.startswith("55")
            and normalized[4] == "9" and normalized[5] in "6789"
        ):
            legado = normalized[:4] + normalized[5:]
            candidates.update({legado, f"+{legado}"})

        return [candidate for candidate in candidates if candidate]

    @staticmethod
    def split_name(full_name: str) -> Tuple[str, str]:
        parts = (full_name or "").strip().split(" ", 1)
        first_name = parts[0] if parts and parts[0] else ""
        last_name = parts[1] if len(parts) > 1 else ""
        return first_name, last_name

    @staticmethod
    def normalize_state(state: str, fallback: str = "") -> str:
        value = str(state or fallback or "").strip()
        if not value:
            return ""

        if len(value) == 2 and value.isalpha():
            return value.upper()

        letters_only = "".join(ch for ch in value if ch.isalpha())
        if len(letters_only) >= 2:
            return letters_only[:2].upper()

        return value.upper()[:2]

    @classmethod
    def generate_unique_username(cls, base_username: str) -> str:
        user_model = get_user_model()
        cleaned = "".join(
            ch if ch.isalnum() else "_"
            for ch in (base_username or "cliente")
        ).strip("_").lower() or "cliente"
        cleaned = cleaned[:24]

        username = cleaned
        counter = 1
        while user_model.objects.filter(username=username).exists():
            suffix = str(counter)
            username = f"{cleaned[:max(1, 24 - len(suffix))]}{suffix}"
            counter += 1

        return username

    @classmethod
    def _placeholder_email(cls, phone_number: str, username: str) -> str:
        phone_digits = cls.digits_only(phone_number)
        if phone_digits:
            return f"{phone_digits}{cls.PLACEHOLDER_DOMAIN}"
        return f"{username}{cls.PLACEHOLDER_DOMAIN}"

    @classmethod
    def resolve_user(
        cls,
        *,
        email: str = "",
        phone: str = "",
        full_name: str = "",
        user=None,
        create: bool = True,
    ):
        """
        Resolve or create a Django auth user using email and phone.

        Phone match has priority because WhatsApp auth is phone-based.
        """
        user_model = get_user_model()
        normalized_email = (email or "").strip().lower()
        normalized_phone = normalize_phone_number(phone) if cls.digits_only(phone) else ""
        first_name, last_name = cls.split_name(full_name)

        if user and getattr(user, "is_authenticated", False):
            profile, _ = UserProfile.objects.get_or_create(user=user)
            return user, profile, False

        profile = None
        phone_user = None
        email_user = None
        user_created = False

        if normalized_phone:
            profile = (
                UserProfile.objects.select_related("user")
                .filter(phone__in=cls.phone_candidates(normalized_phone))
                .exclude(user__is_staff=True)
                .exclude(user__is_superuser=True)
                .first()
            )
            if profile:
                phone_user = profile.user

        if normalized_email:
            email_user = (
                user_model.objects
                .filter(email__iexact=normalized_email)
                .exclude(is_staff=True)
                .exclude(is_superuser=True)
                .first()
            )

        if phone_user and email_user and phone_user.id != email_user.id:
            logger.warning(
                "Customer identity conflict between phone and email. "
                "Prioritizing phone-matched user for WhatsApp continuity. "
                "phone=%s email=%s phone_user_id=%s email_user_id=%s",
                normalized_phone,
                normalized_email,
                phone_user.id,
                email_user.id,
            )

        resolved_user = phone_user or email_user

        if not resolved_user and create:
            username = cls.generate_unique_username(
                f"cliente_{normalized_phone or normalized_email.split('@')[0] or 'guest'}"
            )
            resolved_user = user_model.objects.create(
                username=username,
                email=normalized_email or cls._placeholder_email(normalized_phone, username),
                first_name=first_name,
                last_name=last_name,
                is_active=True,
            )
            resolved_user.set_unusable_password()
            resolved_user.save(update_fields=["password"])
            user_created = True

        if not resolved_user:
            return None, None, False

        profile = profile or UserProfile.objects.select_related("user").filter(user=resolved_user).first()
        if not profile:
            profile = UserProfile.objects.create(user=resolved_user)

        user_updates = []
        # Nome reserva nunca apaga nome de verdade — só preenche cadastro vazio.
        nome_e_reserva = cls.is_placeholder_name(full_name)
        if nome_e_reserva and (resolved_user.first_name or resolved_user.last_name):
            first_name = last_name = ""
        if not resolved_user.is_staff and not resolved_user.is_superuser:
            if first_name and resolved_user.first_name != first_name:
                resolved_user.first_name = first_name
                user_updates.append("first_name")
            if last_name and resolved_user.last_name != last_name:
                resolved_user.last_name = last_name
                user_updates.append("last_name")

        if normalized_email and normalized_email != (resolved_user.email or "").strip().lower():
            email_in_use = user_model.objects.filter(email__iexact=normalized_email).exclude(id=resolved_user.id).exists()
            if not email_in_use:
                resolved_user.email = normalized_email
                user_updates.append("email")

        if user_updates:
            resolved_user.save(update_fields=user_updates)

        profile_updates = []
        if normalized_phone and profile.phone != normalized_phone:
            profile.phone = normalized_phone
            profile_updates.append("phone")

        if profile_updates:
            profile.save(update_fields=profile_updates)

        return resolved_user, profile, user_created

    # Cauda de rótulo: ", Palmas-TO", ", Palmas, TO", ", Palmas" — com ou sem os
    # separadores vazios que o PDV antigo deixava para trás (",  — ,").
    @staticmethod
    def _tirar_cauda_de_rotulo(street: str, city: str, state: str) -> str:
        """Remove do fim da rua o rótulo cidade/UF que já foi colado ali antes.

        O `formatted` deste serviço é `rua, ..., cidade, UF`. Quando esse texto
        volta como `street` — foi o que o PDV fazia a cada pedido — a rua ganha
        um ", cidade-UF" por pedido e nunca mais para de crescer. Tirar a cauda
        torna a montagem idempotente: `f(f(x)) == f(x)`.

        Só corta o que está no FIM e precedido de vírgula, então "Avenida Palmas
        Brasil, 120" (rua que apenas contém o nome da cidade) fica intacta.
        """
        if not street or not city:
            return street

        caudas = [f"{city}-{state}", f"{city}, {state}", city] if state else [city]
        limpo = street.strip()

        # Enquanto houver cauda, tira: dois pedidos = duas gerações de rótulo.
        for _ in range(10):
            antes = limpo
            for cauda in caudas:
                if limpo.lower().endswith(cauda.lower()):
                    candidato = limpo[: -len(cauda)].rstrip()
                    # Só é cauda se veio depois de vírgula. "Palmas" sozinho como
                    # nome de rua inteiro não é rótulo — não sobra nada.
                    if candidato.endswith(","):
                        limpo = candidato.rstrip(", ").rstrip()
                        break
            else:
                break
            # Restos do template antigo: ",  — ," vira " — " e depois nada.
            limpo = limpo.rstrip().rstrip("—").rstrip(", ").rstrip()
            if limpo == antes:
                break

        return limpo or street.strip()

    @classmethod
    def rua_sem_cauda(cls, street: str, *, numero: str = "", complemento: str = "",
                      bairro: str = "", cidade: str = "", uf: str = "") -> str:
        """Tira da rua a cópia do endereço formatado que foi colada nela.

        O `formatted` é `rua, número, complemento - bairro, cidade, UF`. Quando
        ele volta como `street` a rua ganha uma cópia inteira por pedido — a
        Flávia (Cê Saladas) chegou a três: "Quadra 501 Sul Avenida NS 1, 9,
        Recepção da ortolife , espaço life - Centro, Palmas, TO, 9, …".
        `_tirar_cauda_de_rotulo` só conhecia ", cidade, UF".

        Corta a partir da primeira ", <número>, " (ou ", <número>" no fim)
        SÓ quando o que vem depois é feito das peças do próprio endereço.
        "Alameda 9, Quadra 501 Sul" fica intacta: o número está no meio e o
        resto não é complemento/bairro/cidade.
        """
        limpo = cls._tirar_cauda_de_rotulo(street or "", cidade, uf)
        numero = (numero or "").strip()
        if not limpo or not numero:
            return limpo

        # As peças quebradas pelos MESMOS separadores da cauda: complemento
        # também tem vírgula ("Recepção da ortolife , espaço life").
        separador = r"\s*(?:,| - | · | — )\s*"
        pecas = {
            cls.chave_de_texto(fatia)
            for p in (numero, complemento, bairro, cidade, uf) if p and p.strip()
            for fatia in re.split(separador, p) if fatia.strip()
        }
        marcador = f", {numero}"
        inicio = 0
        while True:
            i = limpo.find(marcador, inicio)
            if i <= 0:
                return limpo
            resto = limpo[i + 2:]
            fatias = [f for f in re.split(separador, resto) if f.strip()]
            if fatias and all(cls.chave_de_texto(f) in pecas for f in fatias):
                return limpo[:i].rstrip(" ,") or limpo
            inicio = i + 1

    @staticmethod
    def chave_de_texto(texto: str) -> str:
        """Minúsculo, sem acento e com espaço único — para comparar, nunca para exibir."""
        import unicodedata
        sem_acento = "".join(
            c for c in unicodedata.normalize("NFD", str(texto or "").lower())
            if unicodedata.category(c) != "Mn"
        )
        return " ".join(sem_acento.split())

    @classmethod
    def chave_do_lugar(cls, street: str, number: str = "", complement: str = "") -> tuple:
        """O que faz dois endereços serem o MESMO lugar: rua, número e complemento.

        Sem maiúscula, acento e espaço sobrando — "SECRETARIA DA CIDADANIA E
        JUSTICA" e "Secretaria da Cidadania e Justiça" são a mesma porta.
        Bairro/cidade/CEP não entram: vêm vazios em metade dos pedidos e fariam
        o mesmo lugar parecer outro.
        """
        return (cls.chave_de_texto(street), cls.chave_de_texto(number), cls.chave_de_texto(complement))

    @classmethod
    def _build_address_record(cls, delivery_address: Optional[dict], store: Optional["Store"] = None) -> Optional[dict]:
        address = dict(delivery_address or {})
        cidade = str(address.get("city") or getattr(store, "city", "") or "").strip()
        uf = cls.normalize_state(address.get("state") or "", fallback=getattr(store, "state", ""))
        numero = str(address.get("number") or "").strip()
        complemento = str(address.get("complement") or "").strip()

        # 🚨 O que nao cabe em `number` E complemento, nao lixo.
        #
        # 11/09/2026: a cliente SARAH ALBUQUERQUE perdeu o pedido tres vezes
        # seguidas na Ce Saladas. Endereco de Palmas — "508 Norte, Alameda 11,
        # HM 02" —, onde o numero da casa e o "HM 02" e ja tinha ido no campo
        # Rua. No campo Numero ela escreveu o que faltava: "Apto 402 bloco c
        # res trianon", 28 caracteres numa coluna varchar(20). O Postgres
        # recusou o INSERT, o `except Exception` do checkout devolveu
        # "Erro ao processar checkout." e ela tentou identico mais duas vezes
        # antes de desistir.
        #
        # Truncar em 20 trocaria a venda perdida por um endereco errado: o
        # entregador sairia sem saber o apartamento. Texto que nao cabe num
        # numero nao E um numero — vai para o complemento, que e o campo dele.
        if len(numero) > CAMPOS_DO_ENDERECO["number"]:
            complemento = f"{numero} - {complemento}" if complemento else numero
            numero = ""

        normalized = {
            "street": cls.rua_sem_cauda(
                (address.get("street") or address.get("address") or "").strip(),
                numero=numero, complemento=complemento,
                bairro=str(address.get("neighborhood") or "").strip(),
                cidade=cidade, uf=uf,
            ),
            "number": numero,
            "complement": complemento,
            "neighborhood": str(address.get("neighborhood") or "").strip(),
            "city": cidade,
            "state": uf,
            "zip_code": cls.digits_only(address.get("zip_code") or ""),
            "reference": str(address.get("reference") or address.get("landmark") or "").strip(),
        }

        # Trava a CLASSE, nao so o `number`: qualquer campo que estoure derruba
        # a venda do mesmo jeito, com a mesma mensagem inutil. Endereco digitado
        # por gente e texto livre, e texto livre sempre acha a borda.
        for campo, largura in CAMPOS_DO_ENDERECO.items():
            normalized[campo] = normalized[campo][:largura]

        if not any(normalized.values()):
            return None

        line_1 = normalized["street"]
        if normalized["number"]:
            line_1 = f"{line_1}, {normalized['number']}" if line_1 else normalized["number"]

        extras = [normalized["complement"], normalized["neighborhood"]]
        line_2 = " - ".join([value for value in extras if value])
        normalized["formatted"] = ", ".join(
            [part for part in [line_1, line_2, normalized["city"], normalized["state"]] if part]
        )[:LARGURA_DO_FORMATTED]
        return normalized

    @classmethod
    def sync_checkout_customer(
        cls,
        *,
        store: "Store",
        customer_name: str = "",
        email: str = "",
        phone: str = "",
        cpf: str = "",
        delivery_method: str = "",
        delivery_address: Optional[dict] = None,
        accepts_marketing: Optional[bool] = None,
        user=None,
    ) -> dict:
        """
        Persist checkout customer data across User, UserProfile and StoreCustomer.
        """
        resolved_user, profile, user_created = cls.resolve_user(
            email=email,
            phone=phone,
            full_name=customer_name,
            user=user,
            create=True,
        )

        if not resolved_user or not profile:
            return {
                "user": None,
                "profile": None,
                "store_customer": None,
                "user_created": False,
            }

        normalized_phone = normalize_phone_number(phone) if cls.digits_only(phone) else ""
        normalized_cpf = clean_cpf(cpf or "")
        normalized_address = (
            cls._build_address_record(delivery_address, store=store)
            if delivery_method == "delivery"
            else None
        )
        # Sem rua, bairro, número, complemento, referência nem CEP não há lugar:
        # o registro só herdou cidade e UF da loja. Virava um "Palmas, TO" novo a
        # cada pedido (sem chave de lugar nenhum se reconhece) e tomava o padrão
        # do endereço bom (10/12: 10 clientes da Cê com cópias).
        if normalized_address and not any(normalized_address.get(c) for c in (
                "street", "number", "complement", "neighborhood", "reference", "zip_code")):
            normalized_address = None

        profile_updates = []
        if normalized_phone and profile.phone != normalized_phone:
            profile.phone = normalized_phone
            profile_updates.append("phone")
        if normalized_cpf and profile.cpf != normalized_cpf:
            profile.cpf = normalized_cpf
            profile_updates.append("cpf")
        if normalized_address:
            if normalized_address["formatted"] and profile.address != normalized_address["formatted"]:
                profile.address = normalized_address["formatted"]
                profile_updates.append("address")
            if normalized_address["city"] and profile.city != normalized_address["city"]:
                profile.city = normalized_address["city"]
                profile_updates.append("city")
            if normalized_address["state"] and profile.state != normalized_address["state"]:
                profile.state = normalized_address["state"]
                profile_updates.append("state")
            if normalized_address["zip_code"] and profile.zip_code != normalized_address["zip_code"]:
                profile.zip_code = normalized_address["zip_code"]
                profile_updates.append("zip_code")

        if profile_updates:
            profile.save(update_fields=profile_updates)

        from apps.stores.models import StoreCustomer

        store_customer, _ = StoreCustomer.objects.get_or_create(
            store=store,
            user=resolved_user,
            defaults={
                "phone": normalized_phone,
                "whatsapp": normalized_phone,
            },
        )

        store_customer_updates = []
        # LGPD: consentimento de marketing (opt-in). Registra timestamp ao consentir.
        if accepts_marketing is not None and store_customer.accepts_marketing != bool(accepts_marketing):
            store_customer.accepts_marketing = bool(accepts_marketing)
            store_customer_updates.append("accepts_marketing")
            if accepts_marketing:
                from django.utils import timezone as _tz
                store_customer.marketing_opt_in_at = _tz.now()
                store_customer_updates.append("marketing_opt_in_at")
        if normalized_phone and store_customer.phone != normalized_phone:
            store_customer.phone = normalized_phone
            store_customer_updates.append("phone")
        if normalized_phone and store_customer.whatsapp != normalized_phone:
            store_customer.whatsapp = normalized_phone
            store_customer_updates.append("whatsapp")

        if normalized_address:
            from apps.stores.models import StoreCustomerAddress
            # Mesmo LUGAR, não mesmo texto: `formatted` idêntico deixava passar
            # "SECRETARIA…" × "Secretaria…" e cada geração da rua empilhada.
            chave = cls.chave_do_lugar(
                normalized_address.get("street", ""),
                normalized_address.get("number", ""),
                normalized_address.get("complement", ""),
            )
            existing = next(
                (
                    a for a in StoreCustomerAddress.objects.filter(customer=store_customer)
                    if cls.chave_do_lugar(
                        cls.rua_sem_cauda(a.street, numero=a.number, complemento=a.complement,
                                          bairro=a.neighborhood, cidade=a.city, uf=a.state),
                        a.number, a.complement,
                    ) == chave
                ),
                None,
            ) if any(chave) else None
            if existing and (existing.street != normalized_address.get("street", "")
                             or existing.formatted != normalized_address.get("formatted", "")):
                # A rua guardada pode ser uma geração empilhada: fica a limpa.
                existing.street = normalized_address.get("street", "")
                existing.formatted = normalized_address.get("formatted", "")
                existing.save(update_fields=["street", "formatted"])

            if not existing:
                StoreCustomerAddress.objects.filter(
                    customer=store_customer, is_default=True
                ).update(is_default=False)
                StoreCustomerAddress.objects.create(
                    customer=store_customer,
                    street=normalized_address.get("street", ""),
                    number=normalized_address.get("number", ""),
                    complement=normalized_address.get("complement", ""),
                    neighborhood=normalized_address.get("neighborhood", ""),
                    city=normalized_address.get("city", ""),
                    state=normalized_address.get("state", ""),
                    zip_code=normalized_address.get("zip_code", ""),
                    reference=normalized_address.get("reference", ""),
                    formatted=normalized_address.get("formatted", ""),
                    is_default=True,
                )
            elif not existing.is_default:
                existing.set_as_default()


        if store_customer_updates:
            store_customer.save(update_fields=store_customer_updates)

        # Cria/linka o UnifiedUser (modelo CRM canônico — a busca de clientes do
        # dashboard consulta UnifiedUser). Antes só LINKAVA um existente, então
        # cliente novo cadastrado no "Novo Pedido" não aparecia na busca depois.
        if store_customer.unified_user_id is None:
            try:
                from apps.users.models import UnifiedUser
                real_email = email if (email and not email.endswith(".invalid")) else ""
                if normalized_phone or real_email:
                    unified, _ = UnifiedUser.resolve(
                        phone=normalized_phone,
                        email=real_email,
                        name=customer_name,
                        django_user=resolved_user,
                    )
                    if unified:
                        store_customer.unified_user = unified
                        store_customer.save(update_fields=["unified_user"])
            except Exception:
                logger.debug("[IDENTITY] Não foi possível criar/linkar UnifiedUser ao StoreCustomer")

        return {
            "user": resolved_user,
            "profile": profile,
            "store_customer": store_customer,
            "user_created": user_created,
        }


    @classmethod
    def anonymize_user(cls, user) -> str:
        """LGPD art. 18: anonimiza os dados pessoais do titular (direito ao esquecimento).

        Anonimiza em vez de hard-delete para preservar integridade do histórico de
        pedidos — dado anonimizado deixa de ser dado pessoal. Idempotente.
        Retorna o e-mail placeholder usado.
        """
        from django.utils import timezone
        placeholder_email = f"removido_{user.pk}@anonimizado.local"
        placeholder_handle = f"removido_{user.pk}"

        # Django auth user
        user.first_name = "Cliente"
        user.last_name = "removido"
        user.email = placeholder_email
        if getattr(user, 'username', None):
            user.username = placeholder_handle
        user.is_active = False
        user.save(update_fields=["first_name", "last_name", "email", "username", "is_active"])

        # UnifiedUser
        uni = getattr(user, "unified_profile", None)
        if uni:
            uni.name = "Cliente removido"
            uni.email = placeholder_email
            uni.phone_number = placeholder_handle
            uni.profile_picture = ""
            uni.save(update_fields=["name", "email", "phone_number", "profile_picture"])

        # StoreCustomer + endereços (PII)
        from apps.stores.models import StoreCustomer, StoreCustomerAddress
        for sc in StoreCustomer.objects.filter(user=user):
            sc.phone = ""
            sc.whatsapp = ""
            sc.accepts_marketing = False
            sc.marketing_opt_in_at = None
            sc.save(update_fields=["phone", "whatsapp", "accepts_marketing", "marketing_opt_in_at"])
            StoreCustomerAddress.objects.filter(customer=sc).delete()

        return placeholder_email

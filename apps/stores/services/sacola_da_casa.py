"""Sacola da casa: marcas da mesma sede vendendo numa sacola só (dono, 03/12).

Agrião, Pastita e Ivoneth Congelados dividem cozinha e motoboy. O cliente monta
uma sacola com produtos das três e paga UMA vez; cada marca recebe o SEU pedido
(painel, comanda e relatório continuam por marca) e o frete entra uma vez só.
O dinheiro cai na conta da loja que recebe (`casa_recebe`, hoje o Agrião).

Configuração no metadata de cada loja da casa:
- `grupo_de_marcas`: mesma chave do "Conheça nossas outras marcas";
- `sacola_da_casa: true`: liga a loja na sacola (a Cê é do grupo, mas recebe em
  conta própria — fica sem a chave e, portanto, fora);
- `casa_recebe`: slug da loja cuja conta do Mercado Pago recebe o pagamento.

A trava é a mesma de `outras_marcas`: mesmo DONO. A chave do grupo sozinha não
pode puxar loja de outra pessoa para dentro da cobrança.

Cada pedido nasce pelo `CheckoutService.create_order` de sempre — nenhuma regra
de preço, estoque ou endereço é copiada aqui.
"""
import uuid
from decimal import Decimal

from django.db import transaction

from apps.stores.models import Store, StoreOrder

PREFIXO = 'casa:'


class SacolaInvalida(ValueError):
    """Pedido da casa recusado — a mensagem vai para o cliente."""


def e_da_casa(external_reference) -> bool:
    return str(external_reference or '').startswith(PREFIXO)


def _dinheiro(valor) -> Decimal:
    return Decimal(str(valor or 0)).quantize(Decimal('0.01'))


class SacolaDaCasa:

    @staticmethod
    def lojas(loja) -> list:
        """As lojas da casa desta loja (ela inclusa), ou [] se ela não está numa."""
        meta = loja.metadata or {}
        grupo = meta.get('grupo_de_marcas')
        if not grupo or not meta.get('sacola_da_casa') or not loja.owner_id:
            return []
        return list(
            Store.objects
            .filter(owner_id=loja.owner_id, status='active',
                    metadata__grupo_de_marcas=grupo, metadata__sacola_da_casa=True)
            .order_by('name')
        )

    @staticmethod
    def loja_que_recebe(lojas):
        slug = str((lojas[0].metadata or {}).get('casa_recebe') or '') if lojas else ''
        return next((s for s in lojas if s.slug == slug), None)

    @staticmethod
    def _sacolas(lojas, partes):
        """[(loja, carrinho)] das partes; recusa loja de fora e sacola vazia."""
        from apps.stores.services.cart_service import cart_service

        por_slug = {s.slug: s for s in lojas}
        escolhidas = []
        for parte in partes or []:
            loja = por_slug.get(str((parte or {}).get('loja') or ''))
            if loja is None:
                raise SacolaInvalida('Um dos produtos é de uma loja que não está nesta sacola.')
            chave = str(parte.get('sacola') or '').strip()
            cart = cart_service.get_or_create_cart(loja, None, chave) if chave else None
            if cart is None or (not cart.items.exists() and not cart.combo_items.exists()):
                raise SacolaInvalida(f'A sacola de {loja.name} está vazia.')
            escolhidas.append((loja, cart))
        if len({s.slug for s, _ in escolhidas}) != len(escolhidas) or not escolhidas:
            raise SacolaInvalida('Sacola inválida.')
        return escolhidas

    @staticmethod
    def _frete(recebe, delivery_data):
        """Frete da sede, uma vez só. Retirada = None (o checkout zera sozinho)."""
        from apps.stores.services.checkout_service import CheckoutService

        if (delivery_data or {}).get('method') != 'delivery':
            return None
        info = CheckoutService.calculate_delivery_fee_for_payload(recebe, dict(delivery_data))
        fee = (info or {}).get('fee')
        if fee is None:
            raise SacolaInvalida((info or {}).get('message') or 'Não entregamos neste endereço.')
        return _dinheiro(fee)

    @staticmethod
    def fechar(loja, partes, customer_data, delivery_data, notes='', telefone_verificado=False) -> dict:
        """Cria um pedido por marca + uma cobrança PIX na loja que recebe."""
        from apps.stores.services.checkout_service import CheckoutService

        lojas = SacolaDaCasa.lojas(loja)
        recebe = SacolaDaCasa.loja_que_recebe(lojas)
        if recebe is None:
            raise SacolaInvalida('Esta loja não vende pela sacola da casa.')
        sacolas = SacolaDaCasa._sacolas(lojas, partes)
        frete = SacolaDaCasa._frete(recebe, delivery_data)  # HTTP fora da transação

        casa_id = uuid.uuid4().hex[:16]
        with transaction.atomic():
            pedidos = []
            for i, (s, cart) in enumerate(sacolas):
                pedido = CheckoutService.create_order(
                    cart=cart, customer_data=customer_data, delivery_data=delivery_data,
                    notes=notes, telefone_verificado=telefone_verificado,
                    trusted_delivery_fee=None if frete is None else (frete if i == 0 else Decimal('0')),
                    payment_method='pix',
                )
                pedidos.append(pedido)
            numeros = [p.order_number for p in pedidos]
            for p in pedidos:
                p.metadata = {**(p.metadata or {}), 'casa': {
                    'id': casa_id, 'pedidos': numeros, 'recebe': recebe.slug,
                }}
                p.save(update_fields=['metadata', 'updated_at'])

        total = _dinheiro(sum((p.total for p in pedidos), Decimal('0')))
        payload = {'external_reference': f'{PREFIXO}{casa_id}',
                   'payer_name': (customer_data or {}).get('name') or 'Cliente'}
        if (customer_data or {}).get('email'):
            payload['payer_email'] = customer_data['email']
        cobranca = CheckoutService.create_payment(
            order=None, payment_method='pix', payment_data=payload, amount=total, store=recebe,
            description=' + '.join(f'{p.store.name} #{p.order_number}' for p in pedidos),
        )
        return {
            **(cobranca or {}),
            'casa_id': casa_id,
            'total': total,
            'pedidos': [
                {'loja': p.store.slug, 'nome': p.store.name, 'numero': p.order_number,
                 'total': _dinheiro(p.total), 'access_token': p.access_token}
                for p in pedidos
            ],
        }

    @staticmethod
    def aplicar_pagamento(store_payment):
        """PIX da casa pago → todos os pedidos da casa pagos (uma vez só: a
        cobrança já COMPLETED nem chega aqui)."""
        from apps.stores.services.checkout_service import CheckoutService

        casa_id = str(store_payment.external_reference)[len(PREFIXO):]
        pedidos = list(
            StoreOrder.objects.select_for_update()
            .filter(metadata__casa__id=casa_id, store__owner_id=store_payment.store.owner_id)
        )
        for p in pedidos:
            CheckoutService._apply_order_webhook_status(p, 'approved')
        return pedidos[0] if pedidos else None

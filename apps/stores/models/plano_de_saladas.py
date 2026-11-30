"""Plano de saladas: N saladas da faixa e dos sabores escolhidos, pagas adiantado.

Chaveado por TELEFONE pelo mesmo motivo da carteira: o checkout é guest-first.

Nasce PENDENTE na compra (guarda faixa e sabores que o cliente escolheu — a
cobrança do Mercado Pago não tem onde guardar isso) e só vira crédito quando o
Pix é pago. Crédito na intenção de compra seria salada grátis para quem abriu
a tela e não pagou.
"""
import uuid

from django.db import models


class StoreSaladPlan(models.Model):
    class Status(models.TextChoices):
        PENDENTE = 'pendente', 'Aguardando pagamento'
        ATIVO = 'ativo', 'Ativo'
        CANCELADO = 'cancelado', 'Cancelado'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey('stores.Store', on_delete=models.CASCADE, related_name='salad_plans')
    phone = models.CharField(max_length=20, db_index=True)
    tamanho = models.CharField(max_length=30)
    tamanho_nome = models.CharField(max_length=60, blank=True, default='')
    faixa = models.CharField(max_length=30)
    faixa_nome = models.CharField(max_length=60, blank=True, default='')
    # Ids (texto) dos produtos que este plano paga.
    sabores = models.JSONField(default=list)
    # Subconjunto de `sabores` com cota própria (Salmão/Camarão no ALL).
    premium = models.JSONField(default=list, blank=True)
    preco_unitario = models.DecimalField(max_digits=10, decimal_places=2)
    valor = models.DecimalField(max_digits=10, decimal_places=2)
    saladas = models.PositiveIntegerField()
    entregas = models.PositiveIntegerField(default=0)
    dias = models.PositiveIntegerField(default=30)
    restantes = models.PositiveIntegerField(default=0)
    premium_restantes = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDENTE)
    source_ref = models.CharField(max_length=100, db_index=True)
    payer_name = models.CharField(max_length=120, blank=True, default='')
    # 30/11: 'pix' (ativa no webhook) ou 'maquininha' (a loja leva a máquina e
    # confirma no painel). `bandeira`: 'cartao' ou o nome do vale (Alelo, LeCard…).
    forma_pagamento = models.CharField(max_length=20, blank=True, default='pix')
    bandeira = models.CharField(max_length=40, blank=True, default='')
    paid_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    # Ações do lojista no painel (estender, creditar, cancelar): quem, quando,
    # quanto e por quê. Ajuste sem rastro é como crédito some sem ninguém saber.
    ajustes = models.JSONField(default=list, blank=True)
    # 30/11: de onde veio a compra (UTM do anúncio que o site guardou na visita).
    utm = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'store_salad_plans'
        ordering = ['expires_at', 'created_at']
        indexes = [models.Index(fields=['store', 'phone', 'status'])]
        constraints = [
            # Uma cobrança, um plano: o Mercado Pago reentrega webhook.
            models.UniqueConstraint(fields=['store', 'source_ref'], name='plano_unico_por_cobranca'),
        ]

    def __str__(self):
        return f'{self.tamanho_nome or self.tamanho} {self.faixa_nome or self.faixa} · {self.phone}'


class StoreSaladPlanUse(models.Model):
    """Saladas do plano gastas por um pedido. Único por (plano, pedido): retry
    do checkout não gasta duas vezes."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    plano = models.ForeignKey(StoreSaladPlan, on_delete=models.CASCADE, related_name='usos')
    order = models.ForeignKey('stores.StoreOrder', on_delete=models.CASCADE, related_name='salad_plan_uses')
    quantidade = models.PositiveIntegerField()
    premium = models.PositiveIntegerField(default=0)
    valor = models.DecimalField(max_digits=10, decimal_places=2)
    devolvido = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'store_salad_plan_uses'
        constraints = [
            models.UniqueConstraint(fields=['plano', 'order'], name='plano_uso_unico_por_pedido'),
        ]

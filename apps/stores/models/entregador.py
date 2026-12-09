"""Entregador da loja — para atribuir no pedido e ranquear (do Prefiro)."""
from django.db import models

from apps.core.models import BaseModel


class Entregador(BaseModel):
    """`is_active` (BaseModel) = ainda trabalha na loja. Desligar não apaga:
    o histórico de entregas continua com o nome dele."""

    store = models.ForeignKey('stores.Store', on_delete=models.CASCADE, related_name='entregadores')
    nome = models.CharField(max_length=120)
    telefone = models.CharField(max_length=20, blank=True)
    # App do entregador (módulo de entregas, 09/12): turno, código de 6 dígitos
    # para entrar e o hash do token. Revogar = apagar o hash.
    no_turno = models.BooleanField(default=False)
    token_app_hash = models.CharField(max_length=64, blank=True, db_index=True)
    codigo_app = models.CharField(max_length=6, blank=True, db_index=True)
    codigo_app_expira = models.DateTimeField(null=True, blank=True)
    app_ultimo_acesso = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'store_entregadores'
        ordering = ['nome']

    def __str__(self):
        return self.nome

"""Roleta de descontos (11/12): giros e aparições.

A configuração e os prêmios ficam em `store.metadata['roleta']`
(`apps/stores/services/roleta_config.py`); aqui ficam só os fatos: quem girou,
o que saiu e quantas vezes a roleta apareceu — base do limite por período e
dos Resultados do painel.
"""
import uuid

from django.db import models
from django.db.models import F
from django.utils import timezone


class RoletaGiro(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey('stores.Store', on_delete=models.CASCADE, related_name='roleta_giros')
    # Só dígitos, com 55 (normalize_phone_number).
    telefone = models.CharField(max_length=20)
    # Id do aparelho que o cardápio guarda por loja — o limite é por número OU aparelho.
    dispositivo = models.CharField(max_length=64, blank=True, default='')
    # Cópia do prêmio no momento do giro: o dono pode editar a roleta depois.
    premio = models.JSONField(default=dict)
    cupom = models.ForeignKey('stores.StoreCoupon', on_delete=models.SET_NULL, null=True, blank=True,
                              related_name='roleta_giros')
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'store_roleta_giros'
        ordering = ['-criado_em']
        indexes = [
            models.Index(fields=['store', 'telefone', '-criado_em']),
            models.Index(fields=['store', 'dispositivo', '-criado_em']),
        ]

    def __str__(self):
        return f'{self.store_id} · {self.telefone} · {self.premio.get("texto_fatia", "")}'


class RoletaVista(models.Model):
    """Quantas vezes a roleta abriu no cardápio, por loja e dia."""

    store = models.ForeignKey('stores.Store', on_delete=models.CASCADE, related_name='roleta_vistas')
    dia = models.DateField()
    total = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = 'store_roleta_vistas'
        unique_together = ['store', 'dia']

    @classmethod
    def contar(cls, store) -> None:
        vista, _ = cls.objects.get_or_create(store=store, dia=timezone.localdate())
        cls.objects.filter(pk=vista.pk).update(total=F('total') + 1)

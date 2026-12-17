"""Lojas juntas (17/12): marcas do delivery e metas do mês.

`MarcaDaLoja` é uma marca que só existe no iFood/99 e cozinha dentro de uma
loja (Santa Parmê, Escondidão… dentro da Agrião: mesmo CNPJ, mesma cozinha).
Ela NÃO vira `Store`. O pedido diz de que marca veio pelo CÓDIGO do app
(`metadata.ifood.merchant_id`, `metadata.99food.app_shop_id`), nunca pelo nome,
que muda de um app para o outro ("Santa Parmê" × "Santa Parmê - Palmas").

`MetaDoMes` guarda as metas do dono para um mês: do grupo (loja e marca
nulas), de uma loja ou de uma marca. Os números feitos não moram aqui — saem
da régua única (`apps/stores/metrics`) na hora de mostrar.
"""
from django.conf import settings
from django.db import models

from apps.core.utils import build_absolute_media_url


class MarcaDaLoja(models.Model):
    store = models.ForeignKey('stores.Store', on_delete=models.CASCADE, related_name='marcas_do_delivery')
    nome = models.CharField(max_length=80)
    logo = models.ImageField(upload_to='stores/marcas/', null=True, blank=True)
    cor = models.CharField(max_length=7, default='#7D6225')
    # Códigos da marca nos apps: merchant_id do iFood e app_shop_id do 99.
    codigos = models.JSONField(default=list, blank=True)
    ordem = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'stores_marcas_da_loja'
        ordering = ('ordem', 'nome')
        verbose_name = 'Marca do delivery'
        verbose_name_plural = 'Marcas do delivery'

    def __str__(self):
        return f'{self.nome} ({self.store.name})'

    @property
    def chave(self) -> str:
        return f'marca:{self.pk}'

    def logo_url(self) -> str:
        return build_absolute_media_url(self.logo.url) if self.logo else ''


class MetaDoMes(models.Model):
    dono = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='metas_do_mes')
    store = models.ForeignKey('stores.Store', on_delete=models.CASCADE, null=True, blank=True,
                              related_name='metas_do_mes')
    marca = models.ForeignKey(MarcaDaLoja, on_delete=models.CASCADE, null=True, blank=True,
                              related_name='metas_do_mes')
    mes = models.DateField(help_text='Sempre o dia 1 do mês.')
    faturamento = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    pedidos = models.PositiveIntegerField(null=True, blank=True)
    ticket_medio = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    objetivo = models.CharField(max_length=140, blank=True, default='')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'stores_metas_do_mes'
        constraints = [
            # Loja e marca nulas = meta do grupo: sem nulls_distinct=False o
            # Postgres aceitaria duas metas do grupo no mesmo mês.
            models.UniqueConstraint(
                fields=['dono', 'store', 'marca', 'mes'],
                name='meta_unica_por_escopo',
                nulls_distinct=False,
            ),
        ]
        verbose_name = 'Meta do mês'
        verbose_name_plural = 'Metas do mês'

    def __str__(self):
        escopo = self.marca or self.store or 'grupo'
        return f'Meta {self.mes:%m/%Y} — {escopo}'

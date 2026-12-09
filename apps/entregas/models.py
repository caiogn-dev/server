"""Rotas da casa: o lojista envia, o entregador segue (spec 2026-12-09)."""
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.core.models import BaseModel
from apps.entregas.regras import SEM_SINAL_S


class Rota(BaseModel):
    class Status(models.TextChoices):
        ENVIADA = 'enviada', 'Enviada'
        EM_ANDAMENTO = 'em_andamento', 'Em andamento'
        CONCLUIDA = 'concluida', 'Concluída'
        CANCELADA = 'cancelada', 'Cancelada'

    ATIVAS = ('enviada', 'em_andamento')

    loja = models.ForeignKey('stores.Store', on_delete=models.CASCADE, related_name='rotas')
    entregador = models.ForeignKey('stores.Entregador', on_delete=models.PROTECT, related_name='rotas')
    dia = models.DateField()
    numero = models.PositiveSmallIntegerField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ENVIADA, db_index=True)
    criada_por = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='+')
    enviada_em = models.DateTimeField(default=timezone.now)
    iniciada_em = models.DateTimeField(null=True, blank=True)
    concluida_em = models.DateTimeField(null=True, blank=True)
    polyline = models.TextField(blank=True)
    distancia_m = models.PositiveIntegerField(default=0)
    duracao_s = models.PositiveIntegerField(default=0)
    aproximado = models.BooleanField(default=False)
    aviso_erro = models.CharField(max_length=255, blank=True)
    pos_lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    pos_lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    pos_precisao_m = models.PositiveIntegerField(null=True, blank=True)
    pos_em = models.DateTimeField(null=True, blank=True)
    pos_recebida_em = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'entregas_rotas'
        ordering = ['dia', 'numero']
        constraints = [models.UniqueConstraint(fields=['loja', 'dia', 'numero'], name='rota_numero_unico_no_dia')]

    def __str__(self):
        return f'Rota {self.numero} de {self.dia}'

    def sem_sinal(self, agora=None) -> bool:
        if self.status != self.Status.EM_ANDAMENTO:
            return False
        referencia = self.pos_em or self.iniciada_em
        if referencia is None:
            return True
        return (agora or timezone.now()) - referencia > timedelta(seconds=SEM_SINAL_S)


class Parada(BaseModel):
    class Status(models.TextChoices):
        PENDENTE = 'pendente', 'Pendente'
        ENTREGUE = 'entregue', 'Entregue'
        NAO_ENTREGUE = 'nao_entregue', 'Não entregue'

    rota = models.ForeignKey(Rota, on_delete=models.CASCADE, related_name='paradas')
    ordem = models.PositiveSmallIntegerField()
    lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    endereco = models.CharField(max_length=300, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDENTE, db_index=True)
    motivo = models.CharField(max_length=200, blank=True)
    resolvida_em = models.DateTimeField(null=True, blank=True)
    eta = models.DateTimeField(null=True, blank=True)
    km = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    estimativa = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    pedidos = models.ManyToManyField('stores.StoreOrder', related_name='paradas_de_entrega')

    class Meta:
        db_table = 'entregas_paradas'
        ordering = ['rota', 'ordem']

    def __str__(self):
        return f'Parada {self.ordem} da {self.rota}'

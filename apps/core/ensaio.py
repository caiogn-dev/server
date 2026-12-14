"""Modo ensaio: o painel conversa com o robô de verdade sem mandar, cobrar nem gravar.

Por que existe: a tela de teste antiga (apagada do painel em 26/10) chamava o
mesmo caminho do WhatsApp e, no fluxo do Pix, criava pedido e cobrança reais e
mandava mensagem para o número digitado. No ensaio tudo roda numa transação
desfeita no fim, e o que sairia da máquina é segurado:

- WhatsApp (graph.facebook.com): a mensagem é guardada e volta para a tela;
- modelo de linguagem e Google Maps: passam, porque o robô precisa deles para responder;
- qualquer outro endereço (Mercado Pago, iFood, e-mail...): recusado;
- tarefa do Celery e aviso por websocket: não saem.

Vale só para o contexto que abriu o ensaio (contextvar): as outras requisições
do mesmo processo, como o atendimento real, seguem normais.
"""
import contextvars
import json
from contextlib import contextmanager
from urllib.parse import urlsplit

_registro = contextvars.ContextVar('ensaio_do_bot', default=None)

# Só leitura: modelo de linguagem e mapa.
HOSTS_LIVRES = (
    'nvidia.com', 'mistral.ai', 'openai.com', 'anthropic.com', 'moonshot.cn', 'moonshot.ai',
    'googleapis.com', 'groq.com', 'deepseek.com', 'ollama',
)
HOST_WHATSAPP = 'graph.facebook.com'


class EnsaioBloqueado(ConnectionError):
    """Chamada que sairia da máquina durante o ensaio."""


class _ResultadoFalso:
    id = 'ensaio'
    task_id = 'ensaio'

    def get(self, *args, **kwargs):
        return None

    def ready(self):
        return True


def ativo():
    return _registro.get() is not None


def _host(url):
    return (urlsplit(str(url)).hostname or '').lower()


def _livre(host):
    return any(host == h or host.endswith('.' + h) for h in HOSTS_LIVRES)


def _barrar(registro, metodo, host):
    registro['bloqueados'].append(f'{metodo.upper()} {host}')
    raise EnsaioBloqueado(f'ensaio: {host} não é chamado')


def _instalar_requests():
    import requests

    original = requests.Session.request
    if getattr(original, '_ensaio', False):
        return

    def request(self, method, url, *args, **kwargs):
        registro = _registro.get()
        if registro is None:
            return original(self, method, url, *args, **kwargs)
        host = _host(url)
        if _livre(host):
            return original(self, method, url, *args, **kwargs)
        if host == HOST_WHATSAPP and method.upper() == 'POST':
            registro['enviados'].append(kwargs.get('json') or {})
            falsa = requests.Response()
            falsa.status_code = 200
            falsa._content = json.dumps({'messages': [{'id': 'wamid.ENSAIO'}]}).encode()
            falsa.headers['Content-Type'] = 'application/json'
            falsa.url = str(url)
            return falsa
        return _barrar(registro, method, host)

    request._ensaio = True
    requests.Session.request = request


def _instalar_httpx():
    try:
        import httpx
    except ImportError:
        return
    if getattr(httpx.Client.send, '_ensaio', False):
        return
    original, original_async = httpx.Client.send, httpx.AsyncClient.send

    def send(self, request, *args, **kwargs):
        registro = _registro.get()
        if registro is not None and not _livre(request.url.host or ''):
            _barrar(registro, request.method, request.url.host)
        return original(self, request, *args, **kwargs)

    async def send_async(self, request, *args, **kwargs):
        registro = _registro.get()
        if registro is not None and not _livre(request.url.host or ''):
            _barrar(registro, request.method, request.url.host)
        return await original_async(self, request, *args, **kwargs)

    send._ensaio = send_async._ensaio = True
    httpx.Client.send, httpx.AsyncClient.send = send, send_async


def _instalar_celery():
    from celery import Celery
    from celery.app.task import Task

    if getattr(Task.apply_async, '_ensaio', False):
        return
    original, original_send_task = Task.apply_async, Celery.send_task

    def apply_async(self, *args, **kwargs):
        registro = _registro.get()
        if registro is None:
            return original(self, *args, **kwargs)
        registro['tarefas'].append(self.name)
        return _ResultadoFalso()

    def send_task(self, name, *args, **kwargs):
        registro = _registro.get()
        if registro is None:
            return original_send_task(self, name, *args, **kwargs)
        registro['tarefas'].append(name)
        return _ResultadoFalso()

    apply_async._ensaio = send_task._ensaio = True
    Task.apply_async, Celery.send_task = apply_async, send_task


def _instalar_channels():
    from channels.layers import get_channel_layer

    camada = get_channel_layer()
    if camada is None or getattr(type(camada).group_send, '_ensaio', False):
        return
    classe = type(camada)
    original = classe.group_send

    async def group_send(self, group, message):
        registro = _registro.get()
        if registro is not None:
            registro['avisos'].append(group)
            return None
        return await original(self, group, message)

    group_send._ensaio = True
    classe.group_send = group_send


def instalar():
    """Idempotente. Fora de um ensaio, cada guarda só repassa a chamada."""
    _instalar_requests()
    _instalar_httpx()
    _instalar_celery()
    _instalar_channels()


@contextmanager
def ensaio():
    """Abre o ensaio: devolve o registro do que foi segurado e desfaz o banco no fim."""
    from django.db import transaction

    instalar()
    registro = {'enviados': [], 'bloqueados': [], 'tarefas': [], 'avisos': []}
    token = _registro.set(registro)
    try:
        with transaction.atomic():
            try:
                yield registro
            finally:
                transaction.set_rollback(True)
    finally:
        _registro.reset(token)

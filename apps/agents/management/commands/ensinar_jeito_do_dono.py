"""Ensina ao bot o jeito do dono atender (11/12).

    python manage.py ensinar_jeito_do_dono --loja ce-saladas --loja pastita [--dry-run] [--trocar-estilo]

- Grava `store.metadata['bot_estilo']` (só se estiver vazio, a menos que
  `--trocar-estilo`: o dono pode ter editado).
- Cria as respostas ensinadas como `AgentKnowledgeEntry(source='manual')` do
  agente da loja. Idempotente: a mesma pergunta não é criada duas vezes, e
  uma que o dono desativou continua desativada.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.agents.jeito_do_dono import ENSINADAS_POR_LOJA, ESTILO


class Command(BaseCommand):
    help = 'Grava o guia de estilo do dono e as respostas ensinadas na loja.'

    def add_arguments(self, parser):
        parser.add_argument('--loja', action='append', required=True, help='slug da loja (repetível)')
        parser.add_argument('--dry-run', action='store_true')
        parser.add_argument('--trocar-estilo', action='store_true')

    def handle(self, *args, **opts):
        from apps.agents.models import AgentKnowledgeEntry
        from apps.automation.services.context_service import AutomationContextService
        from apps.stores.models import Store

        for slug in opts['loja']:
            if slug not in ENSINADAS_POR_LOJA:
                raise CommandError(f'sem respostas ensinadas para "{slug}"')
            loja = Store.objects.filter(slug=slug).first()
            if loja is None:
                raise CommandError(f'loja "{slug}" não existe')
            agente = AutomationContextService.get_default_agent(store=loja)
            if agente is None:
                raise CommandError(f'loja "{slug}" sem agente de IA')

            with transaction.atomic():
                metadata = dict(loja.metadata or {})
                estilo = 'mantido'
                if not metadata.get('bot_estilo') or opts['trocar_estilo']:
                    metadata['bot_estilo'] = ESTILO
                    loja.metadata = metadata
                    loja.save(update_fields=['metadata'])
                    estilo = 'gravado'

                ja = set(
                    AgentKnowledgeEntry.objects.filter(agent=agente, store=loja)
                    .values_list('example_input', flat=True)
                )
                novas = [
                    AgentKnowledgeEntry(
                        agent=agente, store=loja, topic=topico, example_input=cliente,
                        example_response=resposta, notes=nota, source='manual', confidence=0.9,
                    )
                    for topico, cliente, resposta, nota in ENSINADAS_POR_LOJA[slug]
                    if cliente not in ja
                ]
                AgentKnowledgeEntry.objects.bulk_create(novas)
                if opts['dry_run']:
                    transaction.set_rollback(True)

            self.stdout.write(
                f'{slug}: estilo {estilo}, {len(novas)} ensinadas novas'
                f' ({len(ja)} já existiam){" — DRY-RUN, nada gravado" if opts["dry_run"] else ""}'
            )

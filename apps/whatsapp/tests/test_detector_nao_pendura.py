"""O classificador de intenção não pode segurar a conversa.

18/12/2026, Kellen (Cê Saladas): "Eu quero a salada de filé de frango com 2
molhos de mostarda com mel". Antes de o atendente sequer começar, o
`detect_with_llm` passou 24 s esperando o nemotron-3-ultra para devolver UMA
palavra ("customization"); no ensaio do mesmo dia, 53 s. O ChatOpenAI dele não
tinha timeout nem limite de tentativas e o modelo estava pendurado na NVIDIA.
Somado ao atendente, a resposta passou dos 90 s e a cliente recebeu o genérico.

Regra: classificar é rápido ou não é. Estourou o prazo, a mensagem segue como
UNKNOWN — que, com IA ligada, vai direto ao atendente.
"""
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from apps.whatsapp.intents.detector import IntentDetector, IntentType


@override_settings(NVIDIA_API_KEY='k', NVIDIA_MODEL_NAME='nvidia/nemotron-3-super-120b-a12b')
class DetectorComPrazoTests(SimpleTestCase):
    def _chamar(self, resposta='customization', erro=None):
        capturado = {}

        class FakeChat:
            def __init__(self, **kwargs):
                capturado.update(kwargs)

            def bind(self, **kwargs):
                capturado['bind'] = kwargs
                return self

        cadeia = MagicMock()
        if erro:
            cadeia.invoke.side_effect = erro
        else:
            cadeia.invoke.return_value = MagicMock(content=resposta)
        prompt = MagicMock()
        prompt.__or__ = lambda _self, _modelo: cadeia  # prompt | model

        catalogo = frozenset({'nvidia/nemotron-3.5-super-vl-120b-a12b', 'nvidia/nemotron-3-ultra-550b-a55b'})
        with patch('langchain_openai.ChatOpenAI', FakeChat), \
             patch('langchain_core.prompts.ChatPromptTemplate.from_messages', return_value=prompt), \
             patch('apps.agents.runtime.modelos.catalogo_vivo', return_value=catalogo):
            intent = IntentDetector(use_llm_fallback=True).detect_with_llm('quero a salada de filé')
        return intent, capturado

    def test_tem_prazo_curto_e_nao_repete(self):
        _, kw = self._chamar()
        self.assertLessEqual(kw['timeout'], 10)
        self.assertEqual(kw['max_retries'], 0)

    def test_usa_o_modelo_rapido_vivo_e_nao_o_que_pendura(self):
        _, kw = self._chamar()
        self.assertEqual(kw['model'], 'nvidia/nemotron-3.5-super-vl-120b-a12b')

    def test_raciocinio_desligado(self):
        """Uma palavra de resposta não precisa de raciocínio: ligado, ele come o tempo."""
        _, kw = self._chamar()
        self.assertIs(kw['bind']['extra_body']['chat_template_kwargs']['thinking'], False)

    def test_estouro_vira_unknown(self):
        intent, _ = self._chamar(erro=TimeoutError('NIM pendurada'))
        self.assertEqual(intent, IntentType.UNKNOWN)

    def test_classifica_normalmente(self):
        intent, _ = self._chamar(resposta='customization')
        self.assertEqual(intent, IntentType.CUSTOMIZATION)

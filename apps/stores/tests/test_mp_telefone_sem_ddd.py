"""PIX recusado inteiro por causa do telefone (Cê, CE-2612084130, 08/12).

O MP recusa o pagamento com `payer.phone.area_code - length must be >= 1`
quando o DDD vai vazio. `phone_parts` tirava um "55" do começo SEMPRE, como
se fosse o DDI: "55555111111" virava "555111111" (sem DDD) — e um cliente de
Santa Maria (DDD 55) que digitasse sem +55 caía no mesmo buraco. Telefone é
OPCIONAL para o MP: o que não dá para separar em DDD + número fica de fora,
e a venda segue.
"""
from django.test import SimpleTestCase

from apps.stores.services import mp_orders


class PhonePartsTests(SimpleTestCase):
    def test_com_ddi(self):
        self.assertEqual(mp_orders.phone_parts('+55 (63) 99988-7766'), ('63', '999887766'))
        self.assertEqual(mp_orders.phone_parts('5563999887766'), ('63', '999887766'))
        self.assertEqual(mp_orders.phone_parts('556332151234'), ('63', '32151234'))

    def test_sem_ddi(self):
        self.assertEqual(mp_orders.phone_parts('(63) 99988-7766'), ('63', '999887766'))
        self.assertEqual(mp_orders.phone_parts('6332151234'), ('63', '32151234'))

    def test_ddd_55_sem_ddi_nao_vira_ddi(self):
        self.assertEqual(mp_orders.phone_parts('55991234567'), ('55', '991234567'))
        self.assertEqual(mp_orders.phone_parts('55555111111'), ('55', '555111111'))

    def test_ddd_55_com_ddi(self):
        self.assertEqual(mp_orders.phone_parts('+55 55 99123-4567'), ('55', '991234567'))

    def test_sem_ddd_ou_lixo_fica_de_fora(self):
        for telefone in ('99988-7766', '988776', '', None, '0063999887766', '+1 415 555 0100'):
            with self.subTest(telefone=telefone):
                self.assertEqual(mp_orders.phone_parts(telefone), ('', ''))


class PayerSemTelefoneTests(SimpleTestCase):
    """Telefone inválido não pode ir com DDD vazio para o MP."""

    def test_info_adicional_sem_telefone_valido_nao_manda_phone(self):
        from types import SimpleNamespace
        pedido = SimpleNamespace(customer_name='Ana Lima', customer_phone='99988-7766')
        area, num = mp_orders.phone_parts(pedido.customer_phone)
        self.assertEqual((area, num), ('', ''))

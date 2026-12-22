from django.db import migrations, models


class Migration(migrations.Migration):
    """Adesão diluída na mensalidade (22/12/2026): contador de parcelas pagas.

    Só um AddField com padrão constante — no Postgres 11+ não reescreve a tabela.
    """

    dependencies = [
        ('stores', '0117_marcas_e_metas'),
    ]

    operations = [
        migrations.AddField(
            model_name='storesubscription',
            name='adesao_parcelas_pagas',
            field=models.PositiveSmallIntegerField(default=0),
        ),
    ]

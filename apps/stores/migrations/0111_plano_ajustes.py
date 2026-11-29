from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('stores', '0110_plano_de_saladas'),
    ]

    operations = [
        migrations.AddField(
            model_name='storesaladplan',
            name='ajustes',
            field=models.JSONField(blank=True, default=list),
        ),
    ]

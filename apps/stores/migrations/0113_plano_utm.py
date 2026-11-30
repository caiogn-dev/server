from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('stores', '0112_plano_forma_pagamento'),
    ]

    operations = [
        migrations.AddField(
            model_name='storesaladplan',
            name='utm',
            field=models.JSONField(blank=True, default=dict),
        ),
    ]

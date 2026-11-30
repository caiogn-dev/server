from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('stores', '0111_plano_ajustes'),
    ]

    operations = [
        migrations.AddField(
            model_name='storesaladplan',
            name='forma_pagamento',
            field=models.CharField(blank=True, default='pix', max_length=20),
        ),
        migrations.AddField(
            model_name='storesaladplan',
            name='bandeira',
            field=models.CharField(blank=True, default='', max_length=40),
        ),
    ]

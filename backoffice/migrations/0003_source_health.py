from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('backoffice', '0002_leadcandidate_leadsource')]
    operations = [
        migrations.AddField('leadsource', 'error_code', models.CharField(max_length=50, null=True)),
        migrations.AddField('leadsource', 'checked_at', models.DateTimeField(null=True)),
        migrations.AddField('leadsource', 'retry_at', models.DateTimeField(null=True)),
    ]

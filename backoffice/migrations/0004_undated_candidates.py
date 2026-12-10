from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('backoffice', '0003_source_health')]
    operations = [migrations.AlterField('leadcandidate', 'published_at', models.DateTimeField(null=True,blank=True))]

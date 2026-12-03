from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0123_alter_channel_kind"),
    ]

    operations = [
        migrations.AddField(
            model_name="ping",
            name="signal",
            field=models.CharField(blank=True, max_length=16, null=True),
        ),
    ]

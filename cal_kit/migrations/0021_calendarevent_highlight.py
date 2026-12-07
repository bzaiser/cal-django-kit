from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("cal_kit", "0020_alter_program_status"),
    ]

    operations = [
        migrations.AddField(
            model_name="calendarevent",
            name="is_featured",
            field=models.BooleanField(db_index=True, default=False),
        ),
        migrations.AddField(
            model_name="calendarevent",
            name="highlight_label",
            field=models.CharField(blank=True, default="", max_length=32),
        ),
    ]

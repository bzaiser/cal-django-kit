from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("cal_kit", "0018_calendarevent_cal_event_start_at_idx"),
    ]

    operations = [
        migrations.AddField(
            model_name="program",
            name="status",
            field=models.CharField(
                choices=[
                    ("draft", "Entwurf (intern)"),
                    ("preview", "Vorschau (öffentlich)"),
                    ("published", "Freigegeben"),
                ],
                db_index=True,
                default="published",
                max_length=16,
            ),
        ),
    ]

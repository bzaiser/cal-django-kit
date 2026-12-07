from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("cal_kit", "0019_program_status"),
    ]

    operations = [
        migrations.AlterField(
            model_name="program",
            name="status",
            field=models.CharField(
                choices=[
                    ("draft", "Entwurf (intern)"),
                    ("preview", "Vorschau (öffentlich)"),
                    ("published", "Freigegeben"),
                    ("archived", "Archiviert"),
                ],
                db_index=True,
                default="published",
                max_length=16,
            ),
        ),
    ]

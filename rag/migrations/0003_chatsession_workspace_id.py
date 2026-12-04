from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("rag", "0002_alter_chatsession_id"),
    ]

    operations = [
        migrations.AddField(
            model_name="chatsession",
            name="workspace_id",
            field=models.CharField(blank=True, db_index=True, default="", max_length=128),
        ),
    ]

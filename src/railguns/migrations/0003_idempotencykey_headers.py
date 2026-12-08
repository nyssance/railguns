from django.db import migrations, models


class Migration(migrations.Migration):
    """幂等键存下响应头和 cookie."""

    dependencies = (("railguns", "0002_refresh_token"),)

    operations = (
        migrations.AddField(model_name="idempotencykey", name="headers", field=models.JSONField(default=dict)),
    )

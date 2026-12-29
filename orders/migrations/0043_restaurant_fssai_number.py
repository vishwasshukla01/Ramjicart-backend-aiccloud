from django.core.validators import RegexValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("orders", "0042_website_control")]
    operations = [
        migrations.AddField(
            model_name="restaurant",
            name="fssai_number",
            field=models.CharField(blank=True, max_length=14, validators=[
                RegexValidator(r"\A[0-9]{14}\Z", "Enter exactly 14 digits.")
            ]),
        ),
    ]

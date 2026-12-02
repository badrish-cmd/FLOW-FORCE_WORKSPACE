from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [("sales_followup", "0005_merge_per_enquiry")]

    operations = [
        migrations.AddConstraint(
            model_name="salesfollowup",
            constraint=models.UniqueConstraint(
                fields=("company", "enquiry_no"), name="sf_one_row_per_enquiry"
            ),
        ),
    ]

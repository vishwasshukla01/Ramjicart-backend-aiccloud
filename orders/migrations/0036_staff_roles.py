from django.db import migrations


def setup_roles(apps, schema_editor):
    db = schema_editor.connection.alias
    groups = apps.get_model("auth", "Group").objects.using(db)
    permissions = apps.get_model("auth", "Permission").objects.using(db)
    content, _ = apps.get_model("contenttypes", "ContentType").objects.using(db).get_or_create(
        app_label="orders", model="supportticket")
    for name, codes in [
        ("Ramjicart Support", ["view_operations", "add_supportticket", "view_supportticket", "change_supportticket"]),
        ("Ramjicart Finance", ["view_sales_report"]),
    ]:
        group, created = groups.get_or_create(name=name)
        if not created:
            continue  # Never expand access for a pre-existing group.
        for code in codes:
            permission, _ = permissions.get_or_create(content_type=content, codename=code,
                defaults={"name": code.replace("_", " ").capitalize()})
            group.permissions.add(permission)


class Migration(migrations.Migration):
    dependencies = [("orders", "0035_company_desk"), ("auth", "0012_alter_user_first_name_max_length")]
    operations = [migrations.RunPython(setup_roles, migrations.RunPython.noop)]

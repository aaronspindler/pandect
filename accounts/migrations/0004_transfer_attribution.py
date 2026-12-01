import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

GUARDS = """
CREATE FUNCTION pandect_keep_historical_actor_status() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.is_historical_actor IS DISTINCT FROM OLD.is_historical_actor THEN
        RAISE EXCEPTION 'An account cannot change its historical actor status'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER accounts_keep_historical_actor_status
BEFORE UPDATE OF is_historical_actor ON accounts_user
FOR EACH ROW EXECUTE FUNCTION pandect_keep_historical_actor_status();

CREATE FUNCTION pandect_reject_historical_account_access() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    account_id uuid;
BEGIN
    IF TG_TABLE_NAME = 'cases_case' THEN
        account_id := NEW.owner_id;
    ELSE
        account_id := NEW.user_id;
    END IF;
    IF EXISTS (
        SELECT 1 FROM accounts_user
        WHERE id = account_id AND is_historical_actor
    ) THEN
        RAISE EXCEPTION 'Historical attribution cannot receive account access'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER cases_reject_historical_owner
BEFORE INSERT OR UPDATE OF owner_id ON cases_case
FOR EACH ROW EXECUTE FUNCTION pandect_reject_historical_account_access();

CREATE TRIGGER cases_reject_historical_collaborator
BEFORE INSERT OR UPDATE OF user_id ON cases_casemembership
FOR EACH ROW EXECUTE FUNCTION pandect_reject_historical_account_access();

CREATE TRIGGER accounts_reject_historical_email
BEFORE INSERT OR UPDATE OF user_id ON account_emailaddress
FOR EACH ROW EXECUTE FUNCTION pandect_reject_historical_account_access();
"""

REMOVE_GUARDS = """
DROP TRIGGER accounts_reject_historical_email ON account_emailaddress;
DROP TRIGGER cases_reject_historical_collaborator ON cases_casemembership;
DROP TRIGGER cases_reject_historical_owner ON cases_case;
DROP FUNCTION pandect_reject_historical_account_access();
DROP TRIGGER accounts_keep_historical_actor_status ON accounts_user;
DROP FUNCTION pandect_keep_historical_actor_status();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("account", "0001_initial"),
        ("accounts", "0003_authentication_cache"),
        ("cases", "0012_case_daily_reports_enabled"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="is_historical_actor",
            field=models.BooleanField(default=False, db_default=False, editable=False),
        ),
        migrations.AddConstraint(
            model_name="user",
            constraint=models.CheckConstraint(
                condition=models.Q(is_historical_actor=False)
                | models.Q(
                    is_active=False,
                    is_staff=False,
                    is_superuser=False,
                    email="",
                    password__startswith="!",
                ),
                name="accounts_historical_actor_inert",
            ),
        ),
        migrations.CreateModel(
            name="HistoricalActor",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("source_key", models.UUIDField()),
                ("label", models.CharField(max_length=150)),
                (
                    "case",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="history_actors",
                        to="cases.case",
                    ),
                ),
                (
                    "user",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="historical_attribution",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("case", "source_key"),
                        name="accounts_case_history_source_key",
                    ),
                ],
            },
        ),
        migrations.RunSQL(GUARDS, reverse_sql=REMOVE_GUARDS),
    ]

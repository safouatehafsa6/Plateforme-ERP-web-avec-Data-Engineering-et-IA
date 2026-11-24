"""Pipeline ERP (Lakehouse Delta Lake) :
extraction incrementale -> Bronze (JSONL) -> Silver (Delta, MERGE) -> Gold (Delta)
-> KPI decisionnels (dim_temps + 5 tables KPI) -> controle qualite (dont coherence croisee)
-> PostgreSQL erp_analytics -> publication.

Declenchement : tous les jours a 02h00 (UTC) ou depuis le bouton Dashboard ; un seul run actif.
Snapshot complet force : declencher avec la configuration {"force_full": true}.
Journal : a la fin de chaque run (succes ou echec), les callbacks ecrivent etl_run_log,
etl_dataset_run et etl_quality_check et regenerent le lineage (etl_lineage*).
Le pointeur latest_success.json et les watermarks ne sont ecrits qu'apres verification
du chargement dans PostgreSQL. Un echec conserve le dernier run publie.
"""
from datetime import datetime, timedelta

from airflow import DAG
from airflow.operators.bash import BashOperator

JOBS = "/opt/spark/jobs"

SPARK_JARS = ",".join(
    f"/opt/spark/jars/{jar}"
    for jar in (
        "postgresql-42.7.4.jar",
        "hadoop-aws-3.3.4.jar",
        "aws-java-sdk-s3-1.12.262.jar",
        "aws-java-sdk-core-1.12.262.jar",
        "aws-java-sdk-dynamodb-1.12.262.jar",
        "delta-spark_2.12-3.2.1.jar",
        "delta-storage-3.2.1.jar",
    )
)

RUN_ID = "{{ dag_run.conf.get('pipeline_run_id') or ts_nodash }}"
FORCE_FULL = "{{ 'true' if dag_run.conf.get('force_full') else 'false' }}"


def log_run(context):
    """Callback DAG (succes ou echec) : journal des executions + lineage.

    Ne leve jamais d'exception : une panne de journalisation ne doit pas changer l'etat du run.
    """
    try:
        import sys

        if JOBS not in sys.path:
            sys.path.insert(0, JOBS)
        import run_log

        run_log.log_dag_run(context)
    except Exception as exc:  # noqa: BLE001
        print(f"[run_log] journalisation impossible : {type(exc).__name__}: {exc}")


def spark_submit(script: str) -> str:
    return (
        "/opt/spark/bin/spark-submit "
        "--master spark://spark-master:7077 --deploy-mode client "
        f"--jars {SPARK_JARS} "
        f"--py-files {JOBS}/pipeline_common.py "
        f"{JOBS}/{script}"
    )


def job(task_id: str, command: str, timeout_minutes: int, retries: int = 1) -> BashOperator:
    return BashOperator(
        task_id=task_id,
        bash_command=command,
        env={"PIPELINE_RUN_ID": RUN_ID, "PIPELINE_FORCE_FULL": FORCE_FULL},
        append_env=True,
        execution_timeout=timedelta(minutes=timeout_minutes),
        retries=retries,
    )


with DAG(
    dag_id="erp_data_engineering_pipeline",
    start_date=datetime(2026, 10, 1),
    schedule="0 2 * * *",
    catchup=False,
    max_active_runs=1,
    dagrun_timeout=timedelta(hours=1),
    on_success_callback=log_run,
    on_failure_callback=log_run,
    default_args={"retries": 1, "retry_delay": timedelta(minutes=1)},
    tags=["ERP", "Data Engineering", "Spark", "MinIO", "Delta Lake", "PostgreSQL"],
    doc_md=__doc__,
) as dag:

    extract_raw = job(
        "extract_raw",
        f"python {JOBS}/extract_tables_to_minio.py",
        timeout_minutes=15,
    )

    transform_staging = job(
        "transform_staging",
        spark_submit("transform_to_silver.py"),
        timeout_minutes=20,
    )

    build_curated = job(
        "build_curated",
        spark_submit("build_gold.py"),
        timeout_minutes=20,
    )

    build_kpis = job(
        "build_kpis",
        spark_submit("build_kpis.py"),
        timeout_minutes=20,
    )

    quality_gate = job(
        "quality_gate",
        spark_submit("quality_checks_curated.py"),
        timeout_minutes=15,
        retries=0,
    )

    load_postgres = job(
        "load_postgres",
        spark_submit("load_curated_to_warehouse.py"),
        timeout_minutes=30,
    )

    publish_success = job(
        "publish_success",
        f"python {JOBS}/publish_pipeline_success.py",
        timeout_minutes=10,
        retries=0,
    )

    extract_raw >> transform_staging >> build_curated >> build_kpis >> quality_gate
    quality_gate >> load_postgres >> publish_success

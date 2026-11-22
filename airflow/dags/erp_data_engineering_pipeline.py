"""Pipeline ERP : extraction -> Bronze -> Silver -> Gold -> qualite -> PostgreSQL -> publication.

Le pointeur latest_success.json n'est publie qu'apres verification du chargement
dans PostgreSQL erp_analytics. Un echec conserve le dernier run publie.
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
    )
)

RUN_ID = "{{ dag_run.conf.get('pipeline_run_id') or ts_nodash }}"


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
        env={"PIPELINE_RUN_ID": RUN_ID},
        append_env=True,
        execution_timeout=timedelta(minutes=timeout_minutes),
        retries=retries,
    )


with DAG(
    dag_id="erp_data_engineering_pipeline",
    start_date=datetime(2026, 10, 1),
    schedule=None,
    catchup=False,
    max_active_runs=1,
    dagrun_timeout=timedelta(hours=1),
    default_args={"retries": 1, "retry_delay": timedelta(minutes=1)},
    tags=["ERP", "Data Engineering", "Spark", "MinIO", "PostgreSQL"],
    doc_md=__doc__,
) as dag:

    extract_raw = job(
        "extract_raw",
        f"python {JOBS}/extract_commandes_to_minio.py",
        timeout_minutes=15,
    )

    transform_staging = job(
        "transform_staging",
        spark_submit("transform_commandes.py"),
        timeout_minutes=20,
    )

    build_curated = job(
        "build_curated",
        spark_submit("build_curated_commandes.py"),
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

    extract_raw >> transform_staging >> build_curated >> quality_gate
    quality_gate >> load_postgres >> publish_success

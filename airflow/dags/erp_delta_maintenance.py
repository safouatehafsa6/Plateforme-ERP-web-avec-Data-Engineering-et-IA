"""Maintenance hebdomadaire des tables Delta (OPTIMIZE + VACUUM)."""
from datetime import datetime, timedelta

from airflow import DAG
from airflow.operators.bash import BashOperator

JOBS = "/opt/spark/jobs"
JARS = ",".join(f"/opt/spark/jars/{j}" for j in (
    "hadoop-aws-3.3.4.jar", "aws-java-sdk-s3-1.12.262.jar", "aws-java-sdk-core-1.12.262.jar",
    "aws-java-sdk-dynamodb-1.12.262.jar", "delta-spark_2.12-3.2.1.jar", "delta-storage-3.2.1.jar"))

with DAG(
    dag_id="erp_delta_maintenance",
    start_date=datetime(2026, 11, 1),
    schedule="0 3 * * 0",
    catchup=False,
    max_active_runs=1,
    default_args={"retries": 0},
    tags=["ERP", "Delta Lake", "maintenance"],
    doc_md=__doc__,
) as dag:
    BashOperator(
        task_id="optimize_vacuum",
        bash_command=(
            "/opt/spark/bin/spark-submit --master spark://spark-master:7077 --deploy-mode client "
            f"--jars {JARS} --py-files {JOBS}/pipeline_common.py {JOBS}/delta_maintenance.py"),
        execution_timeout=timedelta(minutes=45),
    )

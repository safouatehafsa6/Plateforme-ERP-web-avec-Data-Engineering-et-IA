"""Create the Medallion buckets in MinIO without deleting existing data."""
import os
from minio import Minio

endpoint = os.getenv("MINIO_ENDPOINT", "minio:9000")
access = os.environ["MINIO_ROOT_USER"]
secret = os.environ["MINIO_ROOT_PASSWORD"]
client = Minio(endpoint, access_key=access, secret_key=secret, secure=False)

for bucket in ("raw", "staging", "curated"):
    if client.bucket_exists(bucket):
        print(f"[EXISTE] {bucket}")
    else:
        client.make_bucket(bucket)
        print(f"[CREE] {bucket}")
print("Initialisation MinIO terminee. Aucun bucket existant n'a ete supprime.")

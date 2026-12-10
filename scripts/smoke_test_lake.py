"""Smoke test: can we write, read, list and delete in the local lake via the S3 API?

If this passes, the extractor will work against the lake too — it uses the exact
same boto3 calls. In AWS, only S3_ENDPOINT_URL changes (it is simply removed).
"""
import os
import sys

import boto3
from botocore.client import Config
from dotenv import load_dotenv

load_dotenv()

s3 = boto3.client(
    "s3",
    endpoint_url=os.environ["S3_ENDPOINT_URL"],
    aws_access_key_id=os.environ["LAKE_ACCESS_KEY"],
    aws_secret_access_key=os.environ["LAKE_SECRET_KEY"],
    region_name=os.environ.get("AWS_REGION", "us-east-1"),
    # Local S3 servers need "path-style" URLs (http://host/bucket/key)
    # instead of AWS's default "virtual-host" style (http://bucket.host/key).
    config=Config(s3={"addressing_style": "path"}),
)

bucket = os.environ["LAKE_BUCKET"]
key = "bronze/_smoke_test/hello.txt"
payload = b"hello TransferVerse"

try:
    s3.put_object(Bucket=bucket, Key=key, Body=payload)
    assert s3.get_object(Bucket=bucket, Key=key)["Body"].read() == payload
    listed = s3.list_objects_v2(Bucket=bucket, Prefix="bronze/").get("Contents", [])
    print("objects under bronze/:", [o["Key"] for o in listed])
    s3.delete_object(Bucket=bucket, Key=key)
except Exception as exc:  # show a friendly message, then the real error
    print(f"FAILED: {type(exc).__name__}: {exc}")
    sys.exit(1)

print("OK - lake is reachable and read/write works")

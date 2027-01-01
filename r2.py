# language: Python, file: r2.py
import os
import boto3
from botocore.config import Config

_client = None

def get_client():
    global _client
    if _client is None:
        _client = boto3.client(
            's3',
            endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
            aws_access_key_id=os.environ['R2_ACCESS_KEY_ID'],
            aws_secret_access_key=os.environ['R2_SECRET_ACCESS_KEY'],
            config=Config(signature_version='s3v4'),
            region_name='auto',
        )
    return _client

def upload_bytes(key, data, content_type='application/octet-stream'):
    get_client().put_object(
        Bucket=os.environ['R2_BUCKET'],
        Key=key,
        Body=data,
        ContentType=content_type,
    )
    base = os.environ.get('R2_PUBLIC_URL', '').rstrip('/')
    return f"{base}/{key}"

def delete_key(key):
    try:
        get_client().delete_object(Bucket=os.environ['R2_BUCKET'], Key=key)
    except Exception as e:
        print(f"[!] R2 delete failed: {e}")

# language: Python, file: b2.py
import os
import boto3
from botocore.config import Config

_client = None

def get_client():
    global _client
    if _client is None:
        _client = boto3.client(
            's3',
            endpoint_url=os.environ['B2_ENDPOINT'],
            aws_access_key_id=os.environ['B2_KEY_ID'],
            aws_secret_access_key=os.environ['B2_APP_KEY'],
            config=Config(signature_version='s3v4'),
            region_name=os.environ.get('B2_REGION', 'us-west-004'),
        )
    return _client

def upload_bytes(key, data, content_type='application/octet-stream'):
    get_client().put_object(
        Bucket=os.environ['B2_BUCKET'],
        Key=key,
        Body=data,
        ContentType=content_type,
    )
    return key

def signed_url(key, expires=3600):
    if not key:
        return None
    return get_client().generate_presigned_url(
        'get_object',
        Params={'Bucket': os.environ['B2_BUCKET'], 'Key': key},
        ExpiresIn=expires,
    )

def delete_key(key):
    if not key:
        return
    try:
        get_client().delete_object(Bucket=os.environ['B2_BUCKET'], Key=key)
    except Exception as e:
        print(f"[!] B2 delete failed: {e}")

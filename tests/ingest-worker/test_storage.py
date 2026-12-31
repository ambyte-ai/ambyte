import asyncio
import io

import boto3
from botocore.response import StreamingBody
from botocore.stub import Stubber
from ingest_worker.services.storage import BlobStorageService


def make_storage():
	storage = BlobStorageService()
	storage._client = boto3.client(
		's3', region_name='us-east-1', aws_access_key_id='test', aws_secret_access_key='test'
	)
	return storage, Stubber(storage._client)


def test_open_file_streams_whole_object_and_closes_it():
	content = b'x' * 200_000
	raw = io.BytesIO(content)
	storage, stub = make_storage()
	stub.add_response(
		'get_object',
		{'Body': StreamingBody(raw, len(content)), 'ContentLength': len(content)},
		{'Bucket': storage.bucket_name, 'Key': 'project/job.pdf'},
	)

	with stub:
		chunks, size = asyncio.run(storage.open_file('project/job.pdf'))
		assert b''.join(chunks) == content

	assert size == len(content)
	assert raw.closed


def test_open_file_returns_none_when_missing():
	storage, stub = make_storage()
	stub.add_client_error('get_object', service_error_code='NoSuchKey', http_status_code=404)

	with stub:
		assert asyncio.run(storage.open_file('project/missing.pdf')) is None

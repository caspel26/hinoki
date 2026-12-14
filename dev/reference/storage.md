# File storage

`from hinoki.storage import FileStorage, FileStorageModule, LocalFileStorage`. The [storage guide](https://hinoki.caspel.dev/dev/storage.md) explains keys, limits and downloads; the [S3 guide](https://hinoki.caspel.dev/dev/storage-s3.md) covers `hinoki.s3`.

- `hinoki.storage.FileStorage()`: Backend contract for storing opaque file keys and bounded byte values. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.storage.FileStorage)

- `hinoki.storage.FileStorageModule(storage: 'FileStorage') -> 'None'`: Starts and closes the configured file backend once per worker. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.storage.FileStorageModule)

- `hinoki.storage.LocalFileStorage(...)`: Atomic local-disk backend; files are shared only through a shared volume. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.storage.LocalFileStorage)

- `hinoki.storage.MemoryFileStorage(*, max_file_bytes: 'int' = 10485760, max_total_bytes: 'int' = 67108864) -> 'None'`: Thread-safe, bounded storage for tests and single-worker development. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.storage.MemoryFileStorage)

- `hinoki.storage.StoredFile(key: 'str', size: 'int', content_type: 'str', sha256: 'str', filename: 'str' = '') -> None`: Metadata returned after writing a blob; ``filename`` is never a path. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.storage.StoredFile)

- `hinoki.storage.StorageError(...)`: Base for failures raised by a storage backend. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.storage.StorageError)

- `hinoki.storage.FileTooLarge(...)`: Base for failures raised by a storage backend. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.storage.FileTooLarge)

- `hinoki.storage.StorageQuotaExceeded(...)`: Base for failures raised by a storage backend. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.storage.StorageQuotaExceeded)

- `hinoki.storage.InvalidStorageKey(...)`: Base for failures raised by a storage backend. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.storage.InvalidStorageKey)

- `hinoki.storage.StoredFileNotFound(...)`: Base for failures raised by a storage backend. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.storage.StoredFileNotFound)

- `hinoki.storage.StorageAccessDenied(...)`: Base for failures raised by a storage backend. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.storage.StorageAccessDenied)

- `hinoki.storage.StorageUnavailable(...)`: Base for failures raised by a storage backend. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.storage.StorageUnavailable)

- `hinoki.s3.S3FileStorage(...)`: ``FileStorage`` over an S3-compatible bucket with SigV4, multipart and admin. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.S3FileStorage)

- `hinoki.s3.S3Settings(...)`: Where and how to reach an S3-compatible bucket. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.S3Settings)

- `hinoki.s3.PresignedURL(url: 'str', method: "Literal['GET', 'PUT', 'HEAD', 'DELETE']", key: 'str', expires_at: 'datetime', headers: 'Mapping[str, str]' = <factory>) -> None`: A time-limited URL for one object; hidden from ``repr``. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.PresignedURL)

- `hinoki.s3.PresignedPost(url: 'str', key: 'str', fields: 'Mapping[str, str]', expires_at: 'datetime') -> None`: A time-limited presigned POST form target and signed policy fields. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.PresignedPost)

- `hinoki.s3.ObjectMetadata(...)`: Metadata returned by ``ahead_object`` / ``head_object``. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.ObjectMetadata)

- `hinoki.s3.ObjectSummary(key: 'str', size: 'int', etag: 'str', last_modified: 'datetime | None' = None, storage_class: 'str | None' = None) -> None`: One object entry from ``alist_objects`` / ``list_objects``. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.ObjectSummary)

- `hinoki.s3.ListObjectsPage(contents: 'tuple[ObjectSummary, ...]', common_prefixes: 'tuple[str, ...]', is_truncated: 'bool', next_continuation_token: 'str | None' = None) -> None`: One page of ``ListObjectsV2`` results. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.ListObjectsPage)

- `hinoki.s3.ObjectVersion(key: 'str', version_id: 'str', is_latest: 'bool', size: 'int', etag: 'str', last_modified: 'datetime | None' = None, is_delete_marker: 'bool' = False) -> None`: One object version or delete marker from ``alist_object_versions``. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.ObjectVersion)

- `hinoki.s3.ListVersionsPage(...)`: One page of ``ListObjectVersions`` results. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.ListVersionsPage)

- `hinoki.s3.MultipartUpload(key: 'str', upload_id: 'str') -> None`: Handle for an in-progress multipart upload. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.MultipartUpload)

- `hinoki.s3.CompletedPart(part_number: 'int', etag: 'str', checksum_sha256: 'str | None' = None) -> None`: Uploaded part identifier needed to complete a multipart upload. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.CompletedPart)

- `hinoki.s3.PartInfo(part_number: 'int', etag: 'str', size: 'int', last_modified: 'datetime | None' = None) -> None`: Part summary returned by ``alist_parts`` / ``list_parts``. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.PartInfo)

- `hinoki.s3.ListPartsPage(key: 'str', upload_id: 'str', parts: 'tuple[PartInfo, ...]', is_truncated: 'bool', next_part_number_marker: 'int | None' = None) -> None`: One page of ``ListParts`` results. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.ListPartsPage)

- `hinoki.s3.CompletedMultipartUpload(key: 'str', etag: 'str', version_id: 'str | None' = None, checksum_sha256: 'str | None' = None) -> None`: Result returned by ``acomplete_multipart_upload``. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.CompletedMultipartUpload)

- `hinoki.s3.CopyResult(etag: 'str', last_modified: 'datetime | None' = None, version_id: 'str | None' = None) -> None`: Result returned by ``acopy_object`` / ``copy_object``. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.CopyResult)

- `hinoki.s3.DeletedObject(key: 'str', version_id: 'str | None' = None, delete_marker: 'bool' = False) -> None`: One successfully deleted entry in ``DeleteResult``. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.DeletedObject)

- `hinoki.s3.DeleteError(key: 'str', code: 'str', version_id: 'str | None' = None) -> None`: One failed entry in ``DeleteResult`` (no secrets or messages). [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.DeleteError)

- `hinoki.s3.DeleteResult(deleted: 'tuple[DeletedObject, ...]', errors: 'tuple[DeleteError, ...]') -> None`: Aggregated outcome of ``adelete_objects`` / ``delete_objects``. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.DeleteResult)

- `hinoki.s3.BucketInfo(name: 'str', creation_date: 'datetime | None' = None) -> None`: One bucket returned by ``alist_buckets`` / ``list_buckets``. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.BucketInfo)

- `hinoki.s3.Credentials(access_key_id: 'Secret', secret_access_key: 'Secret', session_token: 'Secret | None' = None, expires_at: 'datetime | None' = None) -> None`: AWS credentials with redacted secrets and optional expiration. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.Credentials)

- `hinoki.s3.CredentialProvider()`: Base class for lazy, refreshable credential providers. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.CredentialProvider)

- `hinoki.s3.StaticCredentialProvider(access_key_id: 'Secret', secret_access_key: 'Secret', session_token: 'Secret | None' = None) -> 'None'`: Fixed credentials wrapped in ``Secret``. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.StaticCredentialProvider)

- `hinoki.s3.EnvCredentialProvider(env: 'Mapping[str, str] | None' = None) -> 'None'`: Reads ``AWS_ACCESS_KEY_ID``, ``AWS_SECRET_ACCESS_KEY``, ``AWS_SESSION_TOKEN``. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.EnvCredentialProvider)

- `hinoki.s3.ProfileCredentialProvider(...)`: Reads AWS shared credentials/config profile files lazily. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.ProfileCredentialProvider)

- `hinoki.s3.ContainerCredentialProvider(*, env: 'Mapping[str, str] | None' = None, allow_insecure: 'bool' = False, clock: 'type[datetime]' = datetime) -> 'None'`: ECS task role credentials via relative or full container URI. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.ContainerCredentialProvider)

- `hinoki.s3.IMDSv2CredentialProvider(*, endpoint: 'str' = 'http://169.254.169.254', env: 'Mapping[str, str] | None' = None, clock: 'type[datetime]' = datetime) -> 'None'`: EC2 Instance Metadata Service v2 (session token + IAM role credentials). [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.IMDSv2CredentialProvider)

- `hinoki.s3.WebIdentityCredentialProvider(...)`: Exchanges an OIDC web identity token file via STS. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.WebIdentityCredentialProvider)

- `hinoki.s3.AssumeRoleCredentialProvider(...)`: Assumes an IAM role via STS ``AssumeRole`` using a source provider. [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.AssumeRoleCredentialProvider)

- `hinoki.s3.DefaultCredentialChain(**options: 'Unpack[ChainOptions]') -> 'None'`: Ordered AWS credential chain (static, env, OIDC, profile, ECS, IMDSv2). [reference](https://hinoki.caspel.dev/dev/reference/storage/#hinoki.s3.DefaultCredentialChain)

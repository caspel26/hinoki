# Auth and crypto

`JWTAuth` delegates signature and registered-claim verification to the Rust core. Its current key and policy values are captured for each token verification, while the application-defined `resolve_claims` hook remains Python and runs for every verified token.

- `hinoki.auth.Caller(id: 'str', user: 'T', permissions: 'Iterable[str]' = (), claims: 'Mapping[str, Any]' = mappingproxy({})) -> 'None'`: Who is making the request, as decided by authentication. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.auth.Caller)

- `hinoki.auth.Access(...)`: Which provider authenticates an action and which permissions it requires. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.auth.Access)

- `hinoki.auth.Public(reason: 'str') -> None`: An action that is public on purpose: ``access=Public("why")``. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.auth.Public)

- `hinoki.auth.Permission(new_class_name, /, names, *, module=None, qualname=None, type=None, start=1, boundary=None)`: Base for an application's typed permission names. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.auth.Permission)

- `hinoki.auth.Credentials(headers: 'Mapping[str, str]', query: 'dict[str, list[str]]', session: 'object | None' = None) -> None`: The parts of a request a provider may inspect. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.auth.Credentials)

- `hinoki.auth.BaseAuth()`: Base class of providers. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.auth.BaseAuth)

- `hinoki.auth.HeaderAuth()`: Credential carried in a named header; subclasses implement ``resolve``. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.auth.HeaderAuth)

- `hinoki.auth.BearerAuth()`: ``Authorization: Bearer <token>``; subclasses implement ``resolve_token``. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.auth.BearerAuth)

- `hinoki.auth.APIKeyAuth()`: API key in ``x-api-key`` (override ``header`` to change it). [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.auth.APIKeyAuth)

- `hinoki.crypto.JWTKey(kid: 'str | None', algorithm: 'str', key: 'bytes | str | Secret', public: 'bool' = False) -> None`: One verification (and optionally signing) key. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.JWTKey)

- `hinoki.crypto.JWTAuth() -> 'None'`: Bearer-token provider for JWTs. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.JWTAuth)

- `hinoki.crypto.ClaimsJWTAuth() -> 'None'`: A JWT provider whose caller comes from the signed claims alone. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.ClaimsJWTAuth)

- `hinoki.crypto.KeySet(keys: 'Sequence[JWTKey]', issuer: 'str | None' = None, audience: 'str | None' = None) -> 'None'`: Immutable verification keys, with the ``issuer`` and ``audience`` their tokens must carry. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.KeySet)

- `hinoki.crypto.JWKSSource(...)`: The keys of one JWKS URL, fetched with ``client`` and cached. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.JWKSSource)

- `hinoki.crypto.JWKSCache(*, client: 'HTTPClient', algorithms: 'Collection[str]', max_sources: 'int' = 128, fetches_per_minute: 'int' = 60, **options: 'Unpack[JWKSOptions]') -> 'None'`: ``JWKSSource`` objects for many issuers, such as the tenants of a database table. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.JWKSCache)

- `hinoki.crypto.UnverifiedToken(algorithm: 'str', kid: 'str | None', claims: 'Mapping[str, object]') -> None`: Header and claims of a token whose signature has NOT been checked. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.UnverifiedToken)

- `hinoki.crypto.KeysUnavailable(...)`: No usable verification keys: the JWKS endpoint cannot be read (HTTP 503). [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.KeysUnavailable)

- `hinoki.crypto.PasswordHasher(*, memory_kib: 'int' = 19456, time_cost: 'int' = 2, lanes: 'int' = 1, workers: 'int' = 2, max_pending: 'int' = 64, allow_weak: 'bool' = False) -> 'None'`: Argon2id hashes in PHC format, computed off the event loop. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.PasswordHasher)

- `hinoki.crypto.random_token(size: 'int' = 32) -> 'str'`: ``size`` random bytes (1 to 1024) as URL-safe text, from the OS CSPRNG. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.random_token)

- `hinoki.crypto.KeyRing(keys: 'Sequence[tuple[str, bytes]]') -> 'None'`: Keys that seal and open values: the first seals, all of them open. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.KeyRing)

- `hinoki.crypto.KeyRingError`: A sealed value cannot be opened: unknown format, key id not in the ring, or the key, the context or the data changed. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.KeyRingError)

- `hinoki.images.ImageProcessor(*, threads: 'int' = 2, max_pending: 'int' = 16, max_side: 'int' = 8192, max_pixels: 'int' = 25000000) -> 'None'`: Decoding and resizing off the event loop, bounded. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.images.ImageProcessor)

- `hinoki.images.ImageInfo(format: 'Format', width: 'int', height: 'int') -> None`: Format and size as displayed (after the EXIF orientation). [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.images.ImageInfo)

- `hinoki.phone.parse(number: 'str', region: 'str | None' = None) -> 'PhoneNumber'`: The parts of ``number``; ``ValueError`` when it is not a phone number. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.phone.parse)

- `hinoki.phone.is_valid(number: 'str', region: 'str | None' = None) -> 'bool'`: Whether ``number`` parses and lies in a range in use. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.phone.is_valid)

- `hinoki.phone.PhoneNumber(country_code: 'int', national_number: 'str', valid: 'bool') -> None`: ``national_number`` keeps the leading zeros that belong to the number. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.phone.PhoneNumber)

- `hinoki.qr.encode(data: 'str | bytes', level: 'Level' = 'M') -> 'QrCode'`: The QR code of ``data``; ``ValueError`` when it does not fit. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.qr.encode)

- `hinoki.qr.QrCode(size: 'int', level: 'Level', rows: 'tuple[tuple[bool, ...], ...]') -> None`: A square of dark and light modules. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.qr.QrCode)

- `hinoki.crypto.aead_encrypt(key: 'bytes', plaintext: 'bytes', *, aad: 'bytes' = b'') -> 'bytes'`: ``nonce (12) || ciphertext || tag (16)``: AES-GCM with a new random nonce, for a payload whose readers already fix this layout. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.aead_encrypt)

- `hinoki.crypto.aead_decrypt(key: 'bytes', sealed: 'bytes', *, aad: 'bytes' = b'') -> 'bytes'`: The plaintext of ``aead_encrypt``'s layout; a wrong key or ``aad`` and an altered or short payload are the same ``ValueError``. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.aead_decrypt)

- `hinoki.crypto.hmac_sign(key: 'Secret | str | bytes', message: 'str | bytes') -> 'str'`: The HMAC-SHA256 of ``message``, in lowercase hex. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.hmac_sign)

- `hinoki.crypto.hmac_verify(key: 'Secret | str | bytes', message: 'str | bytes', mac: 'str') -> 'bool'`: Whether ``mac`` is ``hmac_sign(key, message)``, compared in constant time. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.hmac_verify)

- `hinoki.crypto.totp_secret() -> 'bytes'`: A new random secret to share with one authenticator app. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.totp_secret)

- `hinoki.crypto.totp_code(secret: 'bytes', *, at: 'float | None' = None, digits: 'int' = 6, period: 'int' = 30, algorithm: 'TotpAlgorithm' = 'SHA1') -> 'str'`: The code of ``secret`` at ``at`` (Unix seconds; default now). [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.totp_code)

- `hinoki.crypto.totp_verify(...)`: The time step ``code`` belongs to, within ``window`` steps of ``at``, or ``None``. [reference](https://hinoki.caspel.dev/dev/reference/auth/#hinoki.crypto.totp_verify)

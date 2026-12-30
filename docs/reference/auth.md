# Auth and crypto

`JWTAuth` delegates signature and registered-claim verification to the Rust core. Its current key and policy values are captured for each token verification, while the application-defined `resolve_claims` hook remains Python and runs for every verified token.

::: hinoki.auth.Caller

::: hinoki.auth.Access

::: hinoki.auth.Public

::: hinoki.auth.Permission

::: hinoki.auth.Credentials

::: hinoki.auth.BaseAuth

::: hinoki.auth.HeaderAuth

::: hinoki.auth.BearerAuth

::: hinoki.auth.APIKeyAuth

::: hinoki.crypto.JWTKey

::: hinoki.crypto.JWTAuth

::: hinoki.crypto.ClaimsJWTAuth

::: hinoki.crypto.KeySet

::: hinoki.crypto.JWKSSource

::: hinoki.crypto.JWKSCache

::: hinoki.crypto.UnverifiedToken

::: hinoki.crypto.KeysUnavailable

::: hinoki.crypto.PasswordHasher

::: hinoki.crypto.random_token

::: hinoki.crypto.KeyRing

::: hinoki.crypto.KeyRingError

::: hinoki.images.ImageProcessor

::: hinoki.images.ImageInfo

::: hinoki.phone.parse

::: hinoki.phone.is_valid

::: hinoki.phone.PhoneNumber

::: hinoki.qr.encode

::: hinoki.qr.QrCode

::: hinoki.crypto.aead_encrypt

::: hinoki.crypto.aead_decrypt

::: hinoki.crypto.hmac_sign

::: hinoki.crypto.hmac_verify

::: hinoki.crypto.totp_secret

::: hinoki.crypto.totp_code

::: hinoki.crypto.totp_verify

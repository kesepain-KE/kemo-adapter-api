"""兼容转发：实现见 gateway.access.keys。"""

from gateway.access.keys import (
    KeyPolicyError as KeyPolicyError,
    KeyService as KeyService,
    PrincipalConfig as PrincipalConfig,
    SecretVault as SecretVault,
    Store as Store,
    annotations as annotations,
    dump as dump,
    hmac as hmac,
    preview as preview,
    secrets as secrets,
    time as time,
    utc_now as utc_now,
    uuid4 as uuid4,
    yaml as yaml,
)

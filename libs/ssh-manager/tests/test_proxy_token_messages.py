"""An unsupported proxy token is named by its letter, never the whole value."""

from __future__ import annotations

import pytest

from ssh_manager import proxy_jump
from ssh_manager.config_sources import SSHConfig

_CONFIG = SSHConfig(
    host_alias="alias", hostname="remote.example", user="tester", port=2222,
)


@pytest.mark.parametrize(("value", "label"), [
    ("%Z", "'%Z'"),
    ("%", "(trailing '%')"),
    ("%\x07", "(character after '%' not shown)"),
    ("% ", "(character after '%' not shown)"),
    ("%\u00e9", "(character after '%' not shown)"),
])
def test_unsupported_token_is_named_without_the_value(value: str, label: str) -> None:
    with pytest.raises(ValueError) as caught:
        proxy_jump.expand_proxy_tokens(f"private-relay.example {value}", _CONFIG)
    assert str(caught.value) == f"Unsupported SSH proxy token {label}"


def test_supported_tokens_still_expand() -> None:
    assert proxy_jump.expand_proxy_tokens("%h %n %p %r %%", _CONFIG) == (
        "remote.example alias 2222 tester %"
    )

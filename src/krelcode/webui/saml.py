"""SAML assertion verifier adapter backed by signxml (optional dependency)."""

from __future__ import annotations

import importlib
from typing import Mapping, Optional


class SignXmlSAMLVerifier:
    """Verify signed SAML assertions and expose role attributes.

    XML signature validation is delegated to ``signxml``; without the optional
    package this adapter fails closed.  Never pass unsigned assertions to it.
    """

    def __init__(
        self,
        *,
        audience: str = "",
        role_attribute: str = "roles",
        idp_cert: Optional[str] = None,
        require_signature: bool = True,
    ) -> None:
        self.audience = str(audience or "")
        self.role_attribute = str(role_attribute or "roles")
        self.idp_cert = idp_cert
        self.require_signature = bool(require_signature)

    def __call__(self, assertion: str) -> Mapping[str, object]:
        return self.verify(assertion)

    def verify(self, assertion: str) -> Mapping[str, object]:
        try:
            etree = importlib.import_module("lxml.etree")
            verifier_module = importlib.import_module("signxml")
            verifier = verifier_module.XMLVerifier()
        except ImportError as exc:
            raise RuntimeError(
                "SignXmlSAMLVerifier 需要安装 signxml/lxml"
            ) from exc
        root = etree.fromstring(str(assertion).encode("utf-8"))
        kwargs: dict[str, object] = {}
        if self.idp_cert:
            kwargs["cert"] = self.idp_cert
        if self.require_signature:
            kwargs["require_signature"] = True
        signed = verifier.verify(root, **kwargs)
        node = signed.signed_xml if signed.signed_xml is not None else root
        attributes: dict[str, list[str]] = {}
        for element in node.iter():
            if not str(element.tag).endswith("Attribute"):
                continue
            name = element.get("Name")
            if not name:
                continue
            values = [
                str(child.text or "")
                for child in element
                if str(child.tag).endswith("AttributeValue")
            ]
            if values:
                attributes.setdefault(name, []).extend(values)
        roles = attributes.get(self.role_attribute, [])
        claims: dict[str, object] = {"roles": roles}
        subject = node.find(".//{*}NameID")
        if subject is not None and subject.text:
            claims["sub"] = subject.text
        if self.audience:
            claims["aud"] = self.audience
        return claims


__all__ = ["SignXmlSAMLVerifier"]

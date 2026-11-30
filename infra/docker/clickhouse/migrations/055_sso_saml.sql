-- SAML 2.0 sign-in next to OIDC (enterprise plan Phase 6, docs/enterprise.md#saml-20).
-- protocol is 'oidc' (the default, every existing row) or 'saml'. For SAML,
-- issuer is the IdP's entity id, saml_sso_url its HTTP-Redirect SSO URL and
-- saml_certificate its signing certificate (PEM; public, so not sealed).

ALTER TABLE sso_providers_mt ADD COLUMN IF NOT EXISTS protocol LowCardinality(String) DEFAULT 'oidc';
ALTER TABLE sso_providers_mt ADD COLUMN IF NOT EXISTS saml_sso_url String DEFAULT '';
ALTER TABLE sso_providers_mt ADD COLUMN IF NOT EXISTS saml_certificate String DEFAULT '';

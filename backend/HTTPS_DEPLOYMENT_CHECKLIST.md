# Serva HTTPS and trusted-proxy deployment checklist

**Status: deployment preparation only. No proxy headers are trusted by Flask.**

## Current safe behavior

- `SESSION_COOKIE_SECURE` is required in staging and production; the insecure exception is limited to the explicit loopback staging launcher.
- `TRUSTED_HOSTS` is required in production.
- `PREFERRED_URL_SCHEME` is now HTTPS in production and staging.
- HSTS is emitted only when Flask sees `request.is_secure`, including staging.
- No `ProxyFix` middleware is installed. Therefore, `X-Forwarded-For`, `X-Forwarded-Proto`, and similar headers are not trusted to rewrite client IP or scheme. This avoids spoofing them when the trusted proxy topology is unknown.

## Before public deployment

1. Put Serva behind a managed TLS-terminating reverse proxy/load balancer. Redirect HTTP to HTTPS at that edge.
2. Configure the edge to overwrite (not append arbitrary client-supplied) forwarding headers.
3. Document the exact number of trusted proxy hops and private proxy addresses.
4. Only then configure narrowly scoped Werkzeug `ProxyFix` counts for `x_for`, `x_proto`, and `x_host`; never guess these values or set them to a broad count.
5. Set `TRUSTED_HOSTS` to the exact public hostnames. Do not include wildcards or internal hostnames unnecessarily.
6. Confirm the WSGI server binds only to the private interface behind the proxy; never expose Flask's development server publicly.
7. Verify HTTPS redirects, secure session cookies, HSTS, CSRF, login throttling, request IP rate limits, callback URLs, and generated absolute URLs through the real edge.
8. Keep HSTS `includeSubDomains` and preload disabled until every subdomain is HTTPS-ready and the domain owner has reviewed the long-lived impact.

## Not safe to configure from this repository alone

The actual hosting platform, proxy hop count, public domain, DNS, and TLS certificate are deployment-specific and are not present in this repository context. Do not enable `ProxyFix` or claim HTTPS is live until those values are verified on the deployed path.

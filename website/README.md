# HLSync website

This directory is the complete document root. It requires PHP 8.3 or later,
served by nginx with PHP-FPM; there is no build step or package installation.

To check it locally, serve it with PHP's built-in server at
http://localhost:8000 (pass another port as the argument):

```console
./scripts/run_server.sh
```

Deploy the contents of `website/` directly into the site's configured remote
document root. The site needs no routing rules: nginx serves `index.php` and
the static files as they are. The page uses Google Fonts for Space Mono and
IBM Plex Mono.

The page derives its canonical URL from the validated request host and exposes
Open Graph and Twitter large-image metadata for `assets/social-preview.jpg`.
It also provides search-engine directives, SoftwareApplication JSON-LD, and a
v2 `rel="describedby"` link to the root `llms.txt` project summary.
The existing hook mark is provided as SVG and 32-pixel PNG favicons, a
multi-size root `favicon.ico`, and a 180-pixel Apple touch icon.

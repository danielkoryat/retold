#!/bin/sh
# Deploys the latest main on the server: update the code, rebuild the image, restart, wait until the site is
# healthy. GitHub Actions runs it after the tests pass (the deploy key in ~/.ssh/authorized_keys may run nothing
# else, see docs/deploy.md); it can also be run by hand.
#
# The whole script is one block, read before it runs: `git merge` may replace this file while it executes.
{
set -eu
cd "$(dirname "$0")/.."
git fetch --quiet origin main
git merge --ff-only --quiet origin/main
echo "Building $(git log --oneline -1)"
docker build --quiet -t pdf2epub:latest . >/dev/null
docker build --quiet -t pdf2epub-voice:latest voice-worker >/dev/null
cd deploy
# Secrets added by later versions are made here the first time (never printed). PDF2EPUB_KEY_SECRET encrypts the
# users' own API keys: it must never change, or the saved keys can no longer be read.
for name in PDF2EPUB_KEY_SECRET PDF2EPUB_AI_TOKEN; do
    if ! grep -q "^$name=." secrets.env; then
        [ -z "$(tail -c 1 secrets.env)" ] || echo >> secrets.env  # the last line must end before a new one starts
        (umask 077 && printf '%s=%s\n' "$name" "$(head -c 48 /dev/urandom | base64 | tr -d '\n/+=')" >> secrets.env)
        echo "Created $name in secrets.env"
    fi
done
# The voice and AI workers get their own token and nothing else from secrets.env.
(umask 077 && grep '^PDF2EPUB_VOICE_TOKEN=' secrets.env > voice.env)
(umask 077 && grep '^PDF2EPUB_AI_TOKEN=' secrets.env > ai.env)
docker compose up -d
for _ in $(seq 1 36); do
    if [ "$(docker compose ps web --format '{{.Health}}')" = "healthy" ]; then
        echo "Deployed $(git log --oneline -1)"
        exit 0
    fi
    sleep 5
done
echo "The web container did not become healthy" >&2
docker compose ps >&2
exit 1
}

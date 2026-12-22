#!/usr/bin/env bash
# Closes Maven Central and Google's copy of it on this runner, so nothing (a plugin, a redirect from another server) can use them.
# Only with the login to our own Maven: a fork or a pull request has none and needs a public source.
set -euo pipefail
if [ -z "${IMC_MAVEN_USER:-}" ] || [ -z "${IMC_MAVEN_PASSWORD:-}" ]; then
  echo "no login for our Maven: Maven Central's copy stays reachable"
  exit 0
fi
for host in repo.maven.apache.org repo1.maven.org maven-central.storage-download.googleapis.com; do
  printf '127.0.0.1 %s\n::1 %s\n' "$host" "$host" | sudo tee -a /etc/hosts > /dev/null
done
if curl -s -o /dev/null -m 10 https://repo.maven.apache.org/maven2/; then
  echo "Maven Central is still reachable" >&2
  exit 1
fi
echo "Maven Central is blocked; a missing library must be mirrored to https://itmecasey.com/maven"

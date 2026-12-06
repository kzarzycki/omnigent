#!/bin/sh
# Android shell unit tests (Robolectric manifest, origin grant/deny, cancel, server switch).
# Exits 75 (inconclusive) on hosts without an Android SDK installed.
set -eu
SDK="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-$HOME/Android/Sdk}}"
if [ ! -d "$SDK" ]; then
  echo "Android SDK not installed at $SDK; skipping Android unit tests" >&2
  exit 75
fi
cd web/android
ANDROID_HOME="$SDK" ANDROID_SDK_ROOT="$SDK" ./gradlew :app:testDebugUnitTest
